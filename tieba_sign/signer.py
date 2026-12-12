"""签到核心：关注列表解析 + 逐吧串行签到 + 低速抖动 + 每日幂等。

刻意避开 asyncio/多线程/连接池：全进程单线程，一个账号一个吧一个请求，
请求之间随机 sleep。这是对抗风控的主要手段，不是性能缺陷。
"""

import datetime
import json
import os
import random
import re
import time
from html.parser import HTMLParser

from . import proto
from .cookies import form_headers, headers
from .http_client import Client, parse_json

WEB_HOST = "https://tieba.baidu.com"
LIST_URL = WEB_HOST + "/f/like/mylike"
MO_LIST_URL = WEB_HOST + "/mo/q/newmoindex"
SIGN_URL = WEB_HOST + "/sign/add"
TBS_URL = WEB_HOST + "/dc/common/tbs"

# 客户端签到（协议见 proto.py）。独立常量便于测试里整体重定向到 mock server。
APP_SIGN_URL = proto.APP_BASE + proto.SIGN_PATH
APP_TBS_URL = proto.APP_BASE + proto.TBS_PATH

_MO_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 12_0 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/16A366")

_RE_PN = re.compile(r"[?&]pn=(\d+)")
_RE_TBS_JSON = re.compile(r'"tbs"\s*:\s*"([^"]+)"')
_RE_TBS_ATTR = re.compile(r'tbs="([^"]+)"')
_RE_LOGOUT_REDIRECT = re.compile(r"location\.(?:href|replace)\s*=\s*['\"][^'\"]*passport", re.I)
_RE_LOGOUT_TITLE = re.compile(r"<title>[^<]{0,40}(?:登录|百度账号)", re.I)


class SignError(Exception):
    pass


def today_str(utc_offset_hours=8.0):
    """按指定 UTC 偏移算「今天」。

    服务器多半跑在 UTC：直接用 date.today() 会让 state 在北京时间
    00:00–08:00 之间仍停在前一天，导致当天的签到被当成"已做过"而跳过。
    """
    try:
        off = float(utc_offset_hours)
    except (TypeError, ValueError):
        off = 8.0
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return (now + datetime.timedelta(hours=off)).date().isoformat()


class CookieExpired(SignError):
    pass


class _LikeParser(HTMLParser):
    """从 mylike 页的 <tr> 里抠 (吧名, tbs)。

    相比 TiebaSigner 的 BeautifulSoup：不依赖第三方库，且没有 first[1:]
    那种对表头行数的硬假设。strict=True 时只认指向吧的 <a href*="kw=">，
    避免把行内「签到」「等级」等带 title 的链接当成吧名。
    """

    def __init__(self, strict=True):
        super().__init__(convert_charrefs=True)
        self.strict = strict
        self._in_tr = False
        self._name = None
        self._tbs = None
        self.items = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "tr":
            self._in_tr = True
            self._name = None
            self._tbs = None
        elif self._in_tr and tag == "a" and self._name is None:
            title = (d.get("title") or "").strip()
            href = d.get("href") or ""
            if title and (not self.strict or "kw=" in href):
                self._name = title
        elif self._in_tr and tag == "span" and self._tbs is None:
            if d.get("tbs"):
                self._tbs = d["tbs"].strip()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "tr" and self._in_tr:
            self._in_tr = False
            if self._name:
                self.items.append((self._name, self._tbs or ""))


def _num(v, default, lo=0.0, hi=None):
    """把配置里的数字收敛到安全区间。

    手工编辑的 JSON 很容易写成负数或字符串；负数传给 time.sleep 会抛
    ValueError 把整轮任务打断，NaN 会让所有比较失效。
    """
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x or x in (float("inf"), float("-inf")):  # NaN / inf
        return default
    if hi is not None and x > hi:
        x = hi
    return max(lo, x)


class Pace:
    """低速抖动参数。所有间隔单位秒。"""

    def __init__(self, cfg=None, dry_run=False):
        c = cfg or {}
        self.sign_min = _num(c.get("sign_delay_min"), 3.0)
        self.sign_max = _num(c.get("sign_delay_max"), 8.0)
        self.page_min = _num(c.get("page_delay_min"), 2.0)
        self.page_max = _num(c.get("page_delay_max"), 4.0)
        self.acct_min = _num(c.get("account_gap_min"), 20.0)
        self.acct_max = _num(c.get("account_gap_max"), 45.0)
        self.max_fail_abort = int(_num(c.get("max_fail_abort"), 3, 0, 1000))
        self.retry = int(_num(c.get("retry"), 2, 0, 5))
        self.fail_min = _num(c.get("fail_backoff_min"), 5.0)
        self.fail_max = _num(c.get("fail_backoff_max"), 12.0)
        self.batch_size = int(_num(c.get("batch_rest_every"), 10, 0, 100000))
        self.batch_min = _num(c.get("batch_rest_min"), 8.0)
        self.batch_max = _num(c.get("batch_rest_max"), 20.0)
        self.dry_run = dry_run
        if self.sign_max < self.sign_min:
            self.sign_max = self.sign_min
        if self.page_max < self.page_min:
            self.page_max = self.page_min

    def _sleep(self, lo, hi, why, log):
        if self.dry_run or hi <= 0:
            return 0.0
        d = random.uniform(lo, hi)
        log.debug("抖动 %.2fs（%s）", d, why)
        time.sleep(d)
        return d

    def between_signs(self, log):
        return self._sleep(self.sign_min, self.sign_max, "吧间", log)

    def between_pages(self, log):
        return self._sleep(self.page_min, self.page_max, "页间", log)

    def between_accounts(self, log):
        return self._sleep(self.acct_min, self.acct_max, "账号间", log)


class State:
    """每日幂等状态：同一天同一账号同一吧只签一次。

    重跑 cron / 手动补跑都不会重复打签到接口。
    """

    def __init__(self, path, today=None):
        self.path = path
        self.today = today or datetime.date.today().isoformat()
        self.data = {"date": self.today, "accounts": {}}
        self.load_error = None
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict) and old.get("date") == self.today \
                        and isinstance(old.get("accounts"), dict):
                    self.data = old
                elif isinstance(old, dict) and old.get("date") != self.today:
                    pass  # 跨天重置，正常
                else:
                    self.load_error = "state 结构异常，按空状态处理"
            except Exception as e:
                # 静默吞掉会让当天重复签到；记下来由上层告警
                self.load_error = "state 读取失败: %s" % str(e)[:80]
        self.data["date"] = self.today
        self.data.setdefault("accounts", {})
        self.save_error = None
        self._dirty = False

    def done(self, account, forum):
        return forum in self.data["accounts"].get(account, [])

    def mark(self, account, forum):
        lst = self.data["accounts"].setdefault(account, [])
        if forum not in lst:
            lst.append(forum)
            self._dirty = True

    def save(self):
        if not self.path or not self._dirty:
            return
        self.save_error = None
        tmp = self.path + ".tmp"
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)   # 默认 umask 下 tmp 会短暂 644
            except OSError:
                pass
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except OSError as e:
            # 磁盘满 / 只读目录：记录下来，别让签到流程崩掉；代价是下次可能重签
            self.save_error = "写入 state 失败: %s" % str(e)[:80]
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return
        self._dirty = False


class Signer:
    def __init__(self, cfg, log, dry_run=False, state_path=None):
        self.cfg = cfg
        self.log = log
        self.dry_run = dry_run
        self.protocol = str(cfg.get("protocol", "client")).strip().lower()
        if self.protocol not in ("client", "client_fid", "web"):
            raise SignError("protocol 只支持 client / client_fid / web（收到 %r）" % self.protocol)
        self.client_version = str(cfg.get("client_version") or proto.DEFAULT_CLIENT_VERSION)
        self.pace = Pace(cfg.get("pace"), dry_run)
        self.state = State(state_path, today=today_str(cfg.get("utc_offset_hours", 8)))
        if self.state.load_error and log:
            log.warn("%s（当天可能重复签到，请检查 %s）",
                     self.state.load_error, state_path or "state 文件")
        self.client = Client(timeout=_num(cfg.get("timeout", 15), 15.0, 1.0, 120.0),
                             logger=log)
        self.notify = cfg.get("notify") or {}
        # 排除名单：这些吧每次直接跳过，不发任何请求、不计失败。
        # 用于被封禁/黑名单的吧（硬失败 340006/340008/160004/1990055），
        # 否则它们会占满 max_fail_abort 的连续失败配额，把整轮打停。
        raw_ex = cfg.get("exclude_forums") or []
        if isinstance(raw_ex, str):
            raw_ex = [raw_ex]
        self.exclude_forums = {str(x).strip() for x in raw_ex if str(x).strip()}
        self.stats = {"ok": 0, "already": 0, "skip": 0, "fail": 0,
                      "abort": 0, "uncertain": 0, "exp": 0, "excluded": 0}
        # 失败明细，供面板/报告展示：{account, forum, code, msg}
        self.failures = []
        # 最近一次单吧失败的错误码/消息（_sign_forum 只返回字符串状态）
        self._last_fail = ("", "")
        self._fid_map = {}
        self._fid_tbs = ""

    # ---------- 列表 ----------
    def fetch_forums(self, cookie):
        """优先走移动端 JSON 列表（一次请求拿列表 + tbs + is_sign）。

        返回 (forums, source)。forums 元素为 (吧名, tbs, 是否已签)。
        移动端不可用时先试分段拉取（like，小分页），再回退 Web 页面翻页。
        分段拉取是 2026-11-25 的修复：移动端一次返回全部 179 个吧（十几 KB），
        某些出口会在 ~3226 字节处截断（2026-11-24 23:38 补跑实测），
        小分页能把单次响应压到阈值以下。
        """
        src = self.cfg.get("list_source", "auto")
        if src == "like":
            return self._fetch_like(cookie), "like"
        if src in ("auto", "mobile"):
            try:
                r = self._fetch_mobile(cookie)
                if r is not None:
                    return r, "mobile"
            except CookieExpired:
                raise
            except Exception as e:
                self.log.warn("移动端列表不可用: %s", str(e)[:120])
            if src == "mobile":
                return [], "mobile"   # 空列表由上层报 empty_list（比 list_failed 更准确）
            # auto：先试分段拉取，再回退网页版。网页版 mylike 单页也很大，
            # 同样会被截断 / RemoteDisconnected，放在最后。
            try:
                r = self._fetch_like(cookie)
                if r:
                    return r, "like"
                self.log.warn("分段拉取未取到吧，回退网页版")
            except CookieExpired:
                raise
            except Exception as e:
                self.log.warn("分段拉取不可用，回退网页版: %s", str(e)[:120])
        return self._fetch_web(cookie), "web"

    def _fetch_like(self, cookie):
        """客户端关注吧接口 /c/f/forum/like，分段拉取。

        单页大小可调，某些出口会把 >3KB 的响应从中途截断（移动端一次返回
        全部关注吧，动辄十几 KB，2026-11-24 补跑在 3226 字节处被截断），
        这里用小分页就能落回阈值以下。默认 page_size=10（约 1KB/页），
        解析失败（截断的 JSON）时自动减半到最小 5 再试同一页，最多 3 次。
        代价是拿不到 is_sign，已签的吧靠服务端返回码判断。
        """
        page_size = int(_num(self.cfg.get("like_page_size", 10), 10, 5, 50))
        max_pages = int(_num(self.cfg.get("like_max_pages", 100), 100, 1, 500))
        url = proto.APP_BASE + proto.LIKE_PATH
        out, seen = [], set()
        page = 1
        cur_size = page_size
        while page <= max_pages:
            items = None
            more = False
            why = ""
            for _attempt in range(3):
                form = proto.build_like_form(page, cur_size)
                try:
                    _, _, text = self.client.post(
                        url, form_headers(cookie), form,
                        retries=self.pace.retry)
                    items, more, why = proto.parse_like_page(parse_json(text))
                    break
                except Exception as e:
                    self.log.warn("like 列表第 %d 页解析失败（page_size=%d）: %s",
                                  page, cur_size, str(e)[:80])
                    if cur_size <= 5:
                        items = None
                        break
                    cur_size = max(5, cur_size // 2)
                    self.log.warn("like 列表第 %d 页缩小分页到 %d 重试",
                                  page, cur_size)
                    continue
            if items is None:
                break
            if why:
                self.log.warn("like 列表第 %d 页异常: %s", page, why)
            for name, fid in items:
                self._fid_map[name] = fid
                if name not in seen:
                    seen.add(name)
                    out.append((name, "", False))
            if not more or not items:
                break
            page += 1
            if page <= max_pages:
                self.pace.between_pages(self.log)
        self.log.info("like 列表取到 %d 个吧（page_size=%d，共 %d 页）",
                      len(out), cur_size, page)
        return out

    def _fetch_mobile(self, cookie):
        h = headers(cookie, {
            "User-Agent": _MO_UA,
            "Content-Type": "application/octet-stream",
            "Referer": "https://tieba.baidu.com/index/tbwise/forum",
            "Accept": "application/json, text/plain, */*",
        })
        _, _, text = self.client.get(MO_LIST_URL, h)
        d = parse_json(text)
        if not isinstance(d, dict):
            return None
        try:
            no = int(d.get("no", -1))
        except (TypeError, ValueError):
            no = -1
        data = d.get("data") if isinstance(d.get("data"), dict) else {}
        err = str(d.get("error") or "")
        # no 可能是字符串 "0"，不能直接 != 0 比较
        if no != 0:
            if "login" in err.lower() or data.get("is_login") is False:
                raise CookieExpired("newmoindex 返回未登录，BDUSS 已失效")
            return None
        tbs = str(data.get("tbs") or "")
        like = data.get("like_forum") or []
        if not isinstance(like, list):
            return None
        out = []
        for bar in like:
            if not isinstance(bar, dict):
                continue
            name = str(bar.get("forum_name") or "").strip()
            if name:
                flag = bar.get("is_sign")
                out.append((name, tbs, flag in (1, "1", True, "true", "True")))
        if not out:
            return None
        return out

    def fetch_sign_states(self, cookie):
        """核验用：拉一次关注列表，返回 {吧名: 是否已签}。

        只有移动端列表带 is_sign；网页版翻页结果没有签到标记，不能用来核验，
        此时返回 {} 让上层保持原判定。
        """
        try:
            forums, source = self.fetch_forums(cookie)
        except CookieExpired:
            raise
        except Exception as e:
            self.log.warn("核验拉取列表失败: %s", str(e)[:120])
            return {}
        if source != "mobile":
            self.log.warn("核验依赖移动端列表，当前来源 %s 无 is_sign，跳过核验", source)
            return {}
        return {n: bool(signed) for n, _tbs, signed in forums}

    def _fetch_web(self, cookie):
        h = headers(cookie)
        _, final_url, text = self.client.get(LIST_URL, h)
        if "passport" in final_url or self._looks_logged_out(text):
            raise CookieExpired("mylike 跳转到登录页，BDUSS/STOKEN 已失效")
        pns = [int(x) for x in _RE_PN.findall(text)]
        total = max(pns) if pns else 1  # 修复单页账号 pn_list[-1] 崩溃
        if total > 50:
            total = 50
        pages_text = [text]
        for pn in range(2, total + 1):
            self.pace.between_pages(self.log)
            _, _, page = self.client.get("%s?&pn=%d" % (LIST_URL, pn), h)
            pages_text.append(page)
        items = []
        for page in pages_text:
            got = self._parse_list(page, strict=True)
            if not got:
                got = self._parse_list(page, strict=False)
            items.extend((n, t, False) for n, t in got)
        # 去重保序（跨页重复行 / 同名吧）
        seen = set()
        out = []
        for name, tbs, signed in items:
            if name not in seen:
                seen.add(name)
                out.append((name, tbs, signed))
        return out

    @staticmethod
    def _looks_logged_out(text):
        # 只认「跳转 passport 的脚本」或「登录页标题」。
        # 早期版本把裸 passport 当判据，已登录页面的页脚登录链接会误伤。
        head = text[:8000]
        if _RE_LOGOUT_REDIRECT.search(head):
            return True
        return bool(_RE_LOGOUT_TITLE.search(head))

    @staticmethod
    def _parse_list(text, strict=True):
        p = _LikeParser(strict=strict)
        try:
            p.feed(text)
        except Exception:
            pass
        return p.items

    @staticmethod
    def _global_tbs(text):
        m = _RE_TBS_JSON.search(text) or _RE_TBS_ATTR.search(text)
        return m.group(1) if m else None

    def fetch_tbs(self, cookie):
        """网页版共享 tbs。取不到返回空串，不抛（除非明确未登录）。"""
        try:
            _, final_url, text = self.client.get(TBS_URL, headers(cookie))
        except Exception as e:
            self.log.debug("取网页 tbs 失败: %s", str(e)[:100])
            return ""
        if "passport" in final_url:
            raise CookieExpired("取 tbs 被重定向到登录页")
        try:
            d = parse_json(text)
        except Exception:
            return ""
        if str(d.get("is_login", "1")) in ("0", "False", "false"):
            raise CookieExpired("取 tbs 返回 is_login=0，BDUSS 已失效")
        return str(d.get("tbs") or "")

    def fetch_client_tbs(self, cookie):
        """客户端签到用的 tbs。必须带 BDUSS 取，才能与实际签到账号同源。"""
        try:
            _, final_url, text = self.client.get(APP_TBS_URL, headers(cookie))
        except Exception as e:
            self.log.warn("客户端 tbs 获取失败: %s", str(e)[:100])
            return ""
        if "passport" in final_url:
            raise CookieExpired("客户端 tbs 被重定向到登录页")
        try:
            d = parse_json(text)
        except Exception:
            self.log.warn("客户端 tbs 返回非 JSON: %s", text[:80])
            return ""
        tbs, why = proto.parse_tbs(d)
        if tbs:
            return tbs
        if str(d.get("is_login", "1")) in ("0", "False", "false"):
            raise CookieExpired("客户端 tbs 返回 is_login=0，BDUSS 已失效")
        self.log.warn("客户端 tbs 不可用: %s", why)
        return ""

    def load_fids(self, cookie):
        """取关注吧列表，缓存 吧名→fid（client_fid 协议需要）。

        走 /c/f/forum/like，翻页上限 20（约 2000 个吧）。失败不致命：
        缺失 fid 的吧会退回 BDUSS 签名。
        """
        if self._fid_map:
            return
        url = proto.APP_BASE + proto.LIKE_PATH
        # 同 _fetch_like：默认 100 个吧一页会被出口在 ~3226 字节处截断，
        # 这里也用小分页（默认 10），页间加抖动。
        page_size = int(_num(self.cfg.get("like_page_size", 10), 10, 5, 50))
        page = 1
        while page <= 20:
            form = proto.build_like_form(page, page_size)
            try:
                _, _, text = self.client.post(
                    url, form_headers(cookie), form, retries=self.pace.retry)
            except CookieExpired:
                raise
            except Exception as e:
                self.log.warn("取 fid 列表失败（第 %d 页）: %s", page, str(e)[:100])
                break
            try:
                items, more, why = proto.parse_like_page(parse_json(text))
            except Exception as e:
                self.log.warn("fid 列表解析失败（第 %d 页）: %s", page, str(e)[:80])
                break
            if why:
                self.log.warn("fid 列表异常: %s", why)
            for forum_name, fid in items:
                self._fid_map[forum_name] = fid
            if not more or not items:
                break
            page += 1
            self.pace.between_pages(self.log)
        self.log.info("已取得 %d 个吧的 fid", len(self._fid_map))
        self._fid_tbs = self.fetch_client_tbs(cookie)
        if self._fid_tbs:
            self.log.info("client_fid 使用客户端会话 tbs")
        else:
            self.log.error("未取到客户端会话 tbs，client_fid 无法签到"
                           "（列表 tbs 打客户端接口必报 320022）")

    # ---------- 单吧签到 ----------
    def sign_one(self, cookie, name, tbs, fallback_tbs):
        """返回 ok / already / uncertain / fail / tbs_invalid。"""
        if self.dry_run:
            have = "有" if (tbs or fallback_tbs) else "无"
            self.log.info("[DRY-RUN] 将签到 %s吧（协议 %s，tbs=%s）",
                          name, self.protocol, have)
            return "ok"
        if self.protocol == "client":
            return self._sign_client(cookie, name, tbs or fallback_tbs)
        if self.protocol == "client_fid":
            fid = self._fid_map.get(name)
            # 列表接口（newmoindex）给的 tbs 是网页会话的，客户端签到必然报
            # errno=320022；这里只用客户端会话 tbs，取不到就失败，不回落。
            use_tbs = fallback_tbs or self._fid_tbs
            if not use_tbs:
                self.log.warn("%s吧 无客户端会话 tbs（不回落列表 tbs）", name)
                return self._fail("", "无客户端会话 tbs")
            if not fid:
                self.log.warn("%s吧 未取到 fid，退回 BDUSS 签名", name)
            return self._sign_client(cookie, name, use_tbs, fid=fid)
        return self._sign_web(cookie, name, tbs, fallback_tbs)

    def _fail(self, code="", msg=""):
        """记下错误码后返回失败状态字符串（调用方只关心 kind）。"""
        self._last_fail = ("" if code is None else str(code), msg or "")
        return "fail"

    def _post_client(self, cookie, name, form):
        """发一次客户端签到请求，返回 proto.Result；请求层异常返回 None。"""
        try:
            _, _, text = self.client.post(
                APP_SIGN_URL, form_headers(cookie), form, retries=0)
        except Exception as e:
            # 请求可能已经被服务端处理，只是响应没回来（截断/断连）。
            # 判 fail 会白占中止配额且不进核验名单；判 uncertain 才能
            # 走「重放一次 + 轮末列表核验」把它弄清楚。
            self.log.warn("%s吧 客户端请求异常，按未判定处理: %s", name,
                          str(e)[:120])
            return proto.Result("uncertain", 0, "", "请求异常: " + str(e)[:80])
        if not text or not text.strip():
            # 实测反原神吧：HTTP 200 + 空 body，但该吧 exp 1→7、等级 1→2 确实签上了。
            # 空 body 只说明服务端没回包，不能判失败。
            self.log.warn("%s吧 客户端返回空响应体", name)
            return proto.Result("uncertain", 0, "", "空响应体")
        try:
            d = parse_json(text)
        except Exception:
            self.log.warn("%s吧 客户端返回非 JSON: %s", name, text[:100])
            return proto.Result("uncertain", 0, "", "非 JSON 响应")
        return proto.classify(d)

    def _sign_client(self, cookie, name, tbs, fid=None):
        """客户端接口 /c/c/forum/sign，带 tiebaclient!!! 签名。

        签到请求 retries=0：POST 签到不是幂等操作，网络抖动时重复发只会
        加重风控。只有「响应无法判定」（空 body / error_code=0 且无 user_info）
        时才重放一次——此时该吧多半已经签上，重放能拿到明确的
        160002/340011；两次都不明确就交给轮末列表核验 is_sign。
        """
        if not tbs:
            self.log.warn("%s吧 无 tbs，跳过（不重试）", name)
            return self._fail()
        if fid:
            # 官方 9.0 口径：表单只有 kw/fid/tbs，BDUSS 由 Cookie 头带
            form = proto.build_sign_form(name, fid, tbs)
        else:
            form = proto.build_form(cookie, name, tbs, self.client_version)
        r = self._post_client(cookie, name, form)
        if r is None:
            return self._fail()
        # 服务端瞬时错误（300004「加载数据失败」等）：退避后重试。
        # 与 uncertain 的重放不同——这类响应明确是失败，重试是唯一解，
        # 且不该计入 max_fail_abort 的失败配额。
        tries = 0
        max_tries = int(_num(self.cfg.get("retry_transient", 2), 2, 0, 5))
        while r.kind == "retry" and tries < max_tries and not self.dry_run:
            tries += 1
            self.pace._sleep(self.pace.fail_min, self.pace.fail_max,
                             "瞬时错误重试前退避", self.log)
            self.log.info("%s吧 服务端瞬时错误 code=%s，重试 %d/%d",
                          name, r.code, tries, max_tries)
            r2 = self._post_client(cookie, name, form)
            if r2 is None:
                break
            r = r2
        if r.kind == "uncertain" and not self.dry_run:
            self.pace._sleep(self.pace.fail_min, self.pace.fail_max,
                             "未判定响应复核前退避", self.log)
            self.log.info("%s吧 响应无法判定（%s），重放一次确认", name, r.msg[:40])
            r2 = self._post_client(cookie, name, form)
            if r2 is not None and r2.kind != "uncertain":
                r = r2
        if r.kind == "ok":
            if r.exp > 0:
                self.log.info("%s吧 签到成功 +%d 经验", name, r.exp)
            else:
                self.log.warn("%s吧 签到成功但经验为 0（可能已签或被限流）", name)
            self.stats["exp"] += r.exp
            return "ok"
        if r.kind == "already":
            self.log.info("%s吧 今日已签（code=%s %s）", name, r.code, r.msg[:30])
            return "already"
        if r.kind == "uncertain":
            self.log.warn("%s吧 两次响应都无 error_code/经验，留待轮末核验", name)
            return "uncertain"
        if r.kind == "expired":
            raise CookieExpired("签到返回未登录: %s" % (r.msg[:80] or r.code))
        if r.kind == "hard":
            self.log.warn("%s吧 硬失败 code=%s %s", name, r.code, r.msg[:60])
            return self._fail(r.code, r.msg)
        if r.kind == "retry":
            self.log.warn("%s吧 瞬时错误重试 %d 次仍失败 code=%s %s",
                          name, tries, r.code, r.msg[:50])
            return self._fail(r.code, r.msg)
        if r.code in proto.TBS_INVALID_CODES:
            self.log.warn("%s吧 tbs 可能失效（code=%s %s）", name, r.code, r.msg[:40])
            return "tbs_invalid"
        self.log.warn("%s吧 失败 code=%s %s", name, r.code, r.msg[:80])
        return self._fail(r.code, r.msg)

    def _sign_web(self, cookie, name, tbs, fallback_tbs):
        """网页接口 /sign/add（无签名，作客户端不可用时的备用）。"""
        use = tbs or fallback_tbs
        if not use:
            self.log.warn("%s吧 缺 tbs，跳过（不重试，避免放大异常请求）", name)
            return self._fail()
        data = {"ie": "utf-8", "kw": name, "tbs": use}
        try:
            _, _, text = self.client.post(
                SIGN_URL, form_headers(cookie), data, retries=self.pace.retry)
        except Exception as e:
            self.log.warn("%s吧 请求失败: %s", name, str(e)[:120])
            return self._fail()
        try:
            d = parse_json(text)
        except Exception:
            # 响应损坏（截断/错误页）不等于签到失败：计失败但不占中止配额，
            # 免得一次网络问题把整轮打停（web 路径没有轮末核验可用）
            self.log.warn("%s吧 返回非 JSON（按软失败处理，不计中止）: %s",
                          name, text[:100])
            self._last_fail = ("", "非 JSON 响应")
            return "soft"
        if not isinstance(d, dict):
            return self._fail()
        err = d.get("error")
        try:
            no = int(d.get("no", -1))
        except (TypeError, ValueError):
            no = -1
        if not err and no == 0:
            rank = ""
            try:
                rank = " 排名%s" % d["data"]["finfo"]["current_rank_info"]["sign_count"]
            except Exception:
                pass
            self.log.info("%s吧 签到成功%s", name, rank)
            return "ok"
        msg = str(err or d.get("error_msg") or "")
        if "已签" in msg or "already" in msg.lower() or no in (1102, 160002, 340010):
            self.log.info("%s吧 今日已签", name)
            return "already"
        if no == 1990055 or "real name" in msg.lower():
            # 未实名：重试和换接口都无解，但不是凭证失效
            self.log.warn("%s吧 账号未实名，无法签到: %s", name, msg[:60])
            return self._fail()
        if "登录" in msg and "未登录" in msg:
            raise CookieExpired("签到返回未登录: %s" % msg)
        if "过快" in msg or "验证码" in msg:
            self.log.warn("%s吧 触发风控（no=%s %s），退避后继续", name, no, msg[:60])
            return self._fail()
        self.log.warn("%s吧 失败: no=%s error=%s", name, no, msg[:100])
        return self._fail(str(no), msg)

    # ---------- 单账号 ----------
    def run_account(self, name, cookie):
        self.log.info("=== 账号 %s ===", name)
        try:
            forums, source = self.fetch_forums(cookie)
        except CookieExpired as e:
            self.log.error("账号 %s 凭证失效: %s", name, e)
            return {"account": name, "error": "cookie_expired", "ok": 0, "fail": 0}
        except Exception as e:
            self.log.error("账号 %s 拉取列表失败: %s", name, str(e)[:120])
            return {"account": name, "error": "list_failed", "ok": 0, "fail": 0}
        if not forums:
            self.log.warn("账号 %s 未解析到关注吧（页面结构可能改版）", name)
            return {"account": name, "error": "empty_list", "ok": 0, "fail": 0}
        if self.protocol == "client_fid":
            # fid 表按账号加载：不同账号关注的吧不同，复用上一个账号的会漏
            self._fid_map = {}
            self._fid_tbs = ""
            self.load_fids(cookie)
            if not self._fid_map:
                self.log.error("账号 %s 取 fid 列表失败，client_fid 不降级到其他协议"
                               "（报告里的协议名必须与实际一致）", name)
                return {"account": name, "ok": 0, "fail": 0, "exp": 0,
                        "error": "fid_failed"}
        self.log.info("列表来源 %s，共 %d 个关注吧，开始逐吧串行签到", source, len(forums))

        exp0 = self.stats["exp"]
        # 整页共享 tbs 兜底（仅当列表页缺 tbs 时才额外请求）
        fallback = ""
        consecutive_fail = 0
        uncertain = []            # 响应无法判定的吧，留到轮末拉列表核验
        attempts = 0
        tbs_refresh = 0
        acc_ok = acc_fail = 0
        acc_error = None
        for idx, (forum, tbs, pre_signed) in enumerate(forums):
            if forum in self.exclude_forums:
                self.log.info("%s吧 在排除名单中，跳过", forum)
                self.stats["skip"] += 1
                self.stats["excluded"] += 1
                continue
            if self.state.done(name, forum):
                self.log.info("%s吧 今日已签（state 跳过）", forum)
                self.stats["skip"] += 1
                continue
            if pre_signed:
                self.log.info("%s吧 服务端标记已签，跳过请求", forum)
                self.stats["already"] += 1
                if not self.dry_run:
                    self.state.mark(name, forum)
                    self.state.save()
                continue
            if not tbs and not fallback:
                if self.protocol in ("client", "client_fid"):
                    fallback = self.fetch_client_tbs(cookie)
                else:
                    fallback = self.fetch_tbs(cookie)
                if fallback:
                    self.log.info("已取得共享 tbs（%s 接口）", self.protocol)
            if (attempts and self.pace.batch_size > 0
                    and attempts % self.pace.batch_size == 0):
                self.log.info("已签 %d 个吧，额外长休息", attempts)
                self.pace._sleep(self.pace.batch_min, self.pace.batch_max,
                                 "批次休息", self.log)
            attempts += 1
            try:
                r = self.sign_one(cookie, forum, tbs, fallback)
                # tbs 疑似失效：每个账号最多刷新 2 次，刷新后重试当前吧一次
                if r == "tbs_invalid" and tbs_refresh < 2:
                    tbs_refresh += 1
                    self.pace._sleep(self.pace.fail_min, self.pace.fail_max,
                                     "tbs 刷新前退避", self.log)
                    new_tbs = self.fetch_client_tbs(cookie)
                    if new_tbs and new_tbs != fallback:
                        self.log.info("%s吧 用新 tbs 重试一次", forum)
                        fallback = new_tbs
                        self._fid_tbs = new_tbs
                        r = self.sign_one(cookie, forum, "", new_tbs)
            except CookieExpired as e:
                self.log.error("账号 %s 中途凭证失效，中止该账号: %s", name, e)
                acc_error = "cookie_expired"
                break
            if r in ("ok", "already"):
                if not self.dry_run:
                    self.state.mark(name, forum)
                    self.state.save()
                self.stats[r] += 1
                if r == "ok":
                    acc_ok += 1   # 「今日已签」单独计入 stats["already"]，不混进成功数
                consecutive_fail = 0
            elif r == "uncertain":
                # 既证明不了签上，也证明不了失败：不 mark state、不计中止配额，
                # 轮末统一拉一次列表核验 is_sign，避免一次误判打停整轮
                uncertain.append(forum)
                self.stats["uncertain"] += 1
            elif r == "soft":
                # 响应损坏：计失败（结果不可信），但不推进中止计数
                self.stats["fail"] += 1
                acc_fail += 1
                _code, _msg = self._last_fail
                self.failures.append({"account": name, "forum": forum,
                                      "code": _code, "msg": _msg[:120]})
            else:
                self.stats["fail"] += 1
                acc_fail += 1
                _code, _msg = self._last_fail
                self.failures.append({"account": name, "forum": forum,
                                      "code": _code, "msg": _msg[:120]})
                if _code in proto.HARD_CODES:
                    # 硬失败（封禁/黑名单/未实名）是该吧的确定状态，重试无意义，
                    # 也不代表账号被风控：不计入连续失败、不触发失败退避，
                    # 整轮继续签后面的吧。应把这类吧加进 exclude_forums，
                    # 下次彻底不再请求。
                    self.log.warn("%s吧 硬失败 code=%s，不计入连续失败",
                                  forum, _code)
                else:
                    consecutive_fail += 1
                    if (self.pace.max_fail_abort > 0
                            and consecutive_fail >= self.pace.max_fail_abort):
                        self.log.error("账号 %s 连续 %d 个吧失败，中止以防风控放大",
                                       name, consecutive_fail)
                        self.stats["abort"] += 1
                        break
                    # 失败后额外退避，避免短时间内连续撞同一错误
                    self.pace._sleep(self.pace.fail_min, self.pace.fail_max,
                                     "失败退避", self.log)
            if idx < len(forums) - 1:
                self.pace.between_signs(self.log)

        if uncertain and not self.dry_run:
            self.log.info("轮末核验 %d 个未判定吧的真实签到状态", len(uncertain))
            try:
                states = self.fetch_sign_states(cookie)
            except CookieExpired as e:
                self.log.error("核验时凭证失效: %s", e)
                states = {}
            for forum in uncertain:
                signed = states.get(forum)
                if signed is True:
                    self.log.info("%s吧 核验：实际已签，计入已签", forum)
                    self.stats["uncertain"] -= 1
                    self.stats["already"] += 1
                    self.state.mark(name, forum)
                    self.state.save()
                elif signed is False:
                    self.log.warn("%s吧 核验：确实未签，计入失败", forum)
                    self.stats["uncertain"] -= 1
                    self.stats["fail"] += 1
                    acc_fail += 1
                else:
                    self.log.warn("%s吧 核验无结果（不在列表或接口异常），保持未判定", forum)
        return {"account": name, "ok": acc_ok, "fail": acc_fail,
                "exp": self.stats["exp"] - exp0, "error": acc_error}

    # ---------- 通知 ----------
    def send_notify(self, summary):
        wh = self.notify.get("webhook")
        if not wh or self.dry_run or not self.notify.get("enabled", True):
            return
        if not str(wh).lower().startswith(("http://", "https://")):
            self.log.warn("webhook 不是 http(s) 地址，已跳过通知")
            return
        import urllib.request
        payload = {
            "title": self.notify.get("title", "贴吧签到报告"),
            "text": summary,
            "desp": summary,
            "msgtype": "text",
            "content": {"text": summary},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            wh, data=body,
            headers={"Content-Type": "application/json",
                     "User-Agent": "tieba-sign/1.0"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                self.log.info("通知已发送 HTTP %s", r.status)
        except Exception as e:
            self.log.warn("通知发送失败: %s", str(e)[:120])
