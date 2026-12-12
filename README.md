# tieba-sign

贴吧自动签到：零依赖 Python CLI + 可选 Web 面板。

每天做两件事，奖励互不相干：

- **逐吧签到** —— 关注的每个吧 +8 经验（客户端 `/c/c/forum/sign`，`tiebaclient!!!` 签名）
- **H5 每日任务** —— 任务中心的「页面签到」每天 **+5 成长值**（`/mo/q/usergrowth/commitUGTaskInfo`）

社区里绝大多数签到脚本只做逐吧签到。这个项目把 H5 成长值任务也接进来了，接口参数、必须用 http 取 tbs、CUID 依赖、提交后复核这些坑都写在 [docs/H5.md](docs/H5.md) 里。同类实现可参考 [`aiotieba`](https://github.com/lumina37/aiotieba)（Python 库）、[`tbsign_go`](https://github.com/BANKA2017/tbsign_go)（Go）。

只做签到。不灌水、不点赞、不封禁、不删帖。

## 特点

- **零依赖**：Python 3.7+ 标准库，没有 `asyncio`、没有编译扩展、不需要数据库。面板也是可选的。
- **慢是特性**：单线程串行，吧间 3–8 秒随机抖动，每 10 个吧长休 8–20 秒，账号间 20–45 秒，失败再退避。没有连接池，`Connection: close`。
- **错误分得清**：已签 / 签得太快 / 封禁 / 服务端瞬时错误 / 无法判定，各有各的处理，不做"非零即失败"的粗暴判断。
- **每日幂等**：`state.json` + `h5_state.json` 按天记录，cron 重跑不会重复打接口。
- **凭证失效快速熔断**：列表返回未登录、跳 passport、`user have no real name` 时立即中止该账号，不发后续请求。
- **可告警的退出码**：`0` 正常 / `1` 有失败 / `2` 配置错误 / `3` 已有实例在跑。

## 快速开始

```bash
git clone https://github.com/WoamHuman/tieba-sign-cli.git
cd tieba-sign-cli
cp config.example.json config.json
chmod 600 config.json          # 里面是登录态，等同密码

# 填 accounts[].cookie，形如：
#   BDUSS=xxxx; STOKEN=xxxx; CUID=BACxxxx|0

python3 sign.py --check        # 只校验配置格式，不联网
python3 sign.py --dry-run      # 拉列表、打印要签的吧，不提交
python3 sign.py                # 正式跑：逐吧签到 + H5 每日任务
```

`state.json`、`h5_state.json`、`last_run.json` 会自动生成，不用手建。

### Cookie 怎么取

1. 浏览器登录 `https://tieba.baidu.com`
2. F12 → Network → 刷新 → 点任一 `tieba.baidu.com` 请求
3. Request Headers → 复制整条 `Cookie`
4. 粘进 `config.json`

逐吧签到只需要 `BDUSS`（`STOKEN` 可选）；**H5 任务必须带 `CUID`**，所以要用手机 WebView 登录态复制完整 Cookie。`--check` 会提示缺 CUID。

## H5 每日任务

贴吧 H5 任务中心有个「页面签到」，每天一次 +5 成长值，和逐吧经验是两条完全独立的奖励线。

接口三连：

| 步骤 | 请求 | 说明 |
|---|---|---|
| 取 tbs | `GET http://tieba.baidu.com/dc/common/tbs` | **必须 http 直连**，https 会 301 并丢 Cookie，返回 `is_login=0` |
| 查状态 | `GET https://tieba.baidu.com/mo/q/usergrowth/showUserGrowth?client_type=2&client_version=12.74.7.0` | 在 `data.tab_list[].task_type_list[].task_list[]` 里找 `act_type == "page_sign"`，`status` 1=未签 2=已签 |
| 提交 | `POST https://tieba.baidu.com/mo/q/usergrowth/commitUGTaskInfo` | form：`tbs`、`act_type=page_sign`、`client_type=2`、`cuid`。**无签名** |

几个实战要点：

- 提交后**不信返回的 `no:0`**，等 2 秒重新查 `status == 2` 才算成功；`commit` 用 `retries=0`，非幂等操作不重试。
- 响应体较大，出口代理容易中途截断。客户端请求 gzip，JSON 解析失败时退回正则从半截文本里抠 `status` / `growth_info.value`。
- 同一天同一账号只提交一次（`h5_state.json` 按 `utc_offset_hours` 算"今天"）。
- H5 失败不影响逐吧签到：异常在内部捕获，结果记进报告和 `last_run.json` 的 `h5` 字段。

命令行：`--h5-only` 只做 H5，`--no-h5` 只逐吧签到。

更多细节（字段结构、容错解析、CUID 格式）见 [docs/H5.md](docs/H5.md)。

## 配置

常用项（完整参考见 [docs/CLI.md](docs/CLI.md)）：

| 键 | 默认 | 说明 |
|---|---|---|
| `accounts[]` | — | `{name, enabled, cookie}`，串行执行，`name` 唯一 |
| `protocol` | `client` | `client`=客户端签名 / `client_fid`=官方 9.0 口径 / `web`=网页无签名备用 |
| `list_source` | `auto` | `auto`=移动端→分段→网页逐级回退；`like` / `mobile` / `web` 可强制 |
| `exclude_forums` | `[]` | 排除名单，不发请求、不计失败；`run_daily.py` 会把硬失败的吧自动加进来 |
| `utc_offset_hours` | `8` | state 的「今天」按此偏移，服务器跑 UTC 时保持 8 |
| `pace.*` | 见示例 | 所有间隔都是秒级随机抖动，默认偏保守 |
| `notify.webhook` | 空 | 任意收 JSON POST 的地址（Server酱 / 钉钉 / 飞书 / 企微） |

## 面板（可选）

```bash
python3 panel.py --config config.json                        # 127.0.0.1:8848
python3 panel.py --config config.json --host 0.0.0.0 --port 8848
```

首次启动若未设密码，会生成随机密码写进 `config.json` 的 `panel.password` 并打印。也可以设环境变量 `TIEBA_PANEL_PASSWORD`。

面板能看今天每个账号签了多少吧、成功/失败/经验/成长值、失败明细、运行日志，手动触发签到，增删改账号（写回 `config.json`）。默认只监听 `127.0.0.1`——只有一个密码的认证不适合直接暴露公网，远程访问请套反向代理 + HTTPS 或走 WireGuard / Tailscale。

## 部署

`deploy/` 里有 systemd 单元和 cron 示例：

```bash
sudo cp deploy/tieba-sign.service deploy/tieba-sign.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tieba-sign.timer
systemctl list-timers tieba-sign.timer
```

timer 用 `OnCalendar=*-*-* 08:00:00` + `RandomizedDelaySec=900`，避免固定时刻撞车。

`run_daily.py` 是带自愈的包装器：跑完若发现吧被封禁/黑名单/未实名（`340006` / `340008` / `160004` / `1990055`），自动写进 `exclude_forums` 再重跑一次（只重跑一次，已签的吧由 state 跳过）。

退出码：`0` 正常；`1` 有失败（凭证失效 / 列表失败 / 空列表 / 单个账号异常 / 任意吧漏签）；`2` 配置错误；`3` 已有实例在运行（`flock` 锁）。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

108 项本地测试（含 H5 11 项），起内网 mock server，不联网、不用真实 Cookie。覆盖签名逐请求复算、脱敏、每日幂等与状态损坏、列表严格/宽松解析、串行签到、失败中止、已签三变体、空响应、未判定重放、H5 的 CUID 缺失/已签跳过/提交后复核/`h5_state` 幂等。

## 目录

```
sign.py                  主入口
run_daily.py             带自愈的每日包装器
panel.py                 可选 Web 面板
config.example.json      配置模板
tieba_sign/
  cookies.py             Cookie 解析 + 请求头
  http_client.py         urllib 客户端（重试/退避/gzip）
  proto.py               客户端协议：签名、错误码分类、tbs 解析
  signer.py              列表解析、抖动、签到、幂等、通知
  h5.py                  H5 每日任务（page_sign）
  logger.py              脱敏日志
docs/
  H5.md                  H5 成长值接口细节
  CLI.md                 全量配置与命令参考
  PROTOCOL.md            客户端协议（9.0 dex 反编译）
tests/                   108 项回归测试
deploy/                  systemd / cron
```

## 声明

`BDUSS` / `STOKEN` 等同明文密码，`config.json` 保持 600、不要进 git、不要贴日志。工具无法绕过验证码：遇到就停。频率调太快、多进程并行、频繁 `--once` 都会加重风控，后果自负，只建议签自己的账号。

MIT License。
