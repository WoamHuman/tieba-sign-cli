"""H5 每日签到任务（usergrowth page_sign，基础 +5 成长值/天，连签有额外加成）。

与逐吧签到是两套独立奖励：
- 逐吧签到：每个关注吧的经验由服务端返回 sign_bonus_point（客户端口径 6 或 8），见 signer.py
- H5 任务：每天 1 次，基础 +5 成长值，连签加成最高 +15，接口 POST /mo/q/usergrowth/commitUGTaskInfo

接口（见上传的 h5_sign.py / README.md）：
  GET  http://tieba.baidu.com/dc/common/tbs
       必须 http 直连：https 会 301 到 http 并丢 cookie，返回 is_login=0
  GET  https://tieba.baidu.com/mo/q/usergrowth/showUserGrowth
       ?client_type=2&client_version=12.74.7.0
       data.tab_list[].task_type_list[].task_list[] 里 act_type == "page_sign"：
       status 1=未签 2=已签，data.growth_info.value 为成长值
  POST https://tieba.baidu.com/mo/q/usergrowth/commitUGTaskInfo
       form: tbs=<tbs>&act_type=page_sign&client_type=2&cuid=<CUID>
       成功返回 {"no":0,"error":"success"}，无签名、无 App 专有 header

凭证要求：完整 WebView cookie，必须含 CUID（形如 BAC...|0，整串带 |0 后缀）。
只带 BDUSS+STOKEN 的旧配置跑不了 H5，--check 会告警。

幂等：h5_state.json 按天记录 {账号: 结果}，同一天同一账号只提交一次；
已签（status==2）不发 commit。commit 用 retries=0，签到 POST 不是幂等操作。
"""

import json
import os
import re

from .http_client import parse_json

UA = "bdtb for Android 12.74.7.0"
CLIENT_VERSION = "12.74.7.0"
TBS_URL = "http://tieba.baidu.com/dc/common/tbs"
SHOW_URL = ("https://tieba.baidu.com/mo/q/usergrowth/showUserGrowth"
            "?client_type=2&client_version=" + CLIENT_VERSION)
COMMIT_URL = "https://tieba.baidu.com/mo/q/usergrowth/commitUGTaskInfo"
REFERER = "https://tieba.baidu.com/mo/q/hybrid-main-user/taskCenter/hybrid"


class H5Error(Exception):
    pass


class CookieExpired(H5Error):
    pass


def cuid_of(cookie):
    """从 cookie dict 取 CUID，缺失时报错（H5 提交必需）。"""
    cuid = (cookie or {}).get("CUID", "")
    if not cuid:
        raise H5Error("cookie 缺少 CUID（H5 提交必需，从 WebView 登录态复制整条 Cookie）")
    return cuid


def cookie_header(cookie):
    return "; ".join("%s=%s" % (k, v) for k, v in cookie.items())


def h5_headers(cookie, ajax=False):
    h = {
        "User-Agent": UA,
        "Cookie": cookie_header(cookie),
        "Referer": REFERER,
        # showUserGrowth 返回未压缩大 JSON，容易被出口代理中途截断；
        # gzip 后体积小一大截。解压在 http_client._decompress 里做，
        # 截断的 gzip 流也能增量解出已到达的部分。
        "Accept-Encoding": "gzip, deflate",
    }
    if ajax:
        h["Accept"] = "application/json, text/plain, */*"
        h["X-Requested-With"] = "XMLHttpRequest"
    return h


def parse_show(data):
    """解析 showUserGrowth，返回 (status, current, complete_time, growth, uname)。"""
    if not isinstance(data, dict):
        raise H5Error("showUserGrowth 返回非对象")
    if data.get("no") != 0:
        raise H5Error("showUserGrowth error: %s" % data.get("error"))
    d = data.get("data") or {}
    uname = ((d.get("user") or {}).get("uname")) or "?"
    growth = ((d.get("growth_info") or {}).get("value")) or 0
    for tab in d.get("tab_list", []) or []:
        for tt in (tab or {}).get("task_type_list", []) or []:
            for t in (tt or {}).get("task_list", []) or []:
                if (t or {}).get("act_type") == "page_sign":
                    return (int(t.get("status", 0)), int(t.get("current", 0)),
                            int(t.get("complete_time", 0)), int(growth), uname)
    raise H5Error("page_sign task not found")


def parse_show_partial(text):
    """容错解析被截断的 showUserGrowth 文本。

    出口代理中途掐断响应时 JSON 不完整，但 page_sign 任务字段和
    growth_info 往往已在前半段到达。用正则在 act_type 附近窗口里
    抠 status/current/complete_time，抠不到就抛 H5Error。
    返回值同 parse_show。
    """
    if not text:
        raise H5Error("showUserGrowth 空响应")
    m = re.search(r'"act_type"\s*:\s*"page_sign"', text)
    if not m:
        raise H5Error("page_sign task not found (partial)")
    window = text[max(0, m.start() - 600):m.end() + 600]

    def _int_field(name, default=None):
        mm = re.search(r'"%s"\s*:\s*(\d+)' % name, window)
        return int(mm.group(1)) if mm else default

    status = _int_field("status")
    if status is None:
        raise H5Error("page_sign status not found (partial)")
    current = _int_field("current", 0)
    complete_time = _int_field("complete_time", 0)
    growth = 0
    gm = re.search(r'"growth_info"\s*:\s*\{[^}]*?"value"\s*:\s*(\d+)', text)
    if gm:
        growth = int(gm.group(1))
    uname = "?"
    um = re.search(r'"uname"\s*:\s*"([^"]*)"', text)
    if um:
        uname = um.group(1)
    return (status, current, complete_time, growth, uname)


class H5State:
    """H5 每日幂等状态：同一天同一账号只提交一次。文件 600。"""

    def __init__(self, path, today):
        self.path = path
        self.today = today
        self.data = {"date": today, "accounts": {}}
        self.load_error = None
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict) and old.get("date") == today \
                        and isinstance(old.get("accounts"), dict):
                    self.data = old
            except Exception as e:
                self.load_error = "h5 state 读取失败: %s" % str(e)[:80]
        self.data["date"] = today
        self.data.setdefault("accounts", {})
        self._dirty = False

    def done(self, account):
        return account in self.data["accounts"]

    def result(self, account):
        return self.data["accounts"].get(account)

    def mark(self, account, result):
        self.data["accounts"][account] = result
        self._dirty = True

    def save(self):
        if not self.path or not self._dirty:
            return None
        tmp = self.path + ".tmp"
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except OSError as e:
            return "写入 h5 state 失败: %s" % str(e)[:80]
        self._dirty = False
        return None


class H5Daily:
    def __init__(self, client, log, dry_run=False, state_path=None, today=None):
        self.client = client
        self.log = log
        self.dry_run = dry_run
        self.state = H5State(state_path, today) if state_path else None

    def get_tbs(self, cookie):
        _, _, text = self.client.get(TBS_URL, h5_headers(cookie), retries=1)
        d = parse_json(text)
        if not isinstance(d, dict) or not d.get("tbs"):
            if str(d.get("is_login", "1")) in ("0", "False", "false"):
                raise CookieExpired("H5 tbs 返回 is_login=0，BDUSS 已失效")
            raise H5Error("tbs empty: %s" % str(d)[:120])
        if str(d.get("is_login", "1")) in ("0", "False", "false"):
            raise CookieExpired("H5 tbs 返回 is_login=0，BDUSS 已失效")
        return d["tbs"]

    def get_sign_task(self, cookie):
        _, _, text = self.client.get(SHOW_URL, h5_headers(cookie, ajax=True),
                                     retries=2)
        try:
            return parse_show(parse_json(text))
        except (ValueError, H5Error):
            # 响应被截断时 JSON 解析失败，退回正则容错解析
            result = parse_show_partial(text)
            self.log.warn("showUserGrowth 响应不完整，已用容错解析")
            return result

    def run(self, name, cookie):
        """返回 dict：{account, ok, result, uname, growth_before/after, delta, error}。

        result: signed / already_signed / skipped_state / verify_failed / error
        dry-run 只查询不提交、不写 state。
        """
        out = {"account": name, "ok": False}
        try:
            if self.state and self.state.done(name):
                prev = self.state.result(name) or {}
                out.update(ok=bool(prev.get("ok")), result="skipped_state",
                           uname=prev.get("uname", "?"),
                           growth_after=prev.get("growth_after"),
                           delta=prev.get("delta", 0))
                self.log.info("H5 每日任务 %s 今日已做（state 跳过）", name)
                return out
            cuid_of(cookie)
            status, _cur, _ct, growth, uname = self.get_sign_task(cookie)
            out.update(uname=uname, growth_before=growth, before_status=status)
            if status == 2:
                out.update(ok=True, result="already_signed", growth_after=growth,
                           delta=0)
                self.log.info("H5 每日任务 %s 今日已签（%s，成长值 %s）",
                              name, uname, growth)
            else:
                if self.dry_run:
                    out.update(ok=True, result="dry_run_would_sign",
                               growth_after=growth, delta=0)
                    self.log.info("[DRY-RUN] H5 每日任务 %s 未签，将提交（%s）",
                                  name, uname)
                else:
                    tbs = self.get_tbs(cookie)
                    _, _, text = self.client.post(
                        COMMIT_URL, h5_headers(cookie),
                        {"tbs": tbs, "act_type": "page_sign",
                         "client_type": 2, "cuid": cuid_of(cookie)},
                        retries=0)
                    r = parse_json(text)
                    out["commit_resp"] = {"no": r.get("no"), "error": r.get("error")}
                    if r.get("no") != 0:
                        raise H5Error("commit failed: %s" % r.get("error"))
                    # 2 秒后复核状态，不以 commit 返回为准
                    import time
                    time.sleep(2)
                    status2, _c2, ct2, growth2, _u2 = self.get_sign_task(cookie)
                    out.update(after_status=status2, growth_after=growth2,
                               complete_time=ct2, delta=growth2 - growth)
                    if status2 == 2:
                        out.update(ok=True, result="signed")
                        self.log.info("H5 每日任务 %s 签到成功 +%s 成长值（%s）",
                                      name, growth2 - growth, uname)
                    else:
                        out.update(ok=False, result="verify_failed")
                        self.log.warn("H5 每日任务 %s 提交后复核未签（status=%s）",
                                      name, status2)
            if self.state and not self.dry_run and out.get("ok"):
                self.state.mark(name, {"ok": True, "result": out["result"],
                                       "uname": out.get("uname"),
                                       "growth_after": out.get("growth_after"),
                                       "delta": out.get("delta", 0)})
                err = self.state.save()
                if err:
                    self.log.warn("%s", err)
        except CookieExpired as e:
            out.update(result="error", error="cookie_expired: %s" % e)
            self.log.error("H5 每日任务 %s 凭证失效: %s", name, e)
        except Exception as e:
            out.update(result="error",
                       error="%s: %s" % (type(e).__name__, str(e)[:120]))
            self.log.error("H5 每日任务 %s 失败: %s", name, str(e)[:120])
        return out
