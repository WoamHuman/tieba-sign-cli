"""极简 HTTP 客户端（urllib 标准库）。

设计取舍：不做连接池、不做并发、不复用 socket。每次请求新建连接，
配合单线程 + 抖动，流量形态最接近人工逐个点签到。
"""

import gzip
import http.client as httpclient
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib


class HttpError(Exception):
    def __init__(self, status, body):
        super().__init__("HTTP %s: %s" % (status, body[:120]))
        self.status = status
        self.body = body


class Client:
    # 单次响应体上限：mylike 千吧账号翻页约 4MB，留足余量防内存打爆
    MAX_BODY = 16 * 1024 * 1024

    def __init__(self, timeout=15, logger=None):
        self.timeout = max(1.0, float(timeout))
        self.logger = logger
        self.ctx = ssl.create_default_context()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.ctx),
            urllib.request.HTTPRedirectHandler(),
        )

    def request(self, method, url, headers, data=None, retries=2):
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data, encoding="utf-8").encode("utf-8")
        last = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    hdrs = r.headers
                    try:
                        # 不带长度读：http.client 才会按 Content-Length 校验完整性，
                        # 提前断开时抛 IncompleteRead 并带上 partial。
                        raw = r.read()
                    except httpclient.IncompleteRead as e:
                        # 响应体中途被掐断（云机出口按量截断、或服务端限流）。
                        # 这是确定性失败，原样重发只会在同一字节处再断一次，
                        # 白白耗掉重试预算，所以记一次诊断就收手。
                        partial = e.partial or b""
                        if self.logger:
                            self.logger.warn(
                                "响应体被截断：已读 %d 字节 "
                                "(Content-Length=%s, Transfer-Encoding=%s, "
                                "Content-Encoding=%s)，跳过重试",
                                len(partial), hdrs.get("Content-Length"),
                                hdrs.get("Transfer-Encoding"),
                                hdrs.get("Content-Encoding"))
                        if not partial:
                            raise
                        raw = partial
                    if len(raw) > self.MAX_BODY:
                        raise ValueError("响应体超过 %d 字节" % self.MAX_BODY)
                    charset = "utf-8"
                    ct = hdrs.get("Content-Type", "")
                    if "charset=" in ct:
                        charset = ct.split("charset=", 1)[1].split(";")[0].strip()
                    text = self._decode(self._decompress(
                        raw, hdrs.get("Content-Encoding", "")), charset)
                    return r.status, r.geturl(), text
            except urllib.error.HTTPError as e:
                raw = e.read()
                last = HttpError(e.code, raw.decode("utf-8", "replace"))
                # 4xx（除 429）不重试，是业务逻辑问题
                if 400 <= e.code < 500 and e.code != 429:
                    raise last
            except Exception as e:
                last = e
            if attempt < retries:
                delay = min(8.0, 1.5 * (2 ** attempt))
                if self.logger:
                    self.logger.warn("请求失败(%s)，%.1fs 后重试 %d/%d: %s" %
                                     (type(last).__name__, delay, attempt + 1, retries, str(last)[:100]))
                time.sleep(delay)
        raise last

    @staticmethod
    def _decompress(raw, enc):
        """解压；截断的压缩流增量解出已到达的部分，上层再做容错解析。"""
        try:
            if "gzip" in enc:
                return gzip.decompress(raw)
            if "deflate" in enc:
                try:
                    return zlib.decompress(raw)
                except zlib.error:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
        except Exception:
            # 增量解压抢救截断流：能解多少是多少
            for wbits in (31, -zlib.MAX_WBITS):
                try:
                    d = zlib.decompressobj(wbits)
                    out = d.decompress(raw)
                    if out:
                        return out
                except Exception:
                    continue
            return raw
        return raw

    @staticmethod
    def _decode(raw, charset):
        """按声明的 charset 解码；非法/不匹配时逐级回退，别让一个错标头毁掉整轮。"""
        for enc in (charset, "utf-8", "gb18030"):
            if not enc:
                continue
            try:
                return raw.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("utf-8", "replace")

    def get(self, url, headers, **kw):
        return self.request("GET", url, headers, None, **kw)

    def post(self, url, headers, data, **kw):
        return self.request("POST", url, headers, data, **kw)


def parse_json(text):
    return json.loads(text)
