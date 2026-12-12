#!/usr/bin/env python3
"""H5 每日任务回归测试：内网 mock server，不联网、不用真实 Cookie。

覆盖：CUID 缺失、show 解析、已签跳过、提交后复核 +5、提交失败、
dry-run 不 POST、每日幂等 state。
运行：python3 -m unittest discover -s tests -v
"""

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

from tieba_sign.h5 import (H5Daily, H5State, cuid_of, parse_show,  # noqa: E402
                           parse_show_partial)
import tieba_sign.h5 as h5mod  # noqa: E402
from tieba_sign.http_client import Client  # noqa: E402
from tieba_sign.signer import today_str  # noqa: E402


def show_json(status, growth, uname="测试用户"):
    return json.dumps({"no": 0, "error": "success", "data": {
        "user": {"uname": uname},
        "growth_info": {"value": growth},
        "tab_list": [{"task_type_list": [{"task_list": [
            {"act_type": "page_sign", "status": status,
             "current": 1 if status == 2 else 0, "complete_time": 1700000000}
        ]}]}]},
    }, ensure_ascii=False)


_state = {"show_status": 1, "growth": 100, "posts": [], "commit_no": 0}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ct="application/json", code=200):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/dc/common/tbs"):
            self._send('{"tbs":"H5_TBS","is_login":1}')
        elif self.path.startswith("/mo/q/usergrowth/showUserGrowth"):
            # 提交后复核：growth 涨 5，status 变 2
            if _state["posts"]:
                self._send(show_json(2, _state["growth"] + 5))
            else:
                self._send(show_json(_state["show_status"], _state["growth"]))
        else:
            self._send("not found", code=404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8")
        _state["posts"].append((self.path, body))
        if self.path.startswith("/mo/q/usergrowth/commitUGTaskInfo"):
            self._send(json.dumps({"no": _state["commit_no"],
                                   "error": "success" if _state["commit_no"] == 0 else "fail"}))
        else:
            self._send("not found", code=404)


class NullLog:
    def debug(self, *a): pass
    def info(self, *a): pass
    def warn(self, *a): pass
    def error(self, *a): pass


class TestH5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % cls.port
        cls.orig = (h5mod.TBS_URL, h5mod.SHOW_URL, h5mod.COMMIT_URL)
        h5mod.TBS_URL = base + "/dc/common/tbs"
        h5mod.SHOW_URL = base + "/mo/q/usergrowth/showUserGrowth?client_type=2"
        h5mod.COMMIT_URL = base + "/mo/q/usergrowth/commitUGTaskInfo"

    @classmethod
    def tearDownClass(cls):
        h5mod.TBS_URL, h5mod.SHOW_URL, h5mod.COMMIT_URL = cls.orig
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        _state.update(show_status=1, growth=100, posts=[], commit_no=0)
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "h5_state.json")
        self.client = Client(timeout=3, logger=NullLog())
        self.cookie = {"BDUSS": "x", "STOKEN": "y", "CUID": "ABC123|0"}

    def tearDown(self):
        self.tmp.cleanup()

    def _h5(self, dry_run=False):
        return H5Daily(self.client, NullLog(), dry_run=dry_run,
                       state_path=self.state_path, today="2026-12-07")

    def test_cuid_missing(self):
        with self.assertRaises(Exception):
            cuid_of({"BDUSS": "x"})
        self.assertEqual(cuid_of({"CUID": "ABC|0"}), "ABC|0")

    def test_parse_show(self):
        status, cur, ct, growth, uname = parse_show(
            json.loads(show_json(1, 100, "张三")))
        self.assertEqual((status, growth, uname), (1, 100, "张三"))

    def test_signed_flow_plus5(self):
        h = self._h5()
        r = h.run("u1", self.cookie)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"], "signed")
        self.assertEqual(r["delta"], 5)
        self.assertEqual(r["growth_after"], 105)
        self.assertEqual(len(_state["posts"]), 1, "只提交一次")
        self.assertIn("act_type=page_sign", _state["posts"][0][1])
        self.assertIn("cuid=ABC123%7C0", _state["posts"][0][1])

    def test_already_signed_no_post(self):
        _state["show_status"] = 2
        h = self._h5()
        r = h.run("u1", self.cookie)
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"], "already_signed")
        self.assertEqual(len(_state["posts"]), 0)

    def test_commit_failure(self):
        _state["commit_no"] = 1
        h = self._h5()
        r = h.run("u1", self.cookie)
        self.assertFalse(r["ok"])
        self.assertEqual(r["result"], "error")

    def test_dry_run_no_post_no_state(self):
        h = self._h5(dry_run=True)
        r = h.run("u1", self.cookie)
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"], "dry_run_would_sign")
        self.assertEqual(len(_state["posts"]), 0)
        self.assertFalse(os.path.exists(self.state_path))

    def test_state_idempotent(self):
        h = self._h5()
        r1 = h.run("u1", self.cookie)
        self.assertTrue(r1["ok"])
        _state["posts"] = []
        h2 = self._h5()
        r2 = h2.run("u1", self.cookie)
        self.assertEqual(r2["result"], "skipped_state")
        self.assertEqual(len(_state["posts"]), 0, "第二天同一天不再提交")
        self.assertEqual(oct(os.stat(self.state_path).st_mode & 0o777), "0o600")

    def test_state_resets_next_day(self):
        h = self._h5()
        h.run("u1", self.cookie)
        st = H5State(self.state_path, today="2026-12-08")
        self.assertFalse(st.done("u1"))


class TestPartialParse(unittest.TestCase):
    def test_truncated_json(self):
        full = show_json(2, 9739, uname="测试用户")
        # 模拟出口截断：只剩前 80%，JSON 不完整
        partial = full[:int(len(full) * 0.8)]
        with self.assertRaises(ValueError):
            json.loads(partial)
        status, current, ct, growth, uname = parse_show_partial(partial)
        self.assertEqual(status, 2)
        self.assertEqual(growth, 9739)
        self.assertEqual(uname, "测试用户")

    def test_partial_missing_task_raises(self):
        with self.assertRaises(Exception):
            parse_show_partial('{"no":0,"data":{"growth_info":{"value":1}')

    def test_truncated_gzip_salvage(self):
        import gzip as gz
        raw = show_json(1, 125).encode("utf-8") * 50
        comp = gz.compress(raw)
        truncated = comp[:int(len(comp) * 0.7)]
        out = Client._decompress(truncated, "gzip")
        self.assertTrue(out.startswith(b'{"no": 0'))
        status, _c, _ct, growth, _u = parse_show_partial(
            out.decode("utf-8", "replace"))
        self.assertEqual(status, 1)
        self.assertEqual(growth, 125)


if __name__ == "__main__":
    unittest.main()
