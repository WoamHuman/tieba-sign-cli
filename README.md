# tieba-sign

一个用 Python 3.7+ 标准库写的贴吧签到脚本，带可选 Web 面板（未做打磨，实际上本人觉得纯cli挂服务器上就完事）。

每天处理两种奖励。逐吧签到走客户端 `/c/c/forum/sign`，带 `tiebaclient!!!` 签名，每个吧加多少经验由服务端返回（`sign_bonus_point`，客户端口径一般是 6 或 8）。H5 任务中心的「页面签到」走 `/mo/q/usergrowth/commitUGTaskInfo`，基础 5 成长值，有额外连签加成，最高 15。吧的经验与账号成长值是分别计算。

## 怎么跑起来

```bash
git clone https://github.com/WoamHuman/tieba-sign-cli.git
cd tieba-sign-cli
cp config.example.json config.json
chmod 600 config.json

# 先编辑 config.json，填入 accounts[].cookie
python3 sign.py --check     # 校验配置，不联网
python3 sign.py --dry-run   # 拉关注列表，不提交签到
python3 sign.py             # 逐吧签到和 H5 任务都跑
```

第一次建议三步都走一遍。`--dry-run` 不写当日状态。只跑一条线时，用 `--h5-only` 或 `--no-h5`。`state.json`、`h5_state.json` 和 `last_run.json` 会自动生成。

### 如何取 Cookie

登录贴吧后按 F12，打开 Network 并刷新，点一个 `tieba.baidu.com` 请求，在 Request Headers 里复制整条 `Cookie`，粘进 `cookie` 字段。

逐吧签到必须有 `BDUSS`，`STOKEN` 可省。H5 必须有 `CUID`，要复制手机 WebView 登录态的完整 Cookie；缺了它，`--check` 会提醒，逐吧签到仍可继续。

## H5 这部分有点绕

一次任务要按顺序打三个接口：

1. `GET http://tieba.baidu.com/dc/common/tbs` 取 tbs。这里必须用 http，https 会 301，跳转时 Cookie 丢了，拿回的是 `is_login=0`。
2. `GET https://tieba.baidu.com/mo/q/usergrowth/showUserGrowth?client_type=2&client_version=12.74.7.0` 查 `page_sign`。`status` 为 1 是未签，2 是已签。
3. `POST https://tieba.baidu.com/mo/q/usergrowth/commitUGTaskInfo`，表单带 `tbs`、`act_type=page_sign`、`client_type=2` 和 Cookie 里的 `cuid`。这个请求没有签名。

提交返回 `no:0` 也不能直接收工。脚本等 2 秒再查，`status == 2` 才算成功，commit 本身不重试。

响应经过某些代理会被截断。请求带 gzip；JSON 仍不完整时，用正则从已收到的文本里取 `status` 和成长值。当天成功会写进 `h5_state.json`，重复运行不再提交，失败留给下次重试。

字段细节见 [docs/H5.md](docs/H5.md)。大多数签到脚本只做逐吧，这里把 H5 也做了。同类实现还有 [`lumina37/aiotieba`](https://github.com/lumina37/aiotieba)、[`BANKA2017/tbsign_go`](https://github.com/BANKA2017/tbsign_go) 和 [`BaWuZhuShou/AioTieba4DotNet`](https://github.com/BaWuZhuShou/AioTieba4DotNet)，可以对照着看。

## 配置常改的几项

- `accounts[]` 填账号名、开关和 Cookie，名字别重复。
- `protocol` 默认 `client`，也可选 `client_fid` 或网页备用 `web`。
- `list_source` 默认 `auto`，列表取不到时会换接口。
- `exclude_forums` 写不请求的吧名，排除后不计失败。
- `utc_offset_hours` 默认 8，用来算状态文件里的「今天」。
- `pace` 控制间隔。默认吧间等 3 到 8 秒，每 10 个吧再歇 8 到 20 秒；吧多的时候一轮确实要跑一阵。
- `notify.webhook` 填接收 JSON POST 的地址，留空不通知。

其余配置和参数见 [docs/CLI.md](docs/CLI.md)。

## Web 面板

```bash
python3 panel.py
```

默认监听 `127.0.0.1:8848`。首次启动没配密码时，会生成随机密码，写进 `panel.password` 并打印。面板能看结果和日志，也能改账号、手动签到。

别直接暴露公网。远程使用走 VPN，或者自己接带 HTTPS 的反向代理。

## 每天自动跑

`deploy/` 里有 systemd 和 cron 示例。systemd 可以这样装：

```bash
sudo cp deploy/tieba-sign.service deploy/tieba-sign.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tieba-sign.timer
```

unit 里的目录默认是 `/opt/tieba-sign-server`，路径不同就先改。cron 写法见 `deploy/cron.example`。

每日命令也可换成 `python3 run_daily.py`。它会把封禁、黑名单或未实名的吧写进 `exclude_forums`，再重跑一次；第一轮已签的吧按 state 跳过。

退出码：`0` 正常，`1` 有失败或结果未确认，`2` 配置错误，`3` 已有实例在跑。

## 测试和目录

```bash
python3 -m unittest discover -s tests -v
```

108 项测试都用本地 mock server，不联网，也不用真实 Cookie。

```text
sign.py               主入口
run_daily.py          每日包装器
panel.py              面板
config.example.json   配置模板
tieba_sign/           功能实现
docs/                 接口和命令文档
tests/                离线测试
deploy/               定时任务示例
```

## 使用注意

`BDUSS` 泄漏后别人能登录你的账号，按密码对待。`config.json` 不要提交进 git，Cookie 也不要贴进 issue 或聊天记录。脚本绕不过验证码，碰到了只能人工处理。把请求频率调得太高可能触发风控，本人已经尽量减慢签到速度并加随机抖动了，但是不敢保证账号安全。
