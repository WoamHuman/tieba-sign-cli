#!/usr/bin/env python3
"""贴吧签到 · 服务器版（零第三方依赖，单线程低速抖动）

用法：
    python3 sign.py --check           # 只校验配置与凭证格式，不发请求
    python3 sign.py --dry-run         # 拉取列表但不提交签到，预演节奏
    python3 sign.py                  # 正式运行（逐吧签到 + H5 每日任务 +5 成长值）
    python3 sign.py --h5-only        # 只做 H5 每日任务，不逐吧签到
    python3 sign.py --no-h5          # 只逐吧签到，跳过 H5 每日任务
    python3 sign.py --once            # 强制忽略当日 state（默认跳过已签的吧）

凭证放在 config.json（权限 600），或用环境变量 TIEBA_CONFIG 指向别的配置文件。
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tieba_sign.cookies import CookieError, validate_account  # noqa: E402
from tieba_sign.h5 import H5Daily  # noqa: E402
from tieba_sign.logger import Logger  # noqa: E402
from tieba_sign.signer import Signer, SignError, today_str  # noqa: E402

DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("config.json 顶层必须是对象")
    accounts = cfg.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("config.json 缺少 accounts 数组")
    return cfg


def check_config_perm(path, log):
    """config.json 内含 BDUSS，权限过宽就直接告警。"""
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        return
    if mode & 0o077:
        log.warn("%s 权限 %o 过宽（同组/其他人可读），建议 chmod 600", path, mode)


def check_accounts(cfg, log):
    """校验账号条目，返回可用账号数。重复账号名会共享 state，必须拦住。"""
    ok = 0
    seen = {}
    for i, acc in enumerate(cfg["accounts"]):
        try:
            name, cookie = validate_account(acc)
        except CookieError as e:
            log.error("accounts[%d] 配置错误: %s", i, e)
            continue
        if name in seen:
            log.error("accounts[%d] 账号名 %r 与 accounts[%d] 重复：state 会互相覆盖，已跳过",
                      i, name, seen[name])
            continue
        seen[name] = i
        if cookie is None:
            log.info("accounts[%d] %s 已禁用", i, name)
            continue
        log.info("accounts[%d] %s 凭证格式 OK（字段: %s）",
                 i, name, ",".join(sorted(cookie.keys())))
        if "CUID" not in cookie:
            log.warn("accounts[%d] %s 缺少 CUID：H5 每日任务跑不了（需 WebView 完整 Cookie）",
                     i, name)
        ok += 1
    return ok


class RunLock:
    """同一 state 文件只允许一个进程操作。

    cron 与手动补跑撞车时，两个进程会各自签到同一批吧（state 互相覆盖），
    白白多打一遍接口。用 flock 非阻塞独占，拿不到锁就退出。
    """

    def __init__(self, state_path):
        self.path = (state_path or "state.json") + ".lock"
        self.fh = None

    def acquire(self):
        try:
            self.fh = open(self.path, "a+")
        except OSError:
            return True  # 没有锁文件目录权限时放行，别因锁把主流程挡住
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (ImportError, OSError):
            self.fh.close()
            self.fh = None
            return False

    def release(self):
        if not self.fh:
            return
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        self.fh.close()
        self.fh = None


def main(argv=None):
    ap = argparse.ArgumentParser(description="贴吧签到服务器版（单线程低速抖动）")
    ap.add_argument("--config", default=os.environ.get("TIEBA_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--check", action="store_true", help="只校验配置，不联网")
    ap.add_argument("--dry-run", action="store_true", help="拉列表但不提交签到")
    ap.add_argument("--once", action="store_true", help="忽略当日 state，重复签到（不建议）")
    ap.add_argument("--h5-only", action="store_true", help="只做 H5 每日任务（+5 成长值），不逐吧签到")
    ap.add_argument("--no-h5", action="store_true", help="跳过 H5 每日任务，只逐吧签到")
    ap.add_argument("--log-level", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as e:
        print("配置加载失败: %s" % e, file=sys.stderr)
        return 2

    level = args.log_level or cfg.get("log_level", "INFO")
    log_file = cfg.get("log_file")
    if log_file and not os.path.isabs(log_file):
        log_file = os.path.join(os.path.dirname(os.path.abspath(args.config)), log_file)
    log = Logger(level, log_file, args.quiet)

    if args.check:
        proto_name = str(cfg.get("protocol", "client")).strip().lower()
        proto_desc = {
            "client": "客户端 /c/c/forum/sign（BDUSS 表单签名）",
            "client_fid": "客户端 /c/c/forum/sign（fid 签名，官方 9.0 口径）",
            "web": "网页 /sign/add（无签名）",
        }
        if proto_name not in proto_desc:
            log.error("protocol 只能是 client / client_fid / web（当前 %r）",
                      proto_name)
            log.close()
            return 2
        log.info("签到协议: %s", proto_desc[proto_name])
        check_config_perm(args.config, log)
        n = check_accounts(cfg, log)
        log.info("校验完成：%d 个可用账号", n)
        log.close()
        return 0 if n else 1

    state_path = cfg.get("state_file", "state.json")
    if not os.path.isabs(state_path):
        state_path = os.path.join(os.path.dirname(os.path.abspath(args.config)), state_path)
    if args.once:
        state_path = state_path + ".oneshot"
        if os.path.exists(state_path):
            os.remove(state_path)

    lock = RunLock(state_path)
    if not lock.acquire():
        log.error("已有实例在运行（锁 %s），本次退出", lock.path)
        log.close()
        return 3

    h5_results = []
    s = {"ok": 0, "exp": 0, "skip": 0, "already": 0, "fail": 0,
         "uncertain": 0, "abort": 0, "excluded": 0}
    try:
        try:
            signer = Signer(cfg, log, dry_run=args.dry_run, state_path=state_path)
        except SignError as e:
            log.error("配置错误: %s", e)
            return 2
        check_config_perm(args.config, log)

        started = time.time()
        results = []
        active = []
        for i, acc in enumerate(cfg["accounts"]):
            try:
                name, cookie = validate_account(acc)
            except CookieError as e:
                log.error("accounts[%d] 跳过: %s", i, e)
                continue
            if cookie is None:
                continue
            if any(name == n for n, _ in active):
                log.error("accounts[%d] 账号名 %r 重复，跳过", i, name)
                continue
            active.append((name, cookie))

        log.info("待签账号 %d 个 | 协议 %s | 模式 %s%s",
                 len(active), signer.protocol, "DRY-RUN" if args.dry_run else "正式",
                 " | 仅 H5" if args.h5_only else (" | 跳过 H5" if args.no_h5 else " | 含 H5 每日任务"))
        # H5 每日任务：与逐吧签到独立，+5 成长值/天。--no-h5 跳过。
        h5 = None
        h5_results = []
        if not args.no_h5:
            h5_state_file = cfg.get("h5_state_file", "h5_state.json")
            if not os.path.isabs(h5_state_file):
                h5_state_file = os.path.join(
                    os.path.dirname(os.path.abspath(args.config)), h5_state_file)
            h5 = H5Daily(signer.client, log, dry_run=args.dry_run,
                         state_path=h5_state_file,
                         today=today_str(cfg.get("utc_offset_hours", 8)))
            if h5.state and h5.state.load_error:
                log.warn("%s", h5.state.load_error)
        for i, (name, cookie) in enumerate(active):
            if i:
                signer.pace.between_accounts(log)
            if not args.h5_only:
                try:
                    results.append(signer.run_account(name, cookie))
                except Exception as e:
                    # 单个账号的意外异常不能带走其余账号
                    log.error("账号 %s 运行异常，继续下一个: %s", name, str(e)[:160])
                    results.append({"account": name, "ok": 0, "fail": 0, "exp": 0,
                                    "error": "exception"})
            else:
                results.append({"account": name, "ok": 0, "fail": 0, "exp": 0,
                                "error": None, "forum_skipped": True})
            if h5 is not None:
                # 逐吧签到凭证失效时 H5 大概率也失效，仍跑一次拿明确报错，
                # 但不让它拖垮整轮：run() 内部已捕获全部异常。
                h5_results.append(h5.run(name, cookie))
        if signer.state.save_error:
            log.error("%s（下次运行可能重复签到）", signer.state.save_error)

        duration = time.time() - started
        s = signer.stats
        lines = [
            "贴吧签到报告%s" % (" [DRY-RUN]" if args.dry_run else ""),
            "协议 %s | 耗时 %.1f 分钟" % (signer.protocol, duration / 60),
            "成功 %d（+%d 经验） / 已签跳过 %d / 今日已签 %d / 失败 %d / 未判定 %d / 中止 %d / 排除 %d" %
            (s["ok"], s["exp"], s["skip"], s["already"], s["fail"],
             s["uncertain"], s["abort"], s.get("excluded", 0)),
        ]
        for r in results:
            err = r.get("error")
            tail = (" 错误=%s" % err) if err else ""
            exp = (" +%d经验" % r["exp"]) if r.get("exp") else ""
            lines.append("- %s: 成功 %d, 失败 %d%s%s" %
                         (r["account"], r["ok"], r["fail"], exp, tail))
        if h5_results:
            h5_ok = sum(1 for h in h5_results if h.get("ok"))
            h5_delta = sum(h.get("delta") or 0 for h in h5_results if h.get("ok"))
            lines.append("H5 每日任务: %d/%d 成功（+%d 成长值）" %
                         (h5_ok, len(h5_results), h5_delta))
            for h in h5_results:
                if h.get("ok"):
                    lines.append("- H5 %s（%s）: %s +%d" %
                                 (h["account"], h.get("uname", "?"),
                                  h.get("result"), h.get("delta") or 0))
                else:
                    lines.append("- H5 %s: 失败 %s" %
                                 (h["account"], h.get("error") or h.get("result")))
        summary = "\n".join(lines)
        # 结构化落盘，供 panel.py 展示（写失败不影响签到结果）
        last_run = {
            "date": signer.state.today,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S",
                                     time.localtime(started)),
            "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "duration_sec": round(duration, 1),
            "protocol": signer.protocol,
            "dry_run": bool(args.dry_run),
            "stats": dict(s),
            "accounts": results,
            "h5": h5_results,
            "failures": signer.failures,
            "summary": lines,
        }
        try:
            run_path = os.path.join(
                os.path.dirname(os.path.abspath(args.config)), "last_run.json")
            with open(run_path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(last_run, f, ensure_ascii=False, indent=2)
            os.replace(run_path + ".tmp", run_path)
            os.chmod(run_path, 0o600)
        except OSError as e:
            log.warn("写 last_run.json 失败（不影响签到）: %s", str(e)[:80])
        log.info("\n" + summary)
        signer.send_notify(summary)
    finally:
        lock.release()
        log.close()

    # 凭证失效 / 列表失败 / 空列表 / 异常 → 硬失败；有任何失败的吧也返回 1，
    # 便于 cron 告警发现「部分漏签」。dry-run 不告警。
    hard_fail = any(r.get("error") in ("cookie_expired", "list_failed", "empty_list",
                                       "exception", "fid_failed")
                    for r in results)
    # 有 fail 或者有「无法判定」都算部分失败：全部 uncertain 时结果其实是
    # 一个都没确认签上，退出码不能是 0，否则 cron 会静默当成成功。
    partial_fail = (s["fail"] > 0 or s["uncertain"] > 0) and not args.dry_run
    h5_fail = any(not h.get("ok") for h in h5_results) and not args.dry_run
    return 1 if (hard_fail or partial_fail or h5_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
