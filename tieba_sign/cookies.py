"""Cookie 解析与请求头构造。

只依赖标准库。凭证一律从 config.json 读取，绝不写日志、绝不进命令行参数。
"""

import re
from urllib.parse import unquote

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/120.0.0.0 Safari/537.36")

_REQUIRED = ("BDUSS",)
# STOKEN 不是必需：客户端签到接口只用 BDUSS + tbs；网页列表/签到同样只校验 BDUSS。
# 保留解析是为了兼容用户粘贴整条 Cookie，以及后续可能用到 Web 专属接口。
_OPTIONAL_HINT = ("STOKEN",)


class CookieError(ValueError):
    pass


def parse_cookie(raw):
    """把浏览器复制的整条 Cookie 字符串解析成 dict。

    兼容三种输入：
    - "BDUSS=xxx; STOKEN=yyy; BAIDUID=zzz"
    - "Cookie: BDUSS=xxx; STOKEN=yyy"
    - 单个 "BDUSS=xxx"（会报缺 STOKEN）
    """
    if not isinstance(raw, str) or not raw.strip():
        raise CookieError("cookie 为空")
    s = raw.strip()
    s = re.sub(r"^\s*cookie\s*:\s*", "", s, flags=re.I)
    out = {}
    for part in s.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"')
        if k:
            # Cookie 值偶尔被复制成 URL 编码形式
            if "%" in v:
                v = unquote(v)
            out[k] = v
    missing = [k for k in _REQUIRED if not out.get(k)]
    if missing:
        raise CookieError("缺少必需凭证: %s（从浏览器登录 tieba.baidu.com 后复制整条 Cookie）"
                          % ", ".join(missing))
    return out


def validate_account(acc):
    """校验并返回 (name, cookie_dict)。"""
    if not isinstance(acc, dict):
        raise CookieError("账号条目必须是对象")
    name = str(acc.get("name") or "").strip()
    if not name:
        raise CookieError("账号缺少 name")
    if acc.get("enabled", True) is False:
        return name, None
    return name, parse_cookie(acc.get("cookie", ""))


def headers(cookie_dict, extra=None):
    """构造 Web 端请求头。"""
    h = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Connection": "close",
        "Accept-Encoding": "gzip, deflate",
        "Cookie": "; ".join("%s=%s" % (k, v) for k, v in cookie_dict.items()),
    }
    if extra:
        h.update(extra)
    return h


def form_headers(cookie_dict, referer="https://tieba.baidu.com/"):
    return headers(cookie_dict, {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": "https://tieba.baidu.com",
        "Referer": referer,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    })
