# 贴吧签到 · 服务器版

零第三方依赖，只用 Python 3.7+ 标准库。**单线程**、**低速随机抖动**、**多账号 Cookie**、**每日幂等**。

## 为什么这样设计

- 对标 `ihmily/TiebaSigner`，但修掉它的四个致命问题：单页账号 `pn_list[-1]` 崩溃误报 cookie 过期、失败退出码仍 0、`cookie.json` 随镜像泄露、无限速并发触发风控。
- 全程串行：一个账号一个吧一个请求，请求间随机 `sleep`，每 10 个吧额外长休息，账号间再隔一段。没有 `asyncio.gather`、没有线程池、没有连接池（`Connection: close`）。**慢是特性，不是缺陷**。节奏借鉴 `LuoSue/TiebaSignIn-1`（每吧 1.0–2.5 s + 每 10 个休 5–10 s），本工具默认更保守。
- 不用 `aiotieba`：它需要编译 C 扩展与一堆依赖。这里只用标准库复刻客户端协议（`/c/c/forum/sign` + `tiebaclient!!!` 签名），默认走**客户端接口**——签到经验按客户端计（每个吧 +8）。签名算法与 aiotieba、kookxiang/Tieba_Sign-Go 两处独立实现逐字核对过。
- 客户端接口不可用时，配置里一行 `"protocol": "web"` 即可退回 Web 端 `/sign/add`（无签名，经验可能按网页计）。

## 快速开始

```bash
unzip tieba-sign-server.zip && cd tieba-sign-server
cp config.example.json config.json
chmod 600 config.json
# 编辑 config.json 填入 BDUSS / STOKEN
python3 sign.py --check       # 只校验凭证格式，不联网
python3 sign.py --dry-run     # 拉列表但不提交签到，预演
python3 sign.py               # 正式运行
```

### Cookie 怎么取

1. 浏览器登录 `https://tieba.baidu.com`
2. F12 → Network → 刷新 → 点任一 `tieba.baidu.com` 请求
3. Request Headers → 复制整条 `Cookie` 值（必须含 `BDUSS` 和 `STOKEN`）
4. 粘到 `config.json` 对应账号的 `cookie` 字段

`BDUSS`/`STOKEN` 等价明文密码。`config.json` 权限 600，不要进 git、不要进 Docker 镜像、不要贴到日志。日志内置脱敏（`BDUSS=***`）。

## 配置项

| 键 | 默认 | 说明 |
|---|---|---|
| `accounts[]` | — | `{name, enabled, cookie}`，多账号按顺序串行；`name` 必须唯一（state 按它分组） |
| `protocol` | `client` | `client`=客户端 `/c/c/forum/sign`（BDUSS 在表单 + 签名）；`client_fid`=官方 9.0 口径（BDUSS 走 Cookie 头，表单 `kw/fid/tbs`，fid 由 `/c/f/forum/like` 拉取）；`web`=`/sign/add`（无签名，备用） |
| `list_source` | `auto` | `auto`/`mobile` 走 `/mo/q/newmoindex`；`web` 走网页翻页；`like` 走客户端 `/c/f/forum/like`（可用 `like_page_size` 调小单页，绕开出口按量截断） |
| `client_version` | `22.5.1.0` | `client` 协议的版本号，参与签名；`client_fid` 不用它 |
| `retry_transient` | `2` | 服务端瞬时错误（`300004 加载数据失败`）的退避重试次数；`0` 关闭 |
| `utc_offset_hours` | `8` | state 的「今天」按此偏移算。服务器跑 UTC 时保持 8，否则北京时间 00:00–08:00 会把新一天误判成已签 |
| `pace.sign_delay_min/max` | 3 / 8 秒 | 每两个吧之间的随机抖动 |
| `pace.page_delay_min/max` | 2 / 4 秒 | 翻页之间 |
| `pace.account_gap_min/max` | 20 / 45 秒 | 账号之间 |
| `pace.fail_backoff_min/max` | 5 / 12 秒 | 单个吧失败后额外退避 |
| `pace.batch_rest_every` | 10 | 每签 N 个吧额外长休息一次，打断匀速指纹 |
| `pace.batch_rest_min/max` | 8 / 20 秒 | 长休息区间（取自 `LuoSue/TiebaSignIn-1` 的节奏） |
| `pace.max_fail_abort` | 3 | 连续失败 N 个吧就中止该账号，防止风控放大；`0`=不按连续失败中止。未判定（uncertain）不计数 |
| `pace.retry` | 2 | 列表/网页签到的网络错误重试（指数退避）；4xx 业务错误不重试。**客户端签到固定不重试**（非幂等，重复 POST 只会加重风控） |
| `list_source` | `auto` | `auto`=优先移动端 JSON 列表、失败回退网页版；`mobile`=只用移动端（不回退）；`web`=强制网页版翻页 |
| `timeout` | 15 秒 | 单次请求超时 |
| `log_level` | INFO | DEBUG/INFO/WARN/ERROR |
| `log_file` | `run.log` | 600 权限追加写，相对路径基于 config 所在目录 |
| `state_file` | `state.json` | 当日已签吧记录，600 权限，跨天自动重置 |
| `notify.enabled` / `webhook` | true / 空 | 任意接受 JSON POST 的 webhook（Server酱/钉钉/飞书/企微/自建） |

也可用环境变量 `TIEBA_CONFIG` 指向别处配置；`--config` 优先。

## 命令

| 命令 | 作用 |
|---|---|
| `python3 sign.py --check` | 校验配置与凭证格式，**不联网** |
| `python3 sign.py --dry-run` | 拉列表 + 打印将签的吧，**不 POST、不写 state** |
| `python3 sign.py` | 正式签到，跳过当日已签的吧 |
| `python3 sign.py --once` | 忽略 state 强制重跑（不建议，会重复打接口） |
| `python3 sign.py --log-level DEBUG` | 打印抖动秒数等细节 |
| `python3 sign.py --quiet` | 不输出到 stderr（仍写日志文件） |

退出码：`0` 正常；`1` 有失败（凭证失效 / 列表失败 / 空列表 / 单个账号异常 / 任意吧漏签）；`2` 配置错误；`3` 已有实例在运行（`flock` 锁）。cron 与 systemd 可据此告警。

同一 state 只允许一个进程运行：cron 与手动补跑撞车时，后启动的会带退出码 3 退出，不会重复打签到接口。

## 定时

### cron（每天 08:10，随机延后 0–300 秒避免固定时刻）

```cron
10 8 * * * sleep $((RANDOM \% 300)); cd /opt/tieba-sign-server && /usr/bin/python3 sign.py >> cron.log 2>&1
```

### systemd（推荐，带防重叠）

```bash
sudo cp deploy/tieba-sign.service deploy/tieba-sign.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tieba-sign.timer
systemctl list-timers tieba-sign.timer
journalctl -u tieba-sign.service -f
```

`service` 用 `Type=oneshot`，timer 用 `OnCalendar=*-*-* 08:00:00` + `RandomizedDelaySec=900`。

## 行为细节

- **每日幂等**：`state.json` 按日期记录已签吧，同一天重复运行不会重复请求。跨天自动清空。
- **单页账号**：没有 `pn=` 分页链接时按 1 页处理，不再 `IndexError`。
- **列表主路径**：`GET /mo/q/newmoindex`（移动端 JSON）**一次请求**同时拿到关注列表、`tbs`、每吧 `is_sign`。服务端已标记 `is_sign=1` 的吧直接跳过，不发签到请求——这是最有效的降速。
- **回退路径**：移动端不可用时自动降级 `GET /f/like/mylike[?&pn=N]` 翻页 + `html.parser` 严格解析（只认 `<a href*="kw=" title=...>`），整页解析不到再宽松解析，顺带取 `<span tbs=...>`。
- **tbs 兜底**：列表缺 tbs 时请求 `GET /dc/common/tbs` 取共享 tbs（只取一次，账号内复用）。
- **凭证失效**：列表返回 `not logined!` / 跳 `passport` / 签到返回 `user have no real name` → 立即中止该账号，不发后续请求。
- **风控信号**：`1102`（过快）按已签处理；`2150040`（要验证码）计为失败但立即放弃该吧，不重试。
- **接口**：默认 `POST /c/c/forum/sign`（表单 `BDUSS/_client_type/_client_version/kw/tbs` + `sign` 签名，host `c.tieba.baidu.com`），成功响应顶层带 `user_info.sign_bonus_point`，报告里累加为「+N 经验」。`client_fid` 协议改用官方 9.0 口径：`kw/fid/tbs` 三参数签名、BDUSS 走 Cookie 头、tbs 可由 `/c/s/login` 的 `anti.tbs` 取（详见 `../PROTOCOL-FROM-DEX.md`）。备用 `POST /sign/add`（表单 `ie/kw/tbs`，无签名）。
- **错误码语义**：`160002/340010/340011/3/1101/1102` → 今日已签；`340006/340008/160004` → 封禁/黑名单/硬失败（该吧放弃）；`1990055` → 未实名；`error_code=1` + `info.needlogin` → 未登录，立即中止账号。
- **未判定（uncertain）**：`error_code=0` 且不带 `user_info`（已签的主流变体之一）、HTTP 200 但响应体为空、非 JSON——既不能证明签上也不能证明失败。处理：隔 2–4 秒重放一次拿到明确码；仍不明则轮末拉一次移动端列表核验 `is_sign`，已签的改判并写入 state。**不计入 `max_fail_abort`，不会再因误判打停整轮。**
- **tbs**：只要 `is_login=1` 才算取到；未登录时 `/dc/common/tbs` 仍会返回一个游客 tbs，直接用会全部签到失败。tbs 疑似失效时每账号最多刷新 2 次。
- **通知**：最终汇总 POST 到 webhook，payload 同时带 `text`/`desp`/`content.text` 兼容多平台；dry-run 不发。

## 风控提醒

默认间隔偏保守（吧间 3–8 秒），关注吧多时一轮可能跑十几分钟，属预期。不要调成 0、不要开多进程并行、不要 `--once` 反复跑。百度可能返回验证码或给 0 经验分，本工具对「已签」和明确失败做了区分，但无法绕过验证码——遇到就停。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

92 项本地测试，起内网 mock server，不联网、不用真实 Cookie。覆盖凭证解析、脱敏、每日幂等与状态损坏、单页列表、严格/宽松解析、登录页识别、串行签到、失败中止、客户端签名（mock 端逐请求复算）、经验统计、tbs 刷新、未登录与 tbs 失效的区分、已签三变体（160002/340011/0 无 user_info）、空响应体、未判定重放与轮末列表核验、参数收敛、日志轮转、CLI 校验。

审计报告见同目录上一级的 `AUDIT-CODE.md`（30 项已修 + 10 项明确不修的残余风险）。

## 文件

```
sign.py                      主入口
config.example.json          配置模板
tieba_sign/
  __init__.py
  cookies.py                 Cookie 解析 + 请求头
  http_client.py             urllib 客户端（重试/退避/gzip）
  proto.py                   客户端协议：签名、响应分类、tbs 解析
  signer.py                  列表解析、抖动、签到、幂等、通知
  logger.py                  脱敏日志
tests/test_local.py           回归测试
deploy/
  tieba-sign.service         systemd oneshot
  tieba-sign.timer           systemd timer
  cron.example               cron 示例
```
