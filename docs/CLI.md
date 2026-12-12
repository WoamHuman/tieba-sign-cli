# CLI 与配置参考

## 命令

| 命令 | 作用 |
|---|---|
| `python3 sign.py --check` | 校验配置与凭证格式，**不联网** |
| `python3 sign.py --dry-run` | 拉列表 + 打印将签的吧，**不 POST、不写 state** |
| `python3 sign.py` | 正式签到（逐吧 + H5 每日任务） |
| `python3 sign.py --h5-only` | 只做 H5 每日任务（+5 成长值） |
| `python3 sign.py --no-h5` | 只逐吧签到，跳过 H5 |
| `python3 sign.py --once` | 忽略 state 强制重跑（不建议，会重复打接口） |
| `python3 sign.py --config PATH` | 指定配置文件（优先于 `TIEBA_CONFIG`） |
| `python3 sign.py --log-level DEBUG` | 打印抖动秒数等细节 |
| `python3 sign.py --quiet` | 不输出 stderr（仍写日志文件） |

退出码：`0` 正常；`1` 有失败（凭证失效 / 列表失败 / 空列表 / 单个账号异常 / 任意吧漏签）；`2` 配置错误；`3` 已有实例在运行（`flock` 锁）。

同一 state 只允许一个进程运行，cron 与手动补跑撞车时后启动的直接退 3，不会重复打签到接口。

## 配置项

| 键 | 默认 | 说明 |
|---|---|---|
| `accounts[]` | — | `{name, enabled, cookie}`，多账号串行；`name` 唯一（state 按它分组） |
| `protocol` | `client` | `client`=客户端 `/c/c/forum/sign`（BDUSS 在表单 + 签名）；`client_fid`=官方 9.0 口径（BDUSS 走 Cookie 头，表单 `kw/fid/tbs`，fid 由 `/c/f/forum/like` 拉）；`web`=`/sign/add`（无签名备用） |
| `client_version` | `22.5.1.0` | `client` 协议的版本号，参与签名 |
| `retry_transient` | `2` | 服务端瞬时错误（`300004`）的退避重试次数；`0` 关闭 |
| `utc_offset_hours` | `8` | state 的「今天」按此偏移算。服务器跑 UTC 时保持 8 |
| `exclude_forums` | `[]` | 排除名单：直接跳过，不发请求、不计失败。用于封禁/黑名单的吧 |
| `list_source` | `auto` | `auto`=移动端 → 分段（like）→ 网页逐级回退；`mobile` / `like` / `web` 可强制 |
| `like_page_size` | `10` | `like` 源每页几个吧（约 1KB/页，落在出口 3226 字节截断阈值下）；解析失败自动减半到 5 |
| `timeout` | `15` | 单次请求超时（秒） |
| `log_level` | `INFO` | DEBUG / INFO / WARN / ERROR |
| `log_file` | `run.log` | 600 权限追加写，相对 config 所在目录 |
| `state_file` | `state.json` | 当日已签记录，600，跨天重置 |
| `h5_state_file` | `h5_state.json` | H5 每日任务幂等状态，600，跨天重置 |
| `notify.enabled` | `true` | 汇总是否 POST 到 webhook |
| `notify.webhook` | 空 | 任意收 JSON POST 的地址（Server酱 / 钉钉 / 飞书 / 企微 / 自建） |
| `notify.title` | 见示例 | 通知标题 |

### 节奏（`pace.*`，单位秒）

| 键 | 默认 | 说明 |
|---|---|---|
| `sign_delay_min/max` | 3 / 8 | 每两个吧之间 |
| `page_delay_min/max` | 2 / 4 | 翻页之间 |
| `account_gap_min/max` | 20 / 45 | 账号之间 |
| `fail_backoff_min/max` | 5 / 12 | 单个吧失败后额外退避 |
| `batch_rest_every` | 10 | 每签 N 个吧长休息一次 |
| `batch_rest_min/max` | 8 / 20 | 长休息区间 |
| `max_fail_abort` | 3 | 连续失败 N 个吧中止该账号；`0` 不按连续失败中止（未判定不计） |
| `retry` | 2 | 列表/网页签到的网络错误重试（指数退避）；4xx 业务错误和客户端签到固定不重试 |

## 环境变量

| 变量 | 作用 |
|---|---|
| `TIEBA_CONFIG` | 配置文件路径，低于 `--config` |
| `TIEBA_PANEL_PASSWORD` | 面板密码；`config.json` 的 `panel.password` 优先，两者都没有才生成随机密码 |

## 面板

```bash
python3 panel.py --config config.json [--host 127.0.0.1] [--port 8848]
```

首次启动未设密码时生成随机密码写进 `config.json` 并打印。默认只监听 127.0.0.1。
