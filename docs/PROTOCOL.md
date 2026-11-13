# 客户端协议（来源：9.0 脱壳 dex）

反编译 `dump/classes.dex` 所得，类 `com.baidutieba.action.*`。所有请求为 `application/x-www-form-urlencoded`，Cookie 头带完整 cookie 串。

## 1. 登录取 tbs
`POST http://c.tieba.baidu.com/c/s/login`（`ClientLogin.Logining`）

| 参数 | 值 |
|---|---|
| `_client_type` | `2` |
| `_client_version` | `6.7.0` |
| `_phone_imei` | `000000000000000` |
| `bdusstoken` | cookie 中 BDUSS 的值 |
| `sign` | `MD5("_client_type=2_client_version=6.7.0_phone_imei=000000000000000bdusstoken=" + BDUSS + "tiebaclient!!!")` |

响应取 `message.anti.tbs`，同批给 `message.user.id`、`message.user.name`。

## 2. 关注吧列表
`POST http://tieba.baidu.com/c/f/forum/like`（`LikeTieBaList.LikeSelect`）

| 参数 | 值 |
|---|---|
| `_client_version` | `6.5.8` |
| `page_no` | 1, 2, … |
| `page_size` | `100` |
| `sign` | `MD5("_client_version=6.5.8page_no=" + page_no + "page_size=100tiebaclient!!!")` |

响应 `message.has_more` 为 `"1"` 时翻页；`message.forum_list` 是对象（key 为分类名，value 为吧数组的字符串），每项含 `id`（即 fid）与 `name`（吧名）。

## 3. 签到
`POST http://c.tieba.baidu.com/c/c/forum/sign`（`Sign.ToSign`）

| 参数 | 值 |
|---|---|
| `kw` | 吧名 |
| `fid` | 吧 id（列表接口给） |
| `tbs` | 步骤 1 的 `anti.tbs` |
| `sign` | `MD5("fid=" + fid + "kw=" + kw + "tbs=" + tbs + "tiebaclient!!!")` |

成功判定 `message.error_code ∈ {"0","160002","340011"}`——与 `proto.py` 的 `ALREADY_CODES` 一致。`VolleyUtils` 把整个响应包在 `message` 下，服务端真实响应仍是顶层 `error_code`。

## 4. 取消关注
先按步骤 1 取 tbs，再打 `/c/c/forum/unfavo`。

## 5. 执行模型
- 多账号：`LitepalOneKeySigin` 遍历账号并发。
- 单账号：`LitepalSearch` 遍历 `forum_list` 逐吧调 `Sign.ToSign`，请求经 `Search.fixedThreadPool`（5 线程）发出，**吧间无间隔**。
- 无 `msign` 或批量接口；`highSpeedSign` / `re_highSpeedSign` 资源名未对应到任何批量实现。

## 6. 与现有 server 的差异

| 项 | `server/tieba_sign` | 官方 App 9.0 |
|---|---|---|
| 签到参数 | `BDUSS`/`_client_type=4`/`_client_version=22.5.1.0`/`kw`/`tbs` | `kw`/`fid`/`tbs` |
| 签名原文 | 全参数按 key 排序拼接 | 固定顺序 `fid`/`kw`/`tbs` |
| BDUSS 位置 | 表单字段 | Cookie 头 |
| tbs 来源 | `/dc/common/tbs` | `/c/s/login` → `message.anti.tbs` |
| 列表 | `/mo/q/newmoindex` | `/c/f/forum/like` |
| fid | 未使用 | 必需 |
| 节奏 | 单线程，吧间 3–8s 抖动 | 无间隔，5 线程并发 |
| 已签判定 | `0`/`160002`/`340011` | 同 |

结论：两种签名方式服务端都接受（server 已用真凭证验证），差异不构成故障。可选增强：`fid` 签名路径作为备选、tbs 增加 `/c/s/login` 分支。节奏不建议改——官方无间隔的代价就是频繁撞 `340011`。

## 7. 实测坑：两套 tbs 不通用

`/mo/q/newmoindex`（列表）返回的 `tbs` 与 `/dc/common/tbs`、`/c/s/login` 返回的 `tbs` 是两个独立会话值，互不通用。

用列表 tbs 配 `kw/fid/tbs` 表单打 `/c/c/forum/sign`，服务端返回：

```json
{"errno": 320022, "errmsg": "", "usermsg": "..."}
```

`errno` 字段而非 `error_code`，`classify()` 认不出会判 uncertain 并重放，179 个吧全部空转。BDUSS 放表单的 `client` 协议不受影响（认证走 BDUSS，tbs 只是附属参数）。

修法：`client_fid` 模式下 tbs 一律取 `/dc/common/tbs`（与 `/c/s/login` 的 `anti.tbs` 同值），实现见 `signer.load_fids()` 末尾的 `self._fid_tbs`。签到成功响应形如 `{"user_info":{"sign_bonus_point":6,...}}`，经验按客户端计（+6 / +8）。
