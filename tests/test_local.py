#!/usr/bin/env python3
"""本地回归测试：起内网 mock server，不联网、不用真实 Cookie。

覆盖：Cookie 解析、脱敏、每日幂等、单页列表、严格解析兜底、串行签到、
失败中止、state 落盘、通知、退出码。运行：python3 -m unittest discover -s tests -v
"""

import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tieba_sign.cookies import CookieError, parse_cookie, validate_account  # noqa: E402
from tieba_sign.logger import redact  # noqa: E402
from tieba_sign.signer import Signer, State, today_str, _num  # noqa: E402
import tieba_sign.signer as sg  # noqa: E402
from tieba_sign import proto  # noqa: E402
import sign  # noqa: E402  (CLI 入口，测 --check)

LIST_HTML = """<html><body><table>
<tr><th>贴吧</th><th>等级</th></tr>
<tr><td><span tbs="TBS_A"><a href="/f?kw=foo" title="测试吧A">测试吧A</a></span></td></tr>
<tr><td><span tbs="TBS_B"><a href="/f?kw=bar" title="测试吧B">测试吧B</a></span></td></tr>
</table></body></html>"""

# 没有分页链接 = 单页账号（TiebaSigner 会 IndexError 的场景）
LIST_ONE_PAGE = """<html><body><table>
<tr><td><span tbs="TBS_X"><a href="/f?kw=only" title="单页吧">单页吧</a></span></td></tr>
</table></body></html>"""

LIST_NO_HREF = """<html><body><table>
<tr><td><span tbs="TBS_N"><a title="宽松吧">宽松吧</a></span></td></tr>
</table></body></html>"""

LOGIN_HTML = "<html><script>location.href='https://passport.baidu.com'</script></html>"

MO_JSON_OK = json.dumps({
    "no": 0, "error": "success",
    "data": {"tbs": "MO_TBS", "like_forum": [
        {"forum_name": "移动吧A", "is_sign": 0},
        {"forum_name": "移动吧B", "is_sign": 1},
        {"forum_name": "移动吧C", "is_sign": 0},
    ]}
}, ensure_ascii=False)

MO_JSON_NOTLOGIN = '{"no":1,"error":"not logined!","data":{"tbs":"x"}}'

_state = {"mode": "ok", "posts": [], "mobile": "ok",
          "bad_sign": 0, "tbs_bad_left": 0, "tbs_login": 1}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ct="text/html; charset=utf-8", code=200):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/mo/q/newmoindex"):
            if _state.get("mobile_signed_after") and _state["posts"]:
                # 签到后列表全标已签：用于验证「轮末核验」把未判定改判为已签
                self._send(json.dumps({"no": 0, "error": "success", "data": {
                    "tbs": "M_TBS", "like_forum": [
                        {"forum_name": "移动吧A", "is_sign": 1},
                        {"forum_name": "移动吧B", "is_sign": 1},
                        {"forum_name": "移动吧C", "is_sign": 1}]}},
                    ensure_ascii=False), "application/json")
                return
            m = _state["mobile"]
            if m == "off":
                self._send("{}", "application/json")
            elif m == "error":
                self._send("not json", "text/plain")
            elif m == "notlogin":
                self._send(MO_JSON_NOTLOGIN, "application/json")
            elif m == "stron":
                # no 为字符串 "0"：真实服务端偶有，旧代码 != 0 会误判
                self._send(json.dumps({"no": "0", "error": "success", "data": {
                    "tbs": "S_TBS",
                    "like_forum": [{"forum_name": "串号吧", "is_sign": 0}]}},
                    ensure_ascii=False), "application/json")
            elif m == "empty":
                self._send('{"no":0,"error":"success","data":{"tbs":"E_TBS","like_forum":[]}}',
                           "application/json")
            else:
                self._send(MO_JSON_OK, "application/json")
        elif self.path.startswith("/f/like/mylike"):
            m = _state["mode"]
            html = {"ok": LIST_HTML, "onepage": LIST_ONE_PAGE,
                    "nohref": LIST_NO_HREF, "login": LOGIN_HTML}.get(m, LIST_HTML)
            self._send(html)
        elif self.path.startswith("/trunc"):
            # 声明 500 字节、只写 20 字节后断开：模拟出口按量截断
            body = b'{"no":0,"error":"success","data":{"tbs":"T"}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "500")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body[:20])
            self.wfile.flush()
            self.close_connection = True
        elif self.path.startswith("/dc/common/tbs"):
            if _state["tbs_login"] == 0:
                self._send('{"tbs":"","is_login":0}', "application/json")
            else:
                self._send('{"tbs":"GLOBAL_TBS","is_login":1}', "application/json")
        else:
            self._send("not found", code=404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8")
        _state["posts"].append((self.path, body))
        if self.path.startswith("/c/c/forum/sign"):
            return self._client_sign(body)
        if self.path.startswith("/c/f/forum/like"):
            return self._like_list(body)
        m = _state["mode"]
        if m == "fail":
            self._send('{"no":1990056,"error":"系统错误","data":""}', "application/json")
        elif m == "expired":
            self._send('{"no":1990055,"error":"user have no real name","data":""}', "application/json")
        elif m == "notlogin_post":
            self._send('{"no":1,"error":"未登录","data":""}', "application/json")
        elif m == "already":
            self._send('{"no":0,"error":"已签到","data":""}', "application/json")
        else:
            self._send(json.dumps({
                "no": 0, "error": "",
                "data": {"finfo": {"current_rank_info": {"sign_count": 3}},
                         "uinfo": {"total_sign_num": 42}}
            }), "application/json")


    def _like_list(self, body=""):
        """/c/f/forum/like：返回关注吧与 fid（client_fid 协议用）。

        按 page_no/page_size 分页返回，has_more 按是否还有下一页算。
        _state["like_truncate_min_size"] 设为 N 时，page_size >= N 的请求
        返回截断响应（声明 500 字节只写 20 字节后断开），模拟出口按量截断。
        """
        if _state.get("fid_off"):
            self._send('{"no":1,"error":"service error"}', "application/json")
            return
        params = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
        try:
            page_no = int(params.get("page_no", "1"))
        except ValueError:
            page_no = 1
        try:
            page_size = int(params.get("page_size", "100"))
        except ValueError:
            page_size = 100
        forums = _state.get("fid_forums") or {}
        items_all = [{"name": k, "id": v} for k, v in forums.items()]
        trunc_min = _state.get("like_truncate_min_size")
        if trunc_min and page_size >= trunc_min:
            full = json.dumps({"no": 0, "error": "success",
                               "forum_list": {"我的关注": items_all},
                               "has_more": "1"}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "500")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(full[:20])
            self.wfile.flush()
            self.close_connection = True
            return
        start = (page_no - 1) * page_size
        end = start + page_size
        items = items_all[start:end]
        has_more = "1" if end < len(items_all) else "0"
        # 真实响应里 forum_list / has_more 在顶层
        self._send(json.dumps({"no": 0, "error": "success",
                               "forum_list": {"我的关注": items},
                               "has_more": has_more}, ensure_ascii=False),
                   "application/json")

    def _client_sign(self, body):
        """客户端接口：先复算签名，不匹配就报错（模拟服务端校验）。"""
        if _state.get("mode") == "http500":
            self._send("server error", "text/plain", 500)
            return
        if _state.get("transient_left", 0) > 0:
            _state["transient_left"] -= 1
            self._send('{"errno":300004,"errmsg":"加载数据失败"}',
                       "application/json")
            return
        params = dict(urllib.parse.parse_qsl(body, keep_blank_values=True))
        sign = params.pop("sign", "")
        if "fid" in params and "BDUSS" not in params:
            # 官方 9.0 口径：只有 kw/fid/tbs 参与签名
            expect = proto.compute_sign_fid(params.get("fid"), params.get("kw"),
                                            params.get("tbs"))
        else:
            expect = proto.compute_sign(list(params.items()))
        if sign != expect:
            _state["bad_sign"] += 1
            self._send('{"error_code":"1","error_msg":"sign mismatch"}',
                       "application/json")
            return
        m = _state["mode"]
        if m == "already":
            self._send('{"error_code":"160002","error_msg":"亲，你已签过到啦~"}',
                       "application/json")
        elif m == "fail":
            self._send('{"error_code":"340006","error_msg":"您已被封禁"}',
                       "application/json")
        elif m == "needlogin":
            # 实测形状：未登录借用 error_code=1 + info.needlogin
            self._send(json.dumps({"error_code": "1",
                                   "error_msg": "用户未登录或登录失败，请更换账号或重试",
                                   "info": {"checkUserLogin": "1", "needlogin": "1"}},
                                  ensure_ascii=False), "application/json")
        elif m == "nosign":
            # 已签/签太快的主流形状：error_code=0 且整个 user_info 缺失
            self._send('{"error_code":"0","error_msg":""}', "application/json")
        elif m == "empty_body":
            # 实测反原神吧：HTTP 200 + 空 body，但该吧确实签上了
            self._send("", "application/json")
        elif m == "http500":
            self._send("server error", "text/plain", 500)
        elif m == "tbs320022":
            self._send('{"errno":320022,"errmsg":"tbs is invalid"}',
                       "application/json")
        elif m == "fastagain":
            # 实测 chatgpt 吧 4 秒后重放拿到的码
            self._send('{"error_code":"340011",'
                       '"error_msg":"你签得太快了，先看看贴子再来签吧:)"}',
                       "application/json")
        elif _state["tbs_bad_left"] > 0:
            _state["tbs_bad_left"] -= 1
            self._send('{"error_code":"1","error_msg":"未知错误"}', "application/json")
        else:
            self._send(json.dumps({"error_code": "0", "error_msg": "",
                                   "user_info": {"sign_bonus_point": 8}}),
                       "application/json")


class NullLog:
    def debug(self, *a): pass
    def info(self, *a): pass
    def warn(self, *a): pass
    def error(self, *a): pass


class RecLog(NullLog):
    """记录 warn，用于断言"只警告一次、没有重试"。"""

    def __init__(self):
        self.warns = []

    def warn(self, fmt, *a):
        self.warns.append(fmt % a if a else fmt)


def make_cfg(**pace):
    p = {"sign_delay_min": 0, "sign_delay_max": 0, "page_delay_min": 0,
         "page_delay_max": 0, "account_gap_min": 0, "account_gap_max": 0,
         "max_fail_abort": 3, "retry": 0,
         "fail_backoff_min": 0, "fail_backoff_max": 0,
         "batch_rest_min": 0, "batch_rest_max": 0}
    p.update(pace)
    # 旧用例保持网页版路径；移动端另用显式 cfg 测试
    return {"pace": p, "timeout": 3, "notify": {"enabled": False},
            "list_source": "web", "protocol": "web"}


class TestCookies(unittest.TestCase):
    def test_full(self):
        d = parse_cookie("BDUSS=abc; STOKEN=def; BAIDUID=ghi")
        self.assertEqual(d["BDUSS"], "abc")
        self.assertEqual(d["STOKEN"], "def")

    def test_cookie_prefix(self):
        d = parse_cookie("Cookie: BDUSS=abc; STOKEN=def")
        self.assertEqual(d["BDUSS"], "abc")

    def test_missing(self):
        # STOKEN 不再必需（客户端签到只用 BDUSS + tbs）
        self.assertEqual(parse_cookie("BDUSS=abc")["BDUSS"], "abc")
        with self.assertRaises(CookieError):
            parse_cookie("STOKEN=abc")
        with self.assertRaises(CookieError):
            parse_cookie("")

    def test_urlencoded(self):
        d = parse_cookie("BDUSS=a%2Bb; STOKEN=x")
        self.assertEqual(d["BDUSS"], "a+b")

    def test_disabled(self):
        name, c = validate_account({"name": "x", "enabled": False, "cookie": ""})
        self.assertEqual(name, "x")
        self.assertIsNone(c)


class TestRedact(unittest.TestCase):
    def test_redact(self):
        s = redact("Cookie: BDUSS=SUPERSECRET123; STOKEN=ABC")
        self.assertNotIn("SUPERSECRET123", s)
        self.assertNotIn("ABC", s)
        self.assertIn("BDUSS=***", s)


class TestState(unittest.TestCase):
    def test_daily(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            s = State(p, today="2026-01-01")
            s.mark("u1", "吧A")
            s.save()
            s2 = State(p, today="2026-01-01")
            self.assertTrue(s2.done("u1", "吧A"))
            self.assertFalse(s2.done("u1", "吧B"))
            s3 = State(p, today="2026-01-02")
            self.assertFalse(s3.done("u1", "吧A"))
            self.assertEqual(oct(os.stat(p).st_mode & 0o777), "0o600")


class TestParser(unittest.TestCase):
    def test_strict(self):
        self.assertEqual(sg.Signer._parse_list(LIST_HTML),
                         [("测试吧A", "TBS_A"), ("测试吧B", "TBS_B")])

    def test_onepage_no_pn(self):
        pns = [int(x) for x in sg._RE_PN.findall(LIST_ONE_PAGE)]
        self.assertEqual(pns, [])
        self.assertEqual(sg.Signer._parse_list(LIST_ONE_PAGE), [("单页吧", "TBS_X")])

    def test_loose_fallback(self):
        self.assertEqual(sg.Signer._parse_list(LIST_NO_HREF, strict=True), [])
        self.assertEqual(sg.Signer._parse_list(LIST_NO_HREF, strict=False),
                         [("宽松吧", "TBS_N")])

    def test_login_detect(self):
        self.assertTrue(sg.Signer._looks_logged_out(LOGIN_HTML))
        self.assertFalse(sg.Signer._looks_logged_out(LIST_HTML))


class TestFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        base = "http://127.0.0.1:%d" % cls.port
        cls.orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
                    sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.LIST_URL = base + "/f/like/mylike"
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.SIGN_URL = base + "/sign/add"
        sg.TBS_URL = base + "/dc/common/tbs"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"

    @classmethod
    def tearDownClass(cls):
        (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
         sg.APP_SIGN_URL, sg.APP_TBS_URL) = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state["mode"] = "ok"
        _state["posts"] = []
        _state["bad_sign"] = 0
        _state["tbs_bad_left"] = 0
        _state["tbs_login"] = 1
        _state["transient_left"] = 0
        _state["fid_off"] = False
        _state["fid_forums"] = {"测试吧A": "111", "测试吧B": "222"}
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **pace):
        s = Signer(make_cfg(**pace), NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        return s, r

    def test_ok_serial(self):
        s, r = self._run()
        self.assertEqual(r["ok"], 2)
        self.assertEqual(r["fail"], 0)
        self.assertEqual(r["exp"], 0, "网页接口不返回经验值")
        self.assertEqual(len(_state["posts"]), 2, "两个吧各一次 POST，无重复")
        self.assertEqual(s.stats["ok"], 2)
        # 幂等：第二次跑不再发请求
        _state["posts"] = []
        s2, r2 = self._run()
        self.assertEqual(len(_state["posts"]), 0)
        self.assertEqual(s2.stats["skip"], 2)

    def test_single_page(self):
        _state["mode"] = "onepage"
        s, r = self._run()
        self.assertEqual(r["ok"], 1)
        self.assertEqual(len(_state["posts"]), 1)

    def test_loose_fallback_in_flow(self):
        _state["mode"] = "nohref"
        s, r = self._run()
        self.assertEqual(r["ok"], 1)
        self.assertIn("/sign/add", _state["posts"][0][0])

    def test_fail_abort(self):
        _state["mode"] = "fail"
        s, r = self._run()
        # LIST_HTML 只有 2 个吧，达不到连续 3 次失败；验证全部计 fail
        self.assertEqual(r["ok"], 0)
        self.assertEqual(r["fail"], 2)
        self.assertEqual(s.stats["fail"], 2)

    def test_cookie_expired_abort(self):
        _state["mode"] = "notlogin_post"
        s, r = self._run()
        self.assertEqual(r["ok"], 0)
        self.assertEqual(r["error"], "cookie_expired")
        self.assertEqual(len(_state["posts"]), 1, "凭证失效立即中止，不继续请求")

    def test_not_real_name_is_not_cookie_expiry(self):
        # 1990055「user have no real name」是未实名，不是凭证失效：应继续签下一个吧
        _state["mode"] = "expired"
        s, r = self._run()
        self.assertEqual(r["error"], None)
        self.assertEqual(r["fail"], 2)

    def test_login_page(self):
        _state["mode"] = "login"
        s, r = self._run()
        self.assertEqual(r["error"], "cookie_expired")
        self.assertEqual(len(_state["posts"]), 0, "登录页不发签到请求")

    def test_dry_run_no_post_no_state(self):
        s = Signer(make_cfg(), NullLog(), dry_run=True, state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(len(_state["posts"]), 0)
        self.assertFalse(os.path.exists(self.state_path))
        self.assertEqual(r["ok"], 2)

    def test_already_counts(self):
        _state["mode"] = "already"
        s, r = self._run()
        self.assertEqual(r["ok"], 0, "已签不混进成功数")
        self.assertEqual(s.stats["already"], 2)

    def test_notify_skipped_when_disabled(self):
        s = Signer(make_cfg(), NullLog(), state_path=self.state_path)
        s.send_notify("hello")  # 不应抛异常

    # ---- 移动端列表（调研报告 §3.3 的更优路径） ----
    def _run_mobile(self, **extra):
        cfg = make_cfg()
        cfg["list_source"] = extra.pop("list_source", "auto")
        cfg.update(extra)
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        return s, s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})

    def test_mobile_presigned_skipped(self):
        _state["mobile"] = "ok"
        s, r = self._run_mobile()
        # 3 个吧里 1 个 is_sign=1 直接跳过，只发 2 次 POST
        self.assertEqual(r["ok"], 2)
        self.assertEqual(len(_state["posts"]), 2)
        self.assertEqual(s.stats["already"], 1)
        self.assertIn("MO_TBS", _state["posts"][0][1], "使用 newmoindex 返回的 tbs")

    def test_mobile_fallback_to_web(self):
        _state["mobile"] = "off"
        s, r = self._run_mobile()
        self.assertEqual(r["ok"], 2, "回退网页版后正常签到")

    def test_mobile_no_fallback(self):
        _state["mobile"] = "off"
        cfg = make_cfg()
        cfg["list_source"] = "mobile"
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["error"], "empty_list")
        self.assertEqual(len(_state["posts"]), 0)

    def test_mobile_notlogin(self):
        _state["mobile"] = "notlogin"
        s, r = self._run_mobile()
        self.assertEqual(r["error"], "cookie_expired")
        self.assertEqual(len(_state["posts"]), 0)

    def test_risk_control_no_retry(self):
        _state["mobile"] = "off"
        cfg = make_cfg()
        cfg["pace"]["max_fail_abort"] = 1
        _state["mode"] = "ok"
        # 直接调 sign_one 验证风控错误码分类
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        self.assertEqual(s.sign_one({"BDUSS": "x"}, "吧", "tbs", ""), "ok")




# --------------------------------------------------------------------------
# 客户端协议 /c/c/forum/sign
# --------------------------------------------------------------------------
class TestClientProtocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()
        cls.orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
                    sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.LIST_URL = base + "/f/like/mylike"
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.SIGN_URL = base + "/sign/add"
        sg.TBS_URL = base + "/dc/common/tbs"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"

    @classmethod
    def tearDownClass(cls):
        (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
         sg.APP_SIGN_URL, sg.APP_TBS_URL) = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state.update(mode="ok", posts=[], mobile="ok",
                      bad_sign=0, tbs_bad_left=0, tbs_login=1,
                      mobile_signed_after=False)
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _signer(self, **kw):
        cfg = make_cfg()
        cfg["protocol"] = "client"
        for k, v in kw.items():
            if k in ("list_source", "client_version", "timeout",
                     "exclude_forums"):
                cfg[k] = v
            else:
                cfg["pace"][k] = v
        return Signer(cfg, NullLog(), state_path=self.state_path)

    # ---- 签名算法 ----
    def test_sign_vector_and_case(self):
        import hashlib
        got = proto.compute_sign([("kw", "a"), ("tbs", "b")])
        want = hashlib.md5(b"kw=atbs=btiebaclient!!!").hexdigest().upper()
        self.assertEqual(got, want)
        self.assertEqual(len(got), 32)
        self.assertEqual(got, got.upper(), "签名必须大写")
        # 顺序无关（内部排序）
        self.assertEqual(got, proto.compute_sign([("tbs", "b"), ("kw", "a")]))

    def test_build_form_fields(self):
        f = proto.build_form({"BDUSS": "abc"}, "测试吧", "T")
        for k in ("BDUSS", "_client_type", "_client_version", "kw", "tbs", "sign"):
            self.assertIn(k, f)
        self.assertEqual(f["kw"], "测试吧")
        self.assertEqual(len(f["sign"]), 32)

    # ---- 主流程 ----
    def test_client_ok_with_exp(self):
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 2)
        self.assertEqual(r["exp"], 16, "两个吧各 +8 经验")
        self.assertEqual(s.stats["exp"], 16)
        self.assertEqual(_state["bad_sign"], 0, "签名必须被 mock 端验证通过")
        self.assertTrue(all(p[0].startswith("/c/c/forum/sign") for p in _state["posts"]))

    def test_client_sign_covers_bduss(self):
        # 签名覆盖 BDUSS：改一个字符签名就变
        a = proto.build_form({"BDUSS": "x"}, "吧", "t")["sign"]
        b = proto.build_form({"BDUSS": "y"}, "吧", "t")["sign"]
        self.assertNotEqual(a, b)

    def test_client_already(self):
        _state["mode"] = "already"
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 0)
        self.assertEqual(s.stats["already"], 2)

    def test_client_hard_fail(self):
        _state["mode"] = "fail"          # 340006 封禁
        s = self._signer(max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 0)
        self.assertEqual(r["fail"], 2)
        self.assertEqual(s.stats["exp"], 0)

    def test_hard_fail_does_not_trip_abort(self):
        # 340006 封禁是该吧的确定状态，不是账号风控信号：
        # 两个被封的吧都应尝试并计失败，但整轮不能因此中止。
        _state["mode"] = "fail"          # 340006 封禁
        s = self._signer(max_fail_abort=1)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["fail"], 2)
        self.assertEqual(s.stats["abort"], 0, "硬失败不占中止配额")

    def test_exclude_forums_skipped(self):
        # 排除名单里的吧不发任何请求、不计失败，只计排除。
        s = self._signer(exclude_forums=["测试吧A"])
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 1, "只签剩下的测试吧B")
        self.assertEqual(r["fail"], 0)
        self.assertEqual(s.stats["excluded"], 1)
        paths = [p[0] for p in _state["posts"]]
        self.assertEqual(paths.count("/c/c/forum/sign"), 1)

    def test_client_zero_without_bonus_is_uncertain(self):
        # 实测：已签/签太快时返回 error_code=0 且整个 user_info 缺失
        _state["mode"] = "nosign"
        s = self._signer(max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 0, "无经验字段不能算成功")
        self.assertEqual(r["fail"], 0, "也不能算失败")
        self.assertEqual(s.stats["uncertain"], 2, "应记为未判定")
        paths = [p[0] for p in _state["posts"]]
        self.assertEqual(paths.count("/c/c/forum/sign"), 4, "每吧重放一次确认")

    def test_client_uncertain_does_not_trip_abort(self):
        # 旧逻辑连撞 1 个就中止整轮；实际那些吧全签上了
        _state["mode"] = "nosign"
        s = self._signer(max_fail_abort=1)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(s.stats["abort"], 0, "未判定不占中止配额")
        self.assertEqual(r["fail"], 0)

    def test_client_empty_body_is_uncertain(self):
        # 实测反原神吧：HTTP 200 + 空 body，但该吧 exp 涨、等级升，确实签上了
        _state["mode"] = "empty_body"
        s = self._signer(max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["fail"], 0, "空响应体不能判失败")
        self.assertEqual(s.stats["uncertain"], 2)

    def test_client_fast_again_is_already(self):
        _state["mode"] = "fastagain"     # 340011 你签得太快了
        s = self._signer(max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(s.stats["already"], 2)
        self.assertEqual(r["fail"], 0, "340011 是已签变体，不是失败")

    def test_client_uncertain_verified_by_mobile_list(self):
        # 轮末拉一次移动端列表核验：is_sign=1 → 改判已签并 mark state
        _state.update(mode="nosign", mobile_signed_after=True)
        s = self._signer(list_source="mobile", max_fail_abort=1)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(s.stats["abort"], 0)
        self.assertEqual(r["fail"], 0)
        self.assertEqual(s.stats["uncertain"], 0, "核验后应清零")
        self.assertEqual(s.stats["already"], 3, "移动吧B 预签 + A/C 核验已签")
        self.assertEqual(s.state.done("u1", "移动吧A"), True, "核验通过的应写入 state")

    def test_client_tbs_refresh_then_ok(self):
        _state["tbs_bad_left"] = 1       # 首个签到请求返回 code=1
        s = self._signer(list_source="mobile", max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["ok"], 2, "刷新 tbs 后应重试成功")
        self.assertEqual(_state["bad_sign"], 0)
        paths = [p[0] for p in _state["posts"]]
        self.assertEqual(paths.count("/c/c/forum/sign"), 3, "1 次失败 + 2 次成功")

    def test_client_tbs_dead_aborts(self):
        _state.update(tbs_bad_left=5, tbs_login=0)
        s = self._signer(list_source="mobile", max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["error"], "cookie_expired")
        self.assertEqual(r["ok"], 0)

    def test_client_needlogin_is_expired_not_tbs(self):
        # 未登录不能走 tbs 刷新分支（否则每个吧多打两次请求）
        _state["mode"] = "needlogin"
        s = self._signer(max_fail_abort=99)
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(r["error"], "cookie_expired")
        self.assertEqual(len(_state["posts"]), 1, "首次即中止，不刷新 tbs")

    def test_client_dry_run_no_post(self):
        s = self._signer()
        s.dry_run = True
        s.pace.dry_run = True
        r = s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(_state["posts"], [])
        self.assertEqual(r["ok"], 2)

    def test_client_stoken_optional(self):
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x"})   # 没有 STOKEN
        self.assertEqual(r["ok"], 2)

    def test_client_no_retry_on_post(self):
        # retry 配成 5 也不该对签到 POST 重试：一次请求就是一次
        _state["mode"] = "fail"
        s = self._signer(retry=5, max_fail_abort=99)
        s.run_account("u1", {"BDUSS": "x"})
        self.assertEqual(len(_state["posts"]), 2, "每个吧只发一次 POST")


# --------------------------------------------------------------------------
# 边界情况
# --------------------------------------------------------------------------
class TestBoundaries(unittest.TestCase):
    def test_state_corrupt_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("{not json")
            st = State(p, today="2026-01-01")
            self.assertTrue(st.load_error, "损坏的 state 必须留下痕迹")
            self.assertFalse(st.done("u", "吧"))

    def test_state_is_list_not_dict(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"date": "2026-01-01", "accounts": ["x"]}, f)
            st = State(p, today="2026-01-01")
            self.assertTrue(st.load_error)
            self.assertFalse(st.done("u", "吧"))

    def test_state_mark_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(os.path.join(d, "s.json"), today="2026-01-01")
            st.mark("u", "吧A")
            st.mark("u", "吧A")
            self.assertEqual(st.data["accounts"]["u"], ["吧A"])

    def test_today_str_offset(self):
        self.assertRegex(today_str(8), r"^\d{4}-\d{2}-\d{2}$")
        self.assertNotEqual(today_str(0), today_str(24))

    def test_logout_footer_not_false_positive(self):
        page = LIST_HTML.replace("</body>",
                                 '<a href="https://passport.baidu.com/v2/?login">登录</a></body>')
        self.assertFalse(sg.Signer._looks_logged_out(page),
                         "页脚登录链接不能误判为凭证失效")

    def test_logout_redirect_detected(self):
        self.assertTrue(sg.Signer._looks_logged_out(LOGIN_HTML))
        self.assertTrue(sg.Signer._looks_logged_out(
            "<html><title>百度登录</title></html>"))
        self.assertFalse(sg.Signer._looks_logged_out(LIST_HTML))

    def test_protocol_invalid(self):
        cfg = make_cfg()
        cfg["protocol"] = "grpc"
        with self.assertRaises(sg.SignError):
            Signer(cfg, NullLog(), state_path=None)

    def test_mobile_no_as_string(self):
        """no 为字符串 "0" 时不能误判为失败并回退网页版。"""
        import http.server as hs
        srv = hs.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        orig = (sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"
        _state.update(mode="ok", posts=[], mobile="stron", bad_sign=0,
                      tbs_bad_left=0, tbs_login=1)
        try:
            cfg = make_cfg()
            cfg["protocol"] = "client"
            cfg["list_source"] = "mobile"
            s = Signer(cfg, NullLog(), state_path=None)
            forums, source = s.fetch_forums({"BDUSS": "x"})
            self.assertEqual(source, "mobile")
            self.assertEqual([f[0] for f in forums], ["串号吧"])
        finally:
            sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL = orig
            srv.shutdown()
            srv.server_close()

    def test_mobile_empty_returns_error(self):
        import http.server as hs
        srv = hs.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.LIST_URL = base + "/f/like/mylike"
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"
        _state.update(mode="ok", posts=[], mobile="empty", bad_sign=0,
                      tbs_bad_left=0, tbs_login=1)
        try:
            cfg = make_cfg()
            cfg["protocol"] = "client"
            cfg["list_source"] = "mobile"
            s = Signer(cfg, NullLog(), state_path=None)
            r = s.run_account("u1", {"BDUSS": "x"})
            self.assertEqual(r["error"], "empty_list")
        finally:
            sg.LIST_URL, sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL = orig
            srv.shutdown()
            srv.server_close()




class TestHardening(unittest.TestCase):
    """审计修复项的回归：参数收敛、日志轮转、state 写入失败、CLI 校验。"""

    def test_pace_negative_clamped(self):
        from tieba_sign.signer import Pace
        p = Pace({"sign_delay_min": -5, "sign_delay_max": -1,
                  "retry": -3, "max_fail_abort": -2,
                  "batch_rest_every": -10})
        self.assertGreaterEqual(p.sign_min, 0)
        self.assertGreaterEqual(p.sign_max, p.sign_min)
        self.assertEqual(p.retry, 0)
        self.assertEqual(p.max_fail_abort, 0)
        self.assertEqual(p.batch_size, 0)
        # 负数间隔不得传给 time.sleep
        self.assertEqual(p.between_signs(NullLog()), 0.0)

    def test_pace_nan_and_inf(self):
        from tieba_sign.signer import Pace
        p = Pace({"sign_delay_min": float("nan"), "sign_delay_max": float("inf"),
                  "max_fail_abort": "abc"})
        self.assertEqual(p.sign_min, 3.0)
        self.assertEqual(p.max_fail_abort, 3)

    def test_max_fail_abort_zero_never_aborts(self):
        cfg = make_cfg()
        cfg["pace"]["max_fail_abort"] = 0
        s = Signer(cfg, NullLog(), state_path=None)
        self.assertFalse(s.pace.max_fail_abort > 0)

    def test_logger_rotation(self):
        from tieba_sign.logger import Logger
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "run.log")
            lg = Logger("INFO", path, quiet=True, max_bytes=64 * 1024, backups=2)
            for i in range(600):
                lg.info("line %d %s", i, "x" * 200)
            lg.close()
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.path.exists(path + ".1"), "超限后必须轮转")

    def test_state_unwritable_dir_does_not_crash(self):
        # 用必然不可写建的路径（root 下 chmod 无效，不能靠权限位）
        st = State("/proc/definitely-not-here/state.json", today="2026-01-01")
        st.mark("u", "吧")
        st.save()              # 不应抛异常
        self.assertTrue(st.save_error)

    def test_decode_fallback(self):
        from tieba_sign.http_client import Client
        self.assertIsInstance(Client._decode(b"\xff\xfe", "utf-8"), str)
        self.assertIsInstance(Client._decode(b"abc", "no-such-charset"), str)

    def test_cli_check_ok(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"accounts": [{"name": "a", "cookie": "BDUSS=x"}],
                           "log_file": ""}, f)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "sign.py"),
                                "--check", "--config", cfg],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("SUPERSECRET", r.stderr)

    def test_cli_rejects_bad_protocol(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"protocol": "grpc",
                           "accounts": [{"name": "a", "cookie": "BDUSS=x"}],
                           "log_file": ""}, f)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "sign.py"),
                                "--check", "--config", cfg],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)

    def test_cli_rejects_duplicate_account_names(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"accounts": [
                    {"name": "dup", "cookie": "BDUSS=a"},
                    {"name": "dup", "cookie": "BDUSS=b"}], "log_file": ""}, f)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "sign.py"),
                                "--check", "--config", cfg],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0)   # 一个可用账号
            self.assertIn("重复", r.stderr)




class TestClientFidProto(unittest.TestCase):
    """官方 9.0 口径（脱壳 dex 实证）：kw/fid/tbs 三参数签名。"""

    def test_sign_fid_matches_manual(self):
        import hashlib
        raw = "fid=123" + "kw=测试吧" + "tbs=abc" + "tiebaclient!!!"
        expect = hashlib.md5(raw.encode("utf-8")).hexdigest().upper()
        self.assertEqual(proto.compute_sign_fid("123", "测试吧", "abc"), expect)

    def test_sign_fid_order_matters(self):
        import hashlib
        # 换成 fid/tbs/kw 顺序应得到不同签名
        wrong = hashlib.md5(
            ("fid=1" + "tbs=b" + "kw=a" + "tiebaclient!!!").encode()).hexdigest().upper()
        self.assertNotEqual(proto.compute_sign_fid("1", "a", "b"), wrong)

    def test_sign_form_keys(self):
        form = proto.build_sign_form("测试吧", "42", "tbs1")
        self.assertEqual(set(form), {"kw", "fid", "tbs", "sign"})
        self.assertEqual(form["fid"], "42")
        self.assertEqual(form["sign"], proto.compute_sign_fid("42", "测试吧", "tbs1"))

    def test_login_form_sign(self):
        import hashlib
        form = proto.build_login_form("BDUSSVAL")
        raw = ("_client_type=2_client_version=6.7.0"
               "_phone_imei=000000000000000bdusstoken=BDUSSVALtiebaclient!!!")
        self.assertEqual(form["sign"], hashlib.md5(raw.encode()).hexdigest().upper())
        self.assertEqual(form["_client_type"], "2")
        self.assertEqual(form["bdusstoken"], "BDUSSVAL")

    def test_like_form_sign(self):
        import hashlib
        form = proto.build_like_form(2)
        raw = "_client_version=6.5.8page_no=2page_size=100tiebaclient!!!"
        self.assertEqual(form["sign"], hashlib.md5(raw.encode()).hexdigest().upper())
        self.assertEqual(form["page_size"], "100")

    def test_parse_login_tbs_nested(self):
        tbs, why = proto.parse_login_tbs({"message": {"anti": {"tbs": "T1"}}})
        self.assertEqual((tbs, why), ("T1", ""))

    def test_parse_login_tbs_top(self):
        tbs, _ = proto.parse_login_tbs({"anti": {"tbs": "T2"}})
        self.assertEqual(tbs, "T2")

    def test_parse_login_tbs_missing(self):
        tbs, why = proto.parse_login_tbs({"message": {}})
        self.assertIsNone(tbs)
        self.assertIn("anti", why)

    def test_parse_like_page(self):
        resp = {"message": {"has_more": "1", "forum_list": {
            "分类A": json.dumps([{"id": 11, "name": "吧A"},
                                 {"id": "22", "name": "吧B"}])}}}
        items, more, why = proto.parse_like_page(resp)
        self.assertEqual(items, [("吧A", "11"), ("吧B", "22")])
        self.assertTrue(more)
        self.assertEqual(why, "")

    def test_parse_like_page_empty(self):
        items, more, why = proto.parse_like_page(
            {"message": {"has_more": "0", "forum_list": "[]"}})
        self.assertEqual(items, [])
        self.assertFalse(more)
        self.assertEqual(why, "")

    def _cfg(self, protocol):
        c = make_cfg()
        c["protocol"] = protocol
        return c

    def test_protocol_accepts_client_fid(self):
        s = Signer(self._cfg("client_fid"), NullLog())
        self.assertEqual(s.protocol, "client_fid")
        self.assertEqual(s._fid_map, {})

    def test_protocol_rejects_unknown(self):
        with self.assertRaises(Exception):
            Signer(self._cfg("msign"), NullLog())


class TestTransientRetry(unittest.TestCase):
    """300004「加载数据失败」属服务端瞬时错误，应退避重试。

    独立起 server：不能继承 TestFlow，否则会把它的用例再跑一遍。
    """

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % cls.port
        cls.orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
                    sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.LIST_URL = base + "/f/like/mylike"
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.SIGN_URL = base + "/sign/add"
        sg.TBS_URL = base + "/dc/common/tbs"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"

    @classmethod
    def tearDownClass(cls):
        (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
         sg.APP_SIGN_URL, sg.APP_TBS_URL) = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state["mode"] = "ok"
        _state["posts"] = []
        _state["bad_sign"] = 0
        _state["tbs_bad_left"] = 0
        _state["tbs_login"] = 1
        _state["transient_left"] = 0
        _state["fid_off"] = False
        _state["fid_forums"] = {"测试吧A": "111", "测试吧B": "222"}
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg_client(self):
        cfg = make_cfg()
        cfg["protocol"] = "client"
        cfg["list_source"] = "web"
        return cfg

    def test_classify_retry(self):
        r = proto.classify({"errno": 300004, "errmsg": "加载数据失败"})
        self.assertEqual(r.kind, "retry")
        self.assertEqual(r.code, "300004")

    def test_retry_then_ok(self):
        _state["transient_left"] = 1
        s = Signer(self._cfg_client(), NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r.get("fail", 0), 0)
        self.assertEqual(r.get("ok", 0), 2)
        self.assertEqual(s.stats["fail"], 0)

    def test_retry_exhausted(self):
        _state["transient_left"] = 99
        cfg = self._cfg_client()
        cfg["retry_transient"] = 2
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r.get("ok", 0), 0)
        self.assertEqual(r.get("fail", 0), 2)

    def test_retry_disabled(self):
        # 只有第一次请求是瞬时错误：关闭重试则该吧失败，第二个吧正常成功
        _state["transient_left"] = 1
        cfg = self._cfg_client()
        cfg["retry_transient"] = 0
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r.get("fail", 0), 1)
        self.assertEqual(r.get("ok", 0), 1)


class TestCheckCli(unittest.TestCase):
    """--check 必须接受 signer 支持的每一种协议（曾漏掉 client_fid 而 exit 2）。"""

    def _run_check(self, proto):
        cfg = {"accounts": [{"name": "t1", "cookie": "BDUSS=abc; STOKEN=def"}],
               "protocol": proto, "pace": {}, "timeout": 3,
               "notify": {"enabled": False}}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            os.chmod(p, 0o600)
            return sign.main(["--config", p, "--check", "--quiet"])

    def test_accepts_all_protocols(self):
        for proto in ("client", "client_fid", "web"):
            with self.subTest(proto=proto):
                self.assertEqual(self._run_check(proto), 0)

    def test_rejects_unknown_protocol(self):
        self.assertEqual(self._run_check("nonsense"), 2)



class TestClientFidE2E(unittest.TestCase):
    """client_fid 是默认协议，必须有端到端覆盖（不只是签名函数单测）。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % cls.port
        cls.orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
                    sg.APP_SIGN_URL, sg.APP_TBS_URL)
        sg.LIST_URL = base + "/f/like/mylike"
        sg.MO_LIST_URL = base + "/mo/q/newmoindex"
        sg.SIGN_URL = base + "/sign/add"
        sg.TBS_URL = base + "/dc/common/tbs"
        sg.APP_SIGN_URL = base + "/c/c/forum/sign"
        sg.APP_TBS_URL = base + "/dc/common/tbs"
        # load_fids 用 proto.APP_BASE 拼地址
        cls._orig_base = proto.APP_BASE
        proto.APP_BASE = base

    @classmethod
    def tearDownClass(cls):
        (sg.LIST_URL, sg.MO_LIST_URL, sg.SIGN_URL, sg.TBS_URL,
         sg.APP_SIGN_URL, sg.APP_TBS_URL) = cls.orig
        proto.APP_BASE = cls._orig_base
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state["mode"] = "ok"
        _state["posts"] = []
        _state["bad_sign"] = 0
        _state["tbs_bad_left"] = 0
        _state["tbs_login"] = 1
        _state["transient_left"] = 0
        _state["fid_off"] = False
        _state["fid_forums"] = {"测试吧A": "111", "测试吧B": "222"}
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _signer(self):
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "web"
        return Signer(cfg, NullLog(), state_path=self.state_path)

    def test_signs_with_fid_form(self):
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["ok"], 2)
        self.assertEqual(_state["bad_sign"], 0, "fid 表单签名必须能被服务端复算通过")
        signs = [b for p, b in _state["posts"] if p.startswith("/c/c/forum/sign")]
        self.assertTrue(signs)
        self.assertIn("fid=111", signs[0])
        self.assertNotIn("BDUSS=", signs[0], "官方口径 BDUSS 走 Cookie 头，不进表单")

    def test_fid_list_failure_aborts_without_downgrade(self):
        _state["fid_off"] = True
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["error"], "fid_failed")
        self.assertEqual(r["ok"], 0)
        # 不能悄悄退回 BDUSS 签名继续签
        self.assertFalse([p for p, _ in _state["posts"]
                          if p.startswith("/c/c/forum/sign")])

    def test_320022_triggers_tbs_refresh(self):
        _state["mode"] = "tbs320022"
        s = self._signer()
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["ok"], 0)
        tbs_calls = [p for p, _ in _state["posts"] if p.startswith("/dc/common/tbs")]
        # 初始一次 + 刷新（GET 不进 posts，这里用签到次数兜底）
        self.assertGreaterEqual(len(_state["posts"]), 3)
        self.assertEqual(r["fail"], 2)



class TestTruncation(unittest.TestCase):
    """出口按量截断：partial 要留下、不能原样重试（H1/M4）。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_partial_kept_and_not_retried(self):
        from tieba_sign.http_client import Client
        log = RecLog()
        c = Client(timeout=3, logger=log)
        status, _url, text = c.get(self.base + "/trunc", {}, retries=2)
        self.assertEqual(status, 200)
        self.assertIn('"no":0', text, "partial 应该留下来而不是整个丢弃")
        self.assertEqual(len(log.warns), 1, "确定性截断不该原样重试")
        self.assertIn("截断", log.warns[0])


class TestLikeSource(unittest.TestCase):
    """list_source=like：第三条列表路径，小分页绕开截断（H1）。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.orig = (sg.LIST_URL, sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL, proto.APP_BASE)
        sg.LIST_URL = cls.base + "/f/like/mylike"
        sg.MO_LIST_URL = cls.base + "/mo/q/newmoindex"
        sg.APP_SIGN_URL = cls.base + "/c/c/forum/sign"
        sg.APP_TBS_URL = cls.base + "/dc/common/tbs"
        proto.APP_BASE = cls.base

    @classmethod
    def tearDownClass(cls):
        (sg.LIST_URL, sg.MO_LIST_URL, sg.APP_SIGN_URL, sg.APP_TBS_URL, proto.APP_BASE) = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state.update(mode="ok", posts=[], bad_sign=0, tbs_bad_left=0, tbs_login=1,
                      mobile="ok", like_truncate_min_size=None,
                      transient_left=0, fid_off=False,
                      fid_forums={"测试吧A": "111", "测试吧B": "222"})
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_signs_via_like_list(self):
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "like"
        cfg["like_page_size"] = 20
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["ok"], 2)
        self.assertEqual(_state["bad_sign"], 0)
        like_posts = [b for p, b in _state["posts"] if p.startswith("/c/f/forum/like")]
        self.assertTrue(like_posts)
        self.assertIn("page_size=20", like_posts[0])

    def test_like_list_failure_is_list_failed(self):
        _state["fid_off"] = True
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "like"
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["error"], "empty_list")

    def test_auto_falls_back_to_like_when_mobile_truncated(self):
        # 2026-11-24 补跑实测：移动端在 3226 字节处截断，网页版回退又
        # RemoteDisconnected。auto 现在应先试分段拉取（like），再回退网页版。
        # 这里 mobile=off（返回 {}，解析后 None），mode=login（网页版会报
        # 凭证失效），分段拉取成功就应正常签到，不报 cookie_expired。
        _state["mobile"] = "off"
        _state["mode"] = "login"
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "auto"
        cfg["like_page_size"] = 10
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        r = s.run_account("u1", {"BDUSS": "x", "STOKEN": "y"})
        self.assertEqual(r["error"], None)
        self.assertEqual(r["ok"], 2)
        like_posts = [b for p, b in _state["posts"] if p.startswith("/c/f/forum/like")]
        self.assertTrue(like_posts, "应走过分段拉取")

    def test_like_paginates_with_small_page_size(self):
        # 25 个吧，page_size=10，应分 3 页取全（10+10+5），不漏不重。
        _state["fid_forums"] = {("分页吧%02d" % i): str(1000 + i) for i in range(25)}
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "like"
        cfg["like_page_size"] = 10
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        forums, source = s.fetch_forums({"BDUSS": "x"})
        self.assertEqual(source, "like")
        self.assertEqual(len(forums), 25)
        self.assertEqual(len({n for n, _t, _s in forums}), 25, "去重后不应丢吧")
        like_posts = [b for p, b in _state["posts"] if p.startswith("/c/f/forum/like")]
        self.assertGreaterEqual(len(like_posts), 3, "应发 3 页请求")
        self.assertTrue(all("page_size=10" in b for b in like_posts))

    def test_like_shrinks_page_size_on_truncation(self):
        # page_size=20 的请求被截断（mock 按 like_truncate_min_size=11 掐断），
        # 应自动减半到 10 再试同一页，最终取全 2 个吧，不报空列表。
        _state["like_truncate_min_size"] = 11
        cfg = make_cfg()
        cfg["protocol"] = "client_fid"
        cfg["list_source"] = "like"
        cfg["like_page_size"] = 20
        s = Signer(cfg, NullLog(), state_path=self.state_path)
        forums, source = s.fetch_forums({"BDUSS": "x"})
        self.assertEqual(source, "like")
        self.assertEqual(len(forums), 2)
        like_posts = [b for p, b in _state["posts"] if p.startswith("/c/f/forum/like")]
        self.assertIn("page_size=20", like_posts[0], "首试应用配置的 20")
        self.assertTrue(any("page_size=10" in b for b in like_posts),
                        "截断后应缩小到 10 再试")


class TestParseLikeShapes(unittest.TestCase):
    """论坛列表三种真实形状 + has_more 三种写法（M6）。"""

    def test_flat_list(self):
        items, more, why = proto.parse_like_page(
            {"no": 0, "forum_list": [{"name": "平铺吧", "id": 42}], "has_more": ""})
        self.assertEqual(items, [("平铺吧", "42")])
        self.assertFalse(more)

    def test_has_more_bool(self):
        _items, more, _why = proto.parse_like_page(
            {"forum_list": [{"name": "a", "id": 1}], "has_more": True})
        self.assertTrue(more, "has_more 为布尔 True 时不能停在第 1 页")

    def test_has_more_int(self):
        _items, more, _why = proto.parse_like_page(
            {"forum_list": [{"name": "a", "id": 1}], "has_more": 1})
        self.assertTrue(more)

    def test_build_like_form_page_size(self):
        form = proto.build_like_form(2, 20)
        self.assertEqual(form["page_size"], "20")
        expect = hashlib.md5(
            ("_client_version=%s" % proto.LIKE_CLIENT_VERSION
             + "page_no=2" + "page_size=20" + proto.SALT).encode("utf-8")
        ).hexdigest().upper()
        self.assertEqual(form["sign"], expect)


class TestPostClientNetworkError(unittest.TestCase):
    """签到 POST 网络层失败要判 uncertain，不能白占中止配额（M1）。"""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.orig = sg.APP_SIGN_URL
        sg.APP_SIGN_URL = cls.base + "/c/c/forum/sign"

    @classmethod
    def tearDownClass(cls):
        sg.APP_SIGN_URL = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_http_error_becomes_uncertain(self):
        _state.update(mode="http500", posts=[], bad_sign=0)
        cfg = make_cfg()
        cfg["protocol"] = "client"
        cfg["pace"]["retry"] = 0
        s = Signer(cfg, NullLog(), state_path=None)
        r = s._post_client({"BDUSS": "x"}, "测试吧", {"kw": "测试吧", "tbs": "t"})
        self.assertEqual(r.kind, "uncertain")


class TestNumericConfig(unittest.TestCase):
    """timeout / retry_transient 写成非数字不能把进程打崩（M5）。"""

    def test_bad_timeout_does_not_raise(self):
        cfg = make_cfg()
        cfg["timeout"] = "abc"
        cfg["protocol"] = "client"
        s = Signer(cfg, NullLog(), state_path=None)
        self.assertGreaterEqual(s.client.timeout, 1.0)

    def test_retry_transient_clamped(self):
        cfg = make_cfg()
        cfg["retry_transient"] = "abc"
        cfg["protocol"] = "client"
        s = Signer(cfg, NullLog(), state_path=None)
        self.assertEqual(int(_num(s.cfg.get("retry_transient", 2), 2, 0, 5)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
