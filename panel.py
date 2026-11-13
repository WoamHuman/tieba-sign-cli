#!/usr/bin/env python3
"""贴吧签到 · 可选 Web 面板

零依赖，只用标准库。默认只监听 127.0.0.1——这是给挂在服务器上的签到器看的
一个小窗口，不是多用户平台。

用法：
    python3 panel.py --config config.json
    python3 panel.py --config config.json --host 0.0.0.0 --port 8848

密码优先取 config 的 panel.password；没有则读环境变量 TIEBA_PANEL_PASSWORD；
都没有就生成一个随机密码写回 config（文件 600）并打印一次。
"""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(ROOT, "panel")
COOKIE_NAME = "tb_panel"
SESSION_TTL = 12 * 3600
MAX_LOGIN_FAIL = 5
LOGIN_LOCK_SEC = 120


# ---------- 配置读写 ----------

def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(path, cfg):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ensure_password(cfg, path):
    """返回面板密码；没有就生成并写回配置。"""
    panel = cfg.setdefault("panel", {})
    pwd = panel.get("password") or os.environ.get("TIEBA_PANEL_PASSWORD")
    if not pwd:
        pwd = secrets.token_urlsafe(9)
        panel["password"] = pwd
        panel.setdefault("enabled", True)
        save_config(path, cfg)
        print("[panel] 已生成随机密码并写入 %s 的 panel.password：%s"
              % (path, pwd), file=sys.stderr)
        print("[panel] 想自己设密码就改这个字段，或设环境变量 "
              "TIEBA_PANEL_PASSWORD", file=sys.stderr)
    return str(pwd)


# ---------- 运行状态 ----------

def state_path_of(cfg, config_path):
    p = cfg.get("state_file", "state.json")
    if not os.path.isabs(p):
        p = os.path.join(os.path.dirname(os.path.abspath(config_path)), p)
    return p


def is_running(cfg, config_path):
    """签到进程是否在跑：futile 地试一下 flock，拿不到说明被占。"""
    lock = state_path_of(cfg, config_path) + ".lock"
    if not os.path.exists(lock):
        return False
    try:
        fh = open(lock, "a+")
    except OSError:
        return False
    try:
        import fcntl
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except ImportError:
        return False
    finally:
        fh.close()


def tail(path, n=200):
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return []
    return [ln.rstrip("\n") for ln in lines[-n:]]


# ---------- 面板主体 ----------

class Panel:
    def __init__(self, config_path, password):
        self.config_path = config_path
        self.password = password
        self.sessions = {}
        self.lock = threading.Lock()
        self.proc = None
        self.fail_count = 0
        self.fail_until = 0

    # -- 会话 --
    def login(self, pwd):
        now = time.time()
        if now < self.fail_until:
            return None, "尝试过于频繁，请 %d 秒后再试" % int(self.fail_until - now)
        if not hmac.compare_digest(pwd, self.password):
            with self.lock:
                self.fail_count += 1
                if self.fail_count >= MAX_LOGIN_FAIL:
                    self.fail_until = now + LOGIN_LOCK_SEC
                    self.fail_count = 0
            return None, "密码错误"
        with self.lock:
            self.fail_count = 0
            token = secrets.token_hex(24)
            self.sessions[token] = now + SESSION_TTL
            # 顺手清过期会话
            for t, exp in list(self.sessions.items()):
                if exp < now:
                    self.sessions.pop(t, None)
        return token, None

    def check(self, token):
        if not token:
            return False
        exp = self.sessions.get(token)
        if not exp or exp < time.time():
            self.sessions.pop(token, None)
            return False
        return True

    def logout(self, token):
        self.sessions.pop(token, None)

    # -- 数据 --
    def overview(self):
        try:
            cfg = load_config(self.config_path)
        except Exception as e:
            return {"error": "读取配置失败: %s" % str(e)[:120]}
        sp = state_path_of(cfg, self.config_path)
        state, state_date = {}, None
        if os.path.exists(sp):
            try:
                with open(sp, "r", encoding="utf-8") as f:
                    st = json.load(f)
                state_date = st.get("date")
                state = st.get("accounts") or {}
            except Exception:
                pass
        run = {}
        run_path = os.path.join(os.path.dirname(os.path.abspath(self.config_path)),
                                "last_run.json")
        if os.path.exists(run_path):
            try:
                with open(run_path, "r", encoding="utf-8") as f:
                    run = json.load(f)
            except Exception:
                run = {}

        run_by_acc = {r.get("account"): r for r in (run.get("accounts") or [])}
        accounts = []
        for acc in cfg.get("accounts") or []:
            name = str(acc.get("name") or "").strip()
            if not name:
                continue
            cookie = acc.get("cookie") or ""
            has_bduss = "BDUSS=" in cookie
            done = state.get(name) or []
            r = run_by_acc.get(name) or {}
            accounts.append({
                "name": name,
                "enabled": acc.get("enabled", True) is not False,
                "cookie_ok": has_bduss,
                "signed": len(done),
                "ok": r.get("ok", 0),
                "fail": r.get("fail", 0),
                "exp": r.get("exp", 0),
                "error": r.get("error"),
                "run_at": run.get("finished") if run else None,
            })
        return {
            "date": time.strftime("%Y-%m-%d"),
            "state_date": state_date,
            "running": is_running(cfg, self.config_path),
            "protocol": cfg.get("protocol", "client"),
            "accounts": accounts,
            "last_run": {
                "date": run.get("date"),
                "started": run.get("started"),
                "finished": run.get("finished"),
                "duration_sec": run.get("duration_sec"),
                "stats": run.get("stats") or {},
                "failures": run.get("failures") or [],
                "summary": run.get("summary") or [],
                "dry_run": run.get("dry_run", False),
            } if run else None,
        }

    def upsert_account(self, name, cookie, enabled=True):
        cfg = load_config(self.config_path)
        accs = cfg.setdefault("accounts", [])
        for acc in accs:
            if str(acc.get("name") or "").strip() == name:
                if cookie is not None:
                    acc["cookie"] = cookie
                acc["enabled"] = bool(enabled)
                save_config(self.config_path, cfg)
                return True, "已更新"
        if not cookie:
            return False, "新账号必须提供 cookie"
        accs.append({"name": name, "enabled": bool(enabled), "cookie": cookie})
        save_config(self.config_path, cfg)
        return True, "已添加"

    def delete_account(self, name):
        cfg = load_config(self.config_path)
        accs = cfg.get("accounts") or []
        keep = [a for a in accs if str(a.get("name") or "").strip() != name]
        if len(keep) == len(accs):
            return False, "没有这个账号"
        cfg["accounts"] = keep
        save_config(self.config_path, cfg)
        return True, "已删除"

    def start_run(self, dry_run=False):
        if is_running(load_config(self.config_path), self.config_path):
            return False, "已有签到进程在运行"
        cmd = [sys.executable, os.path.join(ROOT, "sign.py"),
               "--config", self.config_path]
        if dry_run:
            cmd.append("--dry-run")
        logf = open(os.path.join(os.path.dirname(os.path.abspath(self.config_path)),
                                 "panel_run.log"), "ab")
        try:
            self.proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                         cwd=ROOT)
        except OSError as e:
            logf.close()
            return False, "启动失败: %s" % str(e)[:100]
        logf.close()
        return True, "已启动"

    def recent_log(self, n=200):
        cfg = load_config(self.config_path)
        lf = cfg.get("log_file")
        if lf and not os.path.isabs(lf):
            lf = os.path.join(os.path.dirname(os.path.abspath(self.config_path)), lf)
        return tail(lf, n)


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    panel = None
    server_version = "tieba-sign-panel"

    def log_message(self, fmt, *args):
        pass

    # -- 基础 --
    def _send(self, code, body, ctype="application/json; charset=utf-8",
              extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200, extra=None):
        self._send(code, json.dumps(obj, ensure_ascii=False), extra=extra)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > 1 << 20:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE_NAME:
                return v
        return None

    def _authed(self):
        return self.panel.check(self._token())

    def _origin_ok(self):
        """写操作要求 Origin 与 Host 一致，挡住跨站表单提交。"""
        origin = self.headers.get("Origin")
        if not origin:
            return True  # 非浏览器/同源无 Origin 的情况（curl 调试）放行
        host = self.headers.get("Host") or ""
        return urlparse(origin).netloc == host

    def _guard(self):
        if not self._authed():
            self._json({"error": "未登录"}, 401)
            return False
        if self.command != "GET" and not self._origin_ok():
            self._json({"error": "Origin 不匹配"}, 403)
            return False
        return True

    # -- 路由 --
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            fp = os.path.join(STATIC_DIR, "index.html")
            if not os.path.exists(fp):
                return self._send(500, "panel/index.html 缺失", "text/plain; charset=utf-8")
            with open(fp, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/overview":
            if not self._guard():
                return
            return self._json(self.panel.overview())
        if path == "/api/log":
            if not self._guard():
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                n = min(2000, max(1, int(qs.get("n", ["300"])[0])))
            except ValueError:
                n = 300
            return self._json({"lines": self.panel.recent_log(n)})
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login":
            data = self._body()
            token, err = self.panel.login(str(data.get("password") or ""))
            if err:
                return self._json({"error": err}, 401)
            return self._json({"ok": True}, extra={
                "Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
                              % (COOKIE_NAME, token, SESSION_TTL)})
        if path == "/api/logout":
            self.panel.logout(self._token())
            return self._json({"ok": True}, extra={
                "Set-Cookie": "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
                              % COOKIE_NAME})
        if not self._guard():
            return
        if path == "/api/account":
            data = self._body()
            name = str(data.get("name") or "").strip()
            if not name:
                return self._json({"error": "账号名不能为空"}, 400)
            cookie = data.get("cookie")
            ok, msg = self.panel.upsert_account(
                name, (str(cookie).strip() if cookie is not None else None),
                bool(data.get("enabled", True)))
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        if path == "/api/account/delete":
            data = self._body()
            ok, msg = self.panel.delete_account(str(data.get("name") or "").strip())
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        if path == "/api/run":
            data = self._body()
            ok, msg = self.panel.start_run(bool(data.get("dry_run", False)))
            return self._json({"ok": ok, "message": msg}, 200 if ok else 409)
        return self._json({"error": "not found"}, 404)


def main(argv=None):
    ap = argparse.ArgumentParser(description="贴吧签到 Web 面板（可选）")
    ap.add_argument("--config", default=os.environ.get("TIEBA_CONFIG", "config.json"))
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)

    cfg_path = os.path.abspath(args.config)
    if not os.path.exists(cfg_path):
        print("找不到配置文件：%s" % cfg_path, file=sys.stderr)
        return 2
    cfg = load_config(cfg_path)
    panel_cfg = cfg.get("panel") or {}
    pwd = ensure_password(cfg, cfg_path)
    host = args.host or panel_cfg.get("host") or "127.0.0.1"
    port = args.port or panel_cfg.get("port") or 8848

    Handler.panel = Panel(cfg_path, pwd)
    httpd = ThreadingHTTPServer((host, port), Handler)
    shown = host if host != "0.0.0.0" else "0.0.0.0"
    print("[panel] http://%s:%d  （Ctrl-C 退出）" % (shown, port), file=sys.stderr)
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("[panel] 警告：监听非本机地址，请确保在防火墙/VPN 后面",
              file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
