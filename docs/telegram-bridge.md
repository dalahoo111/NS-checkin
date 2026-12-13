# Telegram 桥使用说明

桥运行在面板进程内，复用面板里某个账号的登录 Cookie（在面板重新登录后自动用上新 Cookie）。同一时间只服务一个 NodeSeek 账号。

## 1. 准备 bot

1. 在 [@BotFather](https://t.me/BotFather) 用 `/newbot` 新建一个**专用** bot。不要复用已配了 Webhook 或被别的程序轮询的 bot：桥用 `getUpdates` 长轮询，同一个 bot 只能有一个轮询者。
2. 打开 BotFather **小程序**（在 Telegram 搜索 `botfather`，点结果上的 *Open*）→ My bots → 你的 bot → Bot Settings → Threads Settings → 打开 **Threaded Mode**。`/mybots` 文字菜单里没有这个开关。
3. 给 bot 发一条 `/start`。
4. 查到你自己的 Telegram 数字 user id（例如问 [@userinfobot](https://t.me/userinfobot)）。

如果没开 Threaded Mode，桥会退回到在主对话里推送，回私信时需要对转发过来的消息点「回复」。

好友话题名是「用户名 (LV x xxx天)」：等级和注册天数取自对方的公开资料（`/api/account/getInfo/<uid>`），
每个话题最多每天刷新一次，避免频繁请求；取不到资料时话题名只显示用户名，下次刷新再补上。
对方尚未通读你的消息时，话题名前会加 👀。

## 2. 准备 NodeImage Key（可选）

从 Telegram 发图片到 NodeSeek 时，图片会先上传到 [NodeImage](https://www.nodeimage.com) 图床再以 Markdown 发出，需要 API Key（在 NodeImage 个人设置里获取）。不配也能用，只是不能从 TG 往 NS 发图。

## 3. 启用

密钥从 stdin 传入，不出现在命令行和进程列表里：

```bash
cd /opt/nscheckin
printf 'NS_DM_BOT_TOKEN=%s\nNODEIMAGE_API_KEY=%s\n' "$BOT_TOKEN" "$NODEIMAGE_KEY" \
  | sudo -u nscheckin env NS_PANEL_DATA=/opt/nscheckin/data ./venv/bin/python tools/bridge_setup.py \
      --account <面板里的账号ID> --my-uid <该账号的 NS uid> --owner <你的 TG user id> --interval 30
sudo systemctl restart nscheckin
```

- `--account`：面板里的账号 ID，用 `tools/bridge_setup.py --list` 查看
- `--my-uid`：该 NodeSeek 账号的 uid，即个人主页 `/space/<uid>` 里的数字
- `--interval`：私信轮询间隔（秒，最小 15，建议 30 以上）；提及、回复和 RSS 每两轮查一次

停用：`tools/bridge_setup.py --disable` 后重启服务。

## 4. 命令

在和 bot 的任意话题里发：

| 命令 | 作用 |
|---|---|
| `/help` | 帮助 |
| `/status` | 运行状态 |
| `/to <uid> [内容]` | 主动和某人开对话（建话题，可直接带上第一条消息） |
| `/kw` · `/kw add <规则>` · `/kw del <序号>` | 关键词监控规则。空格 = 且，`\|` = 或，`-词` = 排除，例：`/kw add 香港\|HK 便宜 -测试` |
| `/block add\|del <词>` | 屏蔽词（命中就不推） |
| `/board add\|del <版块>` | 只看某些版块，如 `trade` / `交易`；为空表示全部 |
| `/rss on\|off` | 开关关键词监控 |
| `/lucky <抽奖链接>` · `/lucky` · `/lucky del <序号>` | 订阅抽奖 / 列表 / 删除 |
| `/pause` · `/resume` | 暂停 / 恢复（暂停期间不拉取也不发送） |
| `/silent on\|off` | 推送静音 |
| `/topics` | 列出话题 |
| `/close` | 在某个话题里发，删除该话题 |

消息发出成功时会给你的消息加一个 👍 表情。

## 5. 用到的 NodeSeek 接口

全部用账号 Cookie 请求，不需要打码。配了自建浏览器服务（见 README「打码服务」）时，这些请求由真浏览器代发；否则用 curl_cffi 模拟浏览器 TLS 指纹：

| 接口 | 用途 |
|---|---|
| `GET /api/notification/message/list` | 会话列表（每个会话只给最后一条，**不会**改变已读状态） |
| `GET /api/notification/message/with/{uid}` | 与某人的完整会话 |
| `POST /api/notification/message/send` `{receiverUid, content, markdown}` | 发私信 |
| `GET /api/notification/at-me/list` · `reply-to-me/list` | 提及 / 回复 |
| `GET /post-{id}-{page}` | 帖子页 HTML，用于取标题、正文、引用和楼层内容（每页 10 楼） |
| `GET https://rss.nodeseek.com/` | 新帖 RSS |
| `GET /api/content/floor-data` + drand 公开随机数 | 计算抽奖结果 |

Cookie 过期时 NodeSeek 会对这些接口返回 Cloudflare 挑战页（403），看起来像被封，其实到面板重新登录即可恢复。

### 回复、提及里的图片和表情

推送回复、提及、关注动态时，先发文字，再把这一楼的图片和表情逐张发出。每条最多 6 张，多出的会注明数量，请点链接查看。文字里表情的位置记为 `[表情]`，图片记为 `[图片]`。被引用的那段话里的图不会重复发送。

外站图床的图片直接下载。表情放在 NodeSeek 主站的 `/static/` 下，普通请求会被 Cloudflare 拦截，所以要经自建浏览器服务的 `/fetch`（`binary: true`）去取，取到后缓存在数据目录的 `ns-static/` 里，每个表情只取一次。没配浏览器服务时，表情会以链接的形式发出。

### 正文取不到时

正文取不到时（帖子页还没有这一楼、抓取失败或本轮额度用完），这一条不推送，下一轮再试。等满 30 分钟仍然取不到，才只推标题，并注明原因。

## 6. 数据

桥的状态全部存在面板的 SQLite 里：`dm_map`（TG 消息 → NS 用户）、`br_topics`（话题映射）、`br_read`（等待对方已读）、`br_lucky`（抽奖订阅），以及 `settings` 表中 `dm_*` / `br_*` 开头的键。Bot Token 与 NodeImage Key 加密存储。
