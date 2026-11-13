# tieba-sign

贴吧自动签到，一个挂在服务器上跑的脚本。

只做签到。不做灌水、点赞、封禁、删帖——那些不是"签个到"该干的事。

- 零依赖：Python 3.7+ 标准库，不需要数据库、不需要 Web 服务器（面板也是可选的）
- 严格节流：吧间 3–8s、每 10 吧 8–20s、账号间 20–45s，失败再退避
- 错误分得清：已签 / 签得太快 / 封禁 / 服务端瞬时错误 / 无法判定，各有各的处理
- 每日幂等：`state.json` 记录当天签过的吧，重跑 cron 不会重复打接口
- 协议有出处：`client_fid` 协议来自官方 9.0 客户端的反编译实证，不是猜的
- 可选面板：一个页面管账号、看今天签成什么样

## 快速开始

```bash
cp config.example.json config.json
chmod 600 config.json          # 里面有 BDUSS，等同于登录态

# 填 accounts[].cookie，形如：
#   BDUSS=xxxx; STOKEN=xxxx

python3 sign.py --check        # 只校验配置，不联网
python3 sign.py --dry-run      # 拉列表但不提交
python3 sign.py                # 正式签到
```

`state.json` 和 `last_run.json` 会自动生成，不用手建。

## 面板（可选）

```bash
python3 panel.py --config config.json          # 默认 http://127.0.0.1:8848
python3 panel.py --config config.json --host 0.0.0.0 --port 8848
```

首次启动如果没有设密码，会生成一个随机密码写进 `config.json` 的 `panel.password` 并打印出来。也可以用环境变量 `TIEBA_PANEL_PASSWORD`。

面板能做的：看今天每个账号签了多少吧、成功/失败/经验、失败明细、运行日志，手动触发一次签到，增删改账号（直接写回 `config.json`）。

默认只监听 `127.0.0.1`。要远程访问，请自己套一层反向代理 + HTTPS，或者走 WireGuard/Tailscale——面板的认证只有一个密码，不适合直接暴露在公网。

## 部署

`deploy/` 里有 systemd 单元和 cron 示例：

```bash
sudo cp deploy/tieba-sign.service deploy/tieba-sign.timer /etc/systemd/system/
sudo systemctl enable --now tieba-sign.timer
```

`sign.py` 的退出码可以直接给告警用：`0` 全部成功、`1` 有吧失败或凭证失效、`2` 配置错误、`3` 已有实例在跑。

## 配置要点

| 字段 | 默认 | 说明 |
|---|---|---|
| `protocol` | `client` | `client_fid`（官方 9.0 口径，推荐）、`client`、`web` |
| `list_source` | `mo` | `mo` 走移动端 JSON 列表（一次请求拿列表+tbs+is_sign），`web` 走网页翻页 |
| `retry_transient` | `2` | 服务端瞬时错误（`300004`）的退避重试次数 |
| `max_fail_abort` | `3` | 连续失败多少个吧就中止该账号，防风控放大；`0` 关闭 |
| `utc_offset_hours` | `8` | 服务器不是东八区时用来对"今天" |
| `list_source` | `mo` | `mo`/`web`，或 `like`（客户端接口，配 `like_page_size` 调小单页） |

`pace` 段控制所有间隔，都有默认值，一般不用动。

## 两个坑（踩过才知道）

**tbs 有两套，不通用。** 列表接口 `/mo/q/newmoindex` 返回的 tbs 不能用来签到，会得到 `errno=320022`；签到必须用 `/dc/common/tbs`（或登录接口）拿的那一套。本项目按场景分开取。

**`error_code=0` 不等于签到成功。** 要看 `user_info.sign_bonus_point` 有没有经验；经验为 0 可能是限流。另外 `340011`（签得太快）和 `160002` 都是"已经签上了"，`300004`（加载数据失败）是服务端瞬时错误，重试通常能过。

如果出口会让大响应中途截断（某些云机/代理），把 `list_source` 设成 `like`、`like_page_size` 调到 10–20：单页响应小到能完整回来。代码遇到截断会记一次诊断并跳过重试，不再对同一处断点连打三次。

协议细节见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

## 和 Tieba-Cloud-Sign 的区别

[Tieba-Cloud-Sign](https://github.com/MoeNetwork/Tieba-Cloud-Sign) 是 PHP + MySQL 的多用户 Web 平台，带插件生态。它解决的是"很多人、每个账号都要签到、还要有界面管"。

这个项目解决的是"一台机器、几个账号、cron 跑完就完事"。没有数据库，没有多用户注册，面板是可选的附属品，删掉 `panel.py` 和 `panel/` 照样跑。

如果你要的是平台，用那个；如果你只是想把签到塞进 crontab，这个更省事。

## 免责

仅用于自己账号的自动化签到。请自行控制频率，账号风险自负。
