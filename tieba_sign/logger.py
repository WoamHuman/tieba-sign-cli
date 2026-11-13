"""日志：控制台 + 文件轮转，内置凭证脱敏。"""

import os
import re
import sys
import datetime

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
# 只匹配「键名=值」形式；不匹配 "Cookie: BDUSS=..." 这种头标签，
# 避免把后面的 BDUSS 一起吞掉。长键名放前面，否则 BDUSS 会先吃掉 _BFESS 前缀。
_RE_SECRET = re.compile(
    r"\b(BDUSS_BFESS|BDUSS|STOKEN|BAIDUID_BFESS|BAIDUID|PTOKEN|Authorization)\s*=\s*([^\s;,&\"']+)",
    re.I)
# tbs 是会话令牌，但日志里也用它打印"有/无"；只脱敏看起来像真令牌的长串。
_RE_TBS = re.compile(r"\b(tbs)\s*=\s*([A-Za-z0-9+/=_-]{16,})", re.I)


def redact(s):
    out = _RE_SECRET.sub(lambda m: "%s=***" % m.group(1), str(s))
    return _RE_TBS.sub(lambda m: "%s=***" % m.group(1), out)


class Logger:
    """按大小轮转的日志器。

    轮转必须存在：签到脚本挂在 cron 上跑一年，日志能涨到几百 MB 把磁盘撑满。
    """

    def __init__(self, level="INFO", log_file=None, quiet=False,
                 max_bytes=10 * 1024 * 1024, backups=3):
        self.level = _LEVELS.get(str(level).upper(), 20)
        self.quiet = quiet
        self.fh = None
        self.path = None
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.backups = max(1, int(backups))
        self._size = 0
        if log_file:
            d = os.path.dirname(log_file)
            if d:
                os.makedirs(d, exist_ok=True)
            self.path = log_file
            self.fh = open(log_file, "a", encoding="utf-8")
            os.chmod(log_file, 0o600)
            try:
                self._size = os.path.getsize(log_file)
            except OSError:
                self._size = 0

    def _rotate(self):
        """file -> file.1 -> file.2 ...，最老的丢弃。失败就继续写原文件。"""
        try:
            self.fh.close()
            for i in range(self.backups - 1, 0, -1):
                src = "%s.%d" % (self.path, i)
                if os.path.exists(src):
                    os.replace(src, "%s.%d" % (self.path, i + 1))
            os.replace(self.path, self.path + ".1")
            self.fh = open(self.path, "a", encoding="utf-8")
            os.chmod(self.path, 0o600)
            self._size = 0
        except OSError:
            try:
                self.fh = open(self.path, "a", encoding="utf-8")
            except OSError:
                self.fh = None

    def _log(self, lvl, msg, args=()):
        if _LEVELS[lvl] < self.level:
            return
        try:
            line = msg % args if args else str(msg)
        except Exception:
            line = str(msg)
        line = redact(line)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        out = "%s [%s] %s" % (ts, lvl, line)
        if not self.quiet:
            print(out, file=sys.stderr, flush=True)
        if self.fh:
            try:
                self.fh.write(out + "\n")
                self.fh.flush()
                self._size += len(out.encode("utf-8")) + 1
                if self._size >= self.max_bytes:
                    self._rotate()
            except (OSError, ValueError):
                pass

    def debug(self, msg, *a): self._log("DEBUG", msg, a)
    def info(self, msg, *a): self._log("INFO", msg, a)
    def warn(self, msg, *a): self._log("WARN", msg, a)
    def error(self, msg, *a): self._log("ERROR", msg, a)

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None
