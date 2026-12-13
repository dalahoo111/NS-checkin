# nscheckin

自托管的 **NodeSeek 多账号签到面板**，内置 **NodeSeek ↔ Telegram 双向桥**：私信、提及、回复、系统通知、关键词新帖、抽奖结果，全部按话题分窗口推到 Telegram，在 Telegram 里直接回私信（支持图片）。

所有逻辑跑在你自己的服务器上，不需要开着浏览器，也不经过任何第三方中转。

> 非 NodeSeek 官方项目。请遵守 NodeSeek 社区规则，合理设置轮询间隔，风险自担。

---

## 功能

### 签到面板

| 能力 | 说明 |
|---|---|
| 多账号 | 数量不限，每个账号独立配置 |
| 签到模式 | 固定签到（`random=false`）/ 运气签到（`random=true`），每个账号可选 |
| 三种登录方式 | 账号密码 / 邮箱验证码 / 短信验证，Cookie 只作为登录结果保存 |
| 自动续期 | 账号密码方式在 Cookie 失效时可自动重新登录（需配置打码服务） |
| 二次验证 | 上游要求 2FA 或邮箱验证码时当场弹出输入窗口，只有上游明确要求时才弹 |
| 幂等签到 | 签到前后都以积分流水为准判断是否已签；签到请求只发一次，结果不明时回查流水，不会重复提交 |
| 排程 | 每天固定时刻，或在指定时间窗口内随机时刻；错过可补跑，另有巡检兜底 |
| 通知 | 每个账号可配自己的 Telegram Bot，可只在失败时通知 |
| 面板 | 单口令登录 + CSRF，日间 / 夜间 / 跟随系统主题，移动端适配 |
| 安全 | 密码、Cookie、Bot Token 用 Fernet 字段级加密入库，页面和接口只返回「是否已配置」 |

### Telegram 桥

在 BotFather 给 bot 开启 Threaded Mode 后，所有内容在你和 bot 的私聊里按**话题**分开：

| 话题 | 内容 |
|---|---|
| 每个好友一个 | NS 私信实时转发（文字 + 图片）。话题名为「用户名 (LV x xxx天)」，等级和注册天数取自对方公开资料、每天自动刷新。在话题里直接发文字或图片就是回给对方；话题名带 👀 表示对方还没读，读了自动去掉 |
| 📢 系统 | NS 系统通知；关注的用户发新帖时附帖子标题和正文摘要 |
| 📣 提及 / 💬 回复 | 谁、哪个帖子、第几楼、引用的原文、对方的回复正文 |
| 🔎 监控 | 基于 RSS 的新帖关键词监控（且 / 或 / 排除、屏蔽词、限定版块） |
| 🎁 抽奖 | 订阅抽奖链接，开奖后用与官方抽奖页相同的 drand 算法算出你是否中奖 |
| ⚙️ 设置 | 命令入口 |

可靠性设计：

- 只处理 bot 主人本人的私聊消息，其他人发给 bot 的内容一律忽略。
- 发私信是变更操作：只发一次、不换指纹重试；结果不明会如实提示，不自动重发。
- 推送失败时游标不前进，下一轮重推，不丢消息；首次启用只建基线，不补发历史。
- 登录失效时只告警一次，恢复后通知一次，不刷屏。

命令和配置见 [docs/telegram-bridge.md](docs/telegram-bridge.md)。

---

## 快速开始

需要 Debian / Ubuntu、Python 3.11+，以及一个用于 HTTPS 反代的域名。

```bash
git clone https://github.com/dalahoo111/NS-checkin.git
cd NS-checkin
sudo bash deploy/install.sh        # 装到 /opt/nscheckin，创建 systemd 服务 nscheckin，并打印初始面板口令
```

然后参考 [`deploy/nginx.conf.example`](deploy/nginx.conf.example) 配好 HTTPS 反代（面板只监听 `127.0.0.1:8791`，会话 Cookie 为 Secure，必须走 HTTPS）。

打开面板 → 添加账号 → 选择登录方式并登录 → 选签到模式 → 「立即签到」验证一次。

本地开发：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q                  # 全部离线，不访问 NodeSeek
NS_PANEL_DATA=./data python -m nscheckin
```

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NS_PANEL_DATA` | `./data` | 数据目录，含 `nscheckin.db` 与 `master.key`（**务必备份 `master.key`**，丢了就解不开库里的密文） |
| `NS_PANEL_HOST` | `127.0.0.1` | 监听地址 |
| `NS_PANEL_PORT` | `8791` | 监听端口 |

### 打码服务

只有「账号密码」和「邮箱验证码」登录需要过 Cloudflare Turnstile；短信登录和日常签到不需要。面板设置里可选：

- `none`：不配打码，账号密码登录和 Cookie 自动续期不可用
- `yescaptcha`：YesCaptcha 托管服务（付费密钥）
- `cloudfreed`：自建 CloudFreed 服务
- `browser`：自建浏览器服务（推荐）。本仓库**不包含**这个服务，需要自己实现，接口约定见下文。

#### 自建浏览器服务的接口约定

两个接口都要带请求头 `X-Auth-Token`：

| 接口 | 请求体 | 返回 | 用途 |
|---|---|---|---|
| `POST {base}/solve` | `{"siteurl": ...}` | `{"ok": true, "token": ...}` | 登录时取 Turnstile token |
| `POST {base}/fetch` | `{"url", "method", "headers", "body", "cookie", "binary"}` | `{"ok": true, "status", "text", "account_challenged", "b64", "content_type"}` | 代发主站请求 |

配了 `browser` 之后，发往 `www.nodeseek.com` 的请求（签到、积分流水查询、Telegram 桥）都交给 `/fetch`，由真浏览器发出。原因是 NodeSeek 的 Cloudflare 会间歇性给机房 IP 弹验证：真浏览器能自己过，curl_cffi 过不去，转交给它的 `cf_clearance` 也不被认（TLS 指纹对不上）。没配 `browser` 时退回 curl_cffi。登录接口和 RSS 仍走 curl_cffi。

`/fetch` 的约定：

- `cookie` 是账号 Cookie。服务应先匿名打开首页过验证，再把 Cookie 注入一个独立的浏览器上下文，然后在页面里用 `fetch(..., {credentials: 'include'})` 发请求。
- 匿名也过不了验证时，返回 `ok: false`，`error` 里写明「安全验证页」，面板会判为服务器 IP 被风控。匿名能过、带账号过不了时，返回 `account_challenged: true`，面板会按 Cookie 失效处理。
- `binary: true` 用于取图片（表情）：响应不是 `text/html` 时，`text` 是 base64，并且 `b64: true`。

---

## 项目结构

```
nscheckin/
├── nscheckin/              # 应用包
│   ├── __main__.py         # 入口：python -m nscheckin
│   ├── core.py             # NodeSeek 接口：签到、登录、积分流水解析
│   ├── service.py          # 业务编排：签到、续期、登录流程、通知
│   ├── scheduler.py        # APScheduler 排程
│   ├── panel.py            # Flask 面板与 API
│   ├── store.py            # SQLite + Fernet 字段加密
│   ├── solvers.py          # 打码服务适配
│   ├── notify.py           # 签到结果 Telegram 通知
│   ├── bridge.py           # NodeSeek ↔ Telegram 桥
│   ├── templates/  static/ # 前端
├── tools/
│   ├── set_password.py     # 重置面板口令
│   └── bridge_setup.py     # 配置 / 停用 Telegram 桥
├── deploy/                 # install.sh、systemd 单元、nginx 示例
├── docs/                   # 桥使用说明、UI 设计说明
└── tests/                  # 147 项离线测试
```

---

## 致谢

Telegram 桥的功能设计与 NodeSeek 接口用法，参考了浏览器扩展 **[NodeSeeker](https://github.com/NodeSeekers/NodeSeeker)**（[NodeSeek 介绍帖](https://www.nodeseek.com/post-1053925-1)），它又基于 zhu0823 的 **[NodeSeek Helper](https://www.nodeseek.com/post-810553-1)**。感谢两位作者的创作与分享。

本项目用 Python 在服务端重新实现了其中 Telegram 相关的功能（私信双向收发、话题分组、已读状态、提及/回复、关键词监控、抽奖结果），没有复制它的源代码；扩展里依赖浏览器页面的功能（用户标签、自动翻页、编辑器增强等）不在本项目范围内。如果你更习惯在浏览器里使用，推荐直接装原扩展。

## 许可

[MIT](LICENSE)
