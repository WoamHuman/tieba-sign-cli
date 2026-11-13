"""贴吧客户端签到协议：/c/c/forum/sign + tiebaclient!!! 签名。

协议依据（两处独立实现交叉核对）：
- aiotieba 4.7.1 `api/sign_forum/_api.py`：参数 BDUSS/_client_version/kw/tbs，
  `helper/crypto/sign.py::compute_sign` 按 key 排序拼 `k=v` 后追加 salt 做 MD5。
- kookxiang/Tieba_Sign-Go `TiebaSign/baiduHelper.go:159-230`：同样排序拼接，
  MD5 后 `strings.ToUpper`；并给出错误码分组（160002/340010/3 = 已签）。

差异处理：aiotieba 发小写 hexdigest，两个老实现发大写。服务端两者都收
（aiotieba 长期可用的既成事实），本实现发大写，与官方 App 行为一致。

响应形状（2026-11 用真凭证实测）：
    成功 {"error_code":"0","error_msg":"","user_info":{"sign_bonus_point":6,
          "is_sign_in":1,"sign_time":...,"user_level":...}}   # 约 3000 字节
    已签三变体：
          {"error_code":"160002","error_msg":"亲，你之前已经签过了"}
          {"error_code":"340011","error_msg":"你签得太快了，先看看贴子再来签吧:)"}
          {"error_code":"0"}            # 无 user_info，无 error_msg，仅 error_code
    失败 {"error_code":"340006","error_msg":"..."}
另有 HTTP 200 + 空响应体但该吧确实签上的情形（实测反原神吧：body 0 字节，
该吧 exp 1→7、等级 1→2）。空 body 不能判失败。
注意 error_code 是字符串；`user_info` 在顶层而非 data 下（aiotieba 读法）。
"""

import hashlib
import json

APP_BASE = "https://c.tieba.baidu.com"
SIGN_PATH = "/c/c/forum/sign"
TBS_PATH = "/dc/common/tbs"
SALT = "tiebaclient!!!"
# 与 aiotieba LATEST_VERSION 一致；服务端不校验具体版本号（老实现用 1.2/12.22 均可）
DEFAULT_CLIENT_VERSION = "22.5.1.0"
CLIENT_TYPE = "4"

# 已签到：客户端正常重复签到 / 网页版"签到过快" / 短时间重放
# 340011「你签得太快了」是实测撞到的已签变体，漏掉会被当成失败
ALREADY_CODES = frozenset(("3", "1101", "1102", "160002", "340010", "340011"))
# 硬失败：封禁、黑名单、未实名——重试无意义，直接放弃该吧
HARD_CODES = frozenset(("340006", "340008", "160004", "1990055"))
# 服务端瞬时错误：退避后重试通常能过（实测 300004「加载数据失败」偶发）
RETRY_CODES = frozenset(("300004",))
# 软失败里怀疑是 tbs 失效的：刷新 tbs 后值得再试一次
# 注意 "1" 同时也是「未登录」的 error_code，必须靠 info.needlogin 先区分，
# 否则会把凭证失效误当成 tbs 过期反复重试（实测未登录响应：
# {"error_code":"1","error_msg":"用户未登录或登录失败...","info":{"needlogin":"1"}}）
# 320022=tbs 与 fid 会话不匹配（用列表 tbs 去打客户端签到的典型症状）
TBS_INVALID_CODES = frozenset(("1", "2", "4", "5", "320022"))


class Result:
    """单吧签到结果。kind ∈ {ok, already, uncertain, soft, hard, expired}。"""

    __slots__ = ("kind", "exp", "code", "msg")

    def __init__(self, kind, exp=0, code="", msg=""):
        self.kind = kind
        self.exp = exp
        self.code = code
        self.msg = msg

    def __repr__(self):
        return "Result(%s, exp=%s, code=%s)" % (self.kind, self.exp, self.code)


def compute_sign(params):
    """按 key 排序拼 `k=v`，末尾追加 salt，MD5 后大写。

    params 为 (key, value) 序列；value 用原始未编码字符串（发送时才 urlencode）。
    """
    raw = "".join("%s=%s" % (k, v) for k, v in sorted(params))
    return hashlib.md5((raw + SALT).encode("utf-8")).hexdigest().upper()


def build_form(cookie, fname, tbs, version=None):
    """构造已签名的表单 dict（不含 urlencode）。"""
    params = [
        ("BDUSS", cookie["BDUSS"]),
        ("_client_type", CLIENT_TYPE),
        ("_client_version", version or DEFAULT_CLIENT_VERSION),
        ("kw", fname),
        ("tbs", tbs),
    ]
    form = dict(params)
    form["sign"] = compute_sign(params)
    return form


# ---- 官方 App 9.0 路径（脱壳 dex 实证） ----
# 参数只有 kw/fid/tbs，BDUSS 走 Cookie 头；tbs 来自 /c/s/login 的 message.anti.tbs。
LOGIN_PATH = "/c/s/login"
LOGIN_CLIENT_TYPE = "2"
LOGIN_CLIENT_VERSION = "6.7.0"
LOGIN_IMEI = "000000000000000"
LIKE_PATH = "/c/f/forum/like"
LIKE_CLIENT_VERSION = "6.5.8"


def compute_sign_fid(fid, kw, tbs):
    """官方口径：固定顺序 fid/kw/tbs 拼接后加 salt，MD5 大写。"""
    raw = "fid=%s" % (fid,) + "kw=%s" % (kw,) + "tbs=%s" % (tbs,)
    return hashlib.md5((raw + SALT).encode("utf-8")).hexdigest().upper()


def build_sign_form(fname, fid, tbs):
    """官方签到的表单（不含 urlencode；BDUSS 由 Cookie 头带）。"""
    return {"kw": fname, "fid": str(fid), "tbs": tbs,
            "sign": compute_sign_fid(fid, fname, tbs)}


def build_login_form(bduss):
    """登录表单：拿 anti.tbs 用。"""
    params = [
        ("_client_type", LOGIN_CLIENT_TYPE),
        ("_client_version", LOGIN_CLIENT_VERSION),
        ("_phone_imei", LOGIN_IMEI),
        ("bdusstoken", bduss),
    ]
    raw = "".join("%s=%s" % (k, v) for k, v in params)
    form = dict(params)
    form["sign"] = hashlib.md5((raw + SALT).encode("utf-8")).hexdigest().upper()
    return form


def build_like_form(page_no, page_size=100):
    """关注吧列表表单。

    page_size 可调小：某些出口（云机/代理）会把大响应从中途截断，
    小分页能让单次响应落在阈值以下。签名按实际发送的参数算，改大小不影响。
    """
    params = [
        ("_client_version", LIKE_CLIENT_VERSION),
        ("page_no", str(page_no)),
        ("page_size", str(int(page_size))),
    ]
    raw = "".join("%s=%s" % (k, v) for k, v in params)
    form = dict(params)
    form["sign"] = hashlib.md5((raw + SALT).encode("utf-8")).hexdigest().upper()
    return form


def parse_login_tbs(resp):
    """从 /c/s/login 响应取 anti.tbs。返回 (tbs 或 None, 失败原因)。"""
    if not isinstance(resp, dict):
        return None, "响应不是 JSON 对象"
    for node in (resp.get("message"), resp):
        if isinstance(node, dict):
            anti = node.get("anti")
            if isinstance(anti, dict):
                tbs = str(anti.get("tbs") or "").strip()
                if tbs:
                    return tbs, ""
    return None, "响应无 anti.tbs"


def parse_like_page(resp):
    """解析 /c/f/forum/like。返回 (列表[(name, fid)], has_more, 失败原因)。

    forum_list 是对象：key 为分类名，value 为吧数组的字符串。
    """
    if not isinstance(resp, dict):
        return [], False, "响应不是 JSON 对象"
    msg = resp.get("message") if isinstance(resp.get("message"), dict) else resp
    fl = msg.get("forum_list")
    if isinstance(fl, str):
        try:
            fl = json.loads(fl)
        except ValueError:
            return [], False, "forum_list 不是合法 JSON"
    # 三种形状都见过：{"分类名": [...]}、平铺 [...]、空 []
    if isinstance(fl, list):
        groups = [fl]
    elif isinstance(fl, dict):
        groups = list(fl.values())
    else:
        return [], False, "响应无 forum_list"
    out = []
    for group in groups:
        items = group
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except ValueError:
                continue
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            fid = it.get("id")
            if name and fid not in (None, ""):
                out.append((name, str(fid)))
    # has_more 有 "1"/1/True 三种写法，str(True) != "1"，按值判断
    has_more = msg.get("has_more") in (1, True, "1", "true", "True")
    return out, has_more, ""


def classify(resp):
    """把签到响应分类成 Result。

    判据顺序刻意如此：先找经验字段（唯一能证明真成功的证据），再看错误码。
    只看 error_code=0 不够——已签时服务端会返回 0 且不带 user_info；
    但这种响应同样可能是真签上了（空 body 情形见过），故判 uncertain 而非 soft，
    由上层重放确认 + 轮末核验，不占中止配额。
    """
    if not isinstance(resp, dict):
        return Result("soft", 0, "", "响应不是 JSON 对象")

    ui = resp.get("user_info")
    if not isinstance(ui, dict):
        data = resp.get("data")
        ui = data.get("user_info") if isinstance(data, dict) else None
    if isinstance(ui, dict) and "sign_bonus_point" in ui:
        try:
            exp = int(ui.get("sign_bonus_point") or 0)
        except (TypeError, ValueError):
            exp = 0
        return Result("ok", exp, "0", "")

    code = resp.get("error_code")
    if code is None:
        code = resp.get("no")
    if code is None:
        code = resp.get("errno")
    code = "" if code is None else str(code).strip()
    msg = str(resp.get("error_msg") or resp.get("usermsg") or resp.get("error") or "")

    # 未登录优先级高于一切错误码：实测它借用了 error_code=1，
    # 只看码会误判成 tbs 失效。
    info = resp.get("info") if isinstance(resp.get("info"), dict) else {}
    if (str(info.get("needlogin") or "") == "1"
            or str(info.get("checkUserLogin") or "") == "1"
            or "未登录" in msg or "登录失败" in msg):
        return Result("expired", 0, code, msg)
    if code in ALREADY_CODES:
        return Result("already", 0, code, msg)
    if code in HARD_CODES:
        return Result("hard", 0, code, msg)
    if code in RETRY_CODES:
        return Result("retry", 0, code, msg)
    if code in ("", "0"):
        # 无错误码也无经验字段：既不能证明签上，也不能判失败。
        # 实测这是「已签 / 签得太快」的主流形状之一（整个 user_info 缺失），
        # 不是静默限流——判 soft 会把已签的吧当成失败并触发中止保护。
        # 交给上层重放一次 + 轮末拉列表核验 is_sign。
        return Result("uncertain", 0, code, msg or "无 error_code 也无 user_info")
    return Result("soft", 0, code, msg)


def parse_tbs(resp):
    """解析 /dc/common/tbs。返回 (tbs 或 None, 失败原因)。"""
    if not isinstance(resp, dict):
        return None, "响应不是 JSON 对象"
    is_login = resp.get("is_login")
    if is_login not in (1, "1", True, "true", "True"):
        return None, "is_login=%r" % (is_login,)
    tbs = str(resp.get("tbs") or "").strip()
    if not tbs:
        return None, "响应无 tbs 字段"
    return tbs, ""
