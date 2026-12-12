#!/usr/bin/env python3
"""每天签到的包装器：跑 sign.py；如果有吧因为硬失败（封禁/黑名单/未实名）
导致失败，就把那些吧加进 config.json 的 exclude_forums，再重跑一次。

用法：
    python3 run_daily.py                  # 正式跑一次，必要时排除并重跑
    python3 run_daily.py --dry-run        # 只预演，不 POST、不改配置
    python3 run_daily.py --config PATH     # 指定配置文件（默认同目录 config.json）

只重跑一次，避免无限循环。只加硬失败码的吧：
340006 / 340008 / 160004 / 1990055（见 tieba_sign/proto.py HARD_CODES）。
state.json 已记录第一轮签成功的吧，重跑时会自动跳过，不会重复签到。
config.json 只改 exclude_forums 一个键，其他内容原样保留，权限保持 600。
"""

import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
SIGN_PY = os.path.join(HERE, "sign.py")

# 硬失败码：封禁、黑名单、未实名——重试无意义，直接放弃该吧
HARD_CODES = {"340006", "340008", "160004", "1990055"}


def last_run_path(config_path):
    return os.path.join(os.path.dirname(os.path.abspath(config_path)),
                        "last_run.json")


def hard_failed_forums(config_path):
    """从 last_run.json 里取出本轮硬失败的吧名（保序去重）。"""
    try:
        with open(last_run_path(config_path), "r", encoding="utf-8") as f:
            run = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for item in run.get("failures") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("code") or "").strip() in HARD_CODES:
            name = str(item.get("forum") or "").strip()
            if name and name not in out:
                out.append(name)
    return out


def add_to_exclude(config_path, names):
    """把吧名并进 config.json 的 exclude_forums，返回新加的那些。"""
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    old = cfg.get("exclude_forums") or []
    if isinstance(old, str):
        old = [old]
    have = {str(x).strip() for x in old if str(x).strip()}
    new = [n for n in names if n not in have]
    if not new:
        return []
    cfg["exclude_forums"] = [str(x).strip() for x in old if str(x).strip()] + new
    tmp = config_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, config_path)
    os.chmod(config_path, 0o600)
    return new


def run_sign(config_path, dry_run):
    cmd = [sys.executable, SIGN_PY, "--config", config_path]
    if dry_run:
        cmd.append("--dry-run")
    return subprocess.run(cmd).returncode


def main(argv=None):
    ap = argparse.ArgumentParser(description="贴吧每日签到包装器（硬失败自动排除并重跑一次）")
    ap.add_argument("--config", default=os.environ.get("TIEBA_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--dry-run", action="store_true", help="只预演，不 POST、不改配置")
    args = ap.parse_args(argv)

    rc = run_sign(args.config, args.dry_run)
    if args.dry_run or rc == 0:
        return rc

    failed = hard_failed_forums(args.config)
    if not failed:
        print("run_daily: 本轮失败但没有硬失败的吧，不重跑（退出码 %d）" % rc,
              file=sys.stderr)
        return rc

    new = add_to_exclude(args.config, failed)
    if not new:
        print("run_daily: 硬失败的吧已在排除名单中，不重跑（退出码 %d）" % rc,
              file=sys.stderr)
        return rc

    print("run_daily: %d 个吧硬失败，已加进 exclude_forums，重跑一次: %s"
          % (len(new), "、".join(new)), file=sys.stderr)
    rc2 = run_sign(args.config, args.dry_run)
    print("run_daily: 重跑退出码 %d" % rc2, file=sys.stderr)
    return rc2


if __name__ == "__main__":
    sys.exit(main())
