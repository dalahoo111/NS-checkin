"""NodeSeek <-> Telegram 桥（2026-11-27，移植 NodeSeeker 扩展的 TG 侧全部功能到服务端）。

跑在签到面板进程里，复用面板存的账号 Cookie（面板重新登录后自动用上新 Cookie）。
bot 需在 BotFather 开 Threaded Mode：所有内容按「话题」分窗口推送到 owner 私聊。

话题：
- 每个 NS 好友一个私信话题（名字 + 论坛等级 + 注册天数，如「名字 (LV 5 169天)」，每天刷新一次）。
  在话题里直接发文字/图片 = 回给他。
  对方未读时话题名带 👀，读了自动去掉。
- 📢 系统：NS 系统通知（关注的用户发新帖会附帖子标题和正文摘要、投喂、点赞等）。
- 📣 提及 / 💬 回复：at-me / reply-to-me，附帖子标题、引用和回复正文。
- 🔎 监控：RSS 新帖关键词监控（/kw /block /board /rss 管理）。
- 🎁 抽奖：/lucky <抽奖链接> 订阅，开奖后用与官方相同的 drand 算法算出是否中奖。
- ⚙️ 设置：命令入口（/help）。

语义与安全：
- 只认 owner 本人私聊；其他人发给 bot 的一律忽略。
- 发私信是变更操作：只发一次、不换指纹重试；结果不明如实回报，绝不自动重发。
- NS→TG 推送失败时游标/已读集合不前进，下轮重推，不丢消息；首次启用只建基线，不补历史。
- 先推进 TG offset 再处理：宁可漏处理一条，也不重复发私信。
- 登录失效连续 ALERT_AFTER 次告警一次，恢复后报恢复；不刷屏。

配置（settings 表，tools/dm_bridge_setup.py 写入）：dm_enabled / dm_account_id / dm_my_uid /
dm_owner_chat_id / dm_interval，密钥 dm_bot_token、dm_nodeimage_key（Fernet 加密）。
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

import requests

from . import core
from .store import Store, now_str

log = logging.getLogger("nscheckin.dmbridge")

NSB = "https://www.nodeseek.com"
NS = NSB + "/api/notification/"
TGAPI = "https://api.telegram.org/bot{token}/{method}"
TGFILE = "https://api.telegram.org/file/bot{token}/{path}"
RSS_URL = "https://rss.nodeseek.com/"
NODEIMAGE_UPLOAD = "https://api.nodeimage.com/api/upload"
DRAND = "https://api.drand.sh/8990e7a9aaed2ffed73dbd7092123d6f289930540d7651336225dc172e51b2ce/public/{round}"

ALERT_AFTER = 3
CF_BLOCK = "__cf_block__"      # ns_request 的哨兵：本机 IP 被 NodeSeek 的 Cloudflare 安全验证拦截
CF_BACKOFF = 300               # IP 被风控（浏览器匿名也过不了验证）时 5 分钟探测一次
ACTIVITY_PERIOD = 60           # 提及/回复/RSS 约 60 秒查一次
POST_BUDGET = 3                # 每轮最多抓几个帖子页
POST_TTL = 600                 # 同一帖子页 10 分钟内复用（仅当缓存里确有所需楼层时）
POST_REFRESH_MIN = 60          # 缓存页缺目标楼层时，距上次抓取至少隔这么久才重抓
ACT_DEFER_MAX = 1800           # 提及/回复的正文取不到时最多等 30 分钟，超时才退回只推标题
MAX_TG_TEXT = 3500
TG_POLL_TIMEOUT = 50
NS_STALE_MIN = 600             # /healthz：NS 侧超过这么久（且 ≥5 个轮询周期）没成功过一轮就判 down
TG_STALE = 300                 # /healthz：TG getUpdates 超过这么久没成功返回就判 down（长轮询 50s 一次）
MAX_FILE = 20 * 1024 * 1024
MAX_ACT_PHOTOS = 6             # 回复/提及/关注动态每条最多附几张图（表情也算），多的只给链接
NS_STATIC = NSB + "/static/"   # 主站静态资源（表情等）：普通请求会被 Cloudflare 拦，走浏览器并落本地缓存
SEEN_LIMIT = 500
UNREAD = "👀 "
PEER_INFO_TTL = 6 * 3600       # 好友等级/注册时间（getInfo）内存缓存
DM_NAME_REFRESH = 86400        # 每个私信话题名（天数会变）最多一天刷新一次
DM_NAME_PER_CYCLE = 1          # 每轮最多刷新几个话题名，避免集中请求 getInfo
KIND_TOPICS = {
    "system": ("📢 系统", 16766590),
    "at": ("📣 提及", 16478047),
    "reply": ("💬 回复", 13338331),
    "rss": ("🔎 监控", 9367192),
    "lucky": ("🎁 抽奖", 16749490),
    "settings": ("⚙️ 设置", 7322096),
}
DM_COLOR = 7322096
BOARDS = {
    "daily": "日常", "tech": "技术", "info": "情报", "review": "测评", "trade": "交易",
    "carpool": "拼车", "promotion": "推广", "life": "生活", "dev": "Dev", "photo-share": "贴图",
    "expose": "曝光", "sandbox": "沙盒", "meaningless": "无意义",
}
IMG_MD = re.compile(r"!\[[^\]]*\]\((https?://[^\s)]+)\)")
IMG_BARE = re.compile(r"https?://cdn\.nodeimage\.com/i/[A-Za-z0-9_-]+\.(?:png|jpe?g|webp|gif)")

HELP = (
    "<b>NodeSeek 桥</b>\n"
    "• 私信：每个好友一个话题，在话题里直接发文字或图片就是回他；👀 = 对方还没读\n"
    "• <code>/to uid [内容]</code> 主动给某人开对话\n"
    "• <code>/kw</code> 看监控规则；<code>/kw add 香港|HK 便宜 -测试</code>（空格=且，|=或，-=排除）；<code>/kw del 序号</code>\n"
    "• <code>/block add|del 词</code> 屏蔽词；<code>/board add|del tech</code> 只看某些版块；<code>/rss on|off</code>\n"
    "• <code>/lucky 抽奖链接</code> 订阅开奖结果；<code>/lucky</code> 列表；<code>/lucky del 序号</code>\n"
    "• <code>/status</code> 状态；<code>/pause</code> <code>/resume</code> 暂停/恢复；<code>/silent on|off</code> 静音推送\n"
    "• <code>/topics</code> 列出话题；在某个话题里发 <code>/close</code> 删除该话题"
)


# ================================================================ 传输层（测试可替换）
def ns_request(method: str, url: str, cookie: str, body: dict | None = None,
               accept: str = "application/json") -> tuple[int | None, Any]:
    if not url.startswith("http"):
        url = NS + url
    headers = {"Accept": accept, "Referer": NSB + "/notification"}
    if cookie:
        headers["Cookie"] = cookie
    if method == "POST":
        headers.update({"Content-Type": "application/json", "Origin": NSB})
    # 主站请求由 core._request 交给常驻浏览器代发（验证由浏览器自己过）；不换指纹重试。
    resp, _ver, err = core._request(method, url, headers=headers, json_data=body, allow_fingerprint_retry=False)
    if resp is None:
        # 浏览器匿名都过不了验证 = 服务器 IP 被风控；其它是网络/浏览器故障，结果不明
        return (403, CF_BLOCK) if core.ip_blocked() else (None, err)
    if "json" not in accept:
        return resp.status, resp.text
    try:
        return resp.status, resp.json()
    except Exception:
        return resp.status, None


def ns_bytes(url: str, cookie: str) -> bytes:
    """主站二进制资源（表情图片）：由常驻浏览器代取，复用桥所用账号的上下文。"""
    return core.browser_get_bytes(url, cookie)


def is_cf_block(text: str) -> bool:
    t = (text or "")[:4000].lower()
    return ("security check" in t or "just a moment" in t or "cf-chl" in t or "__cf$cv$params" in t)


def tg_request(token: str, method: str, payload: dict, timeout: int = 20, files: dict | None = None) -> dict:
    url = TGAPI.format(token=token, method=method)
    if files:
        data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in payload.items()}
        r = requests.post(url, data=data, files=files, timeout=timeout)
    else:
        r = requests.post(url, json=payload, timeout=timeout)
    return r.json()


def http_get(url: str, timeout: int = 30) -> bytes:
    with requests.get(url, timeout=timeout, stream=True, headers={"User-Agent": "Mozilla/5.0"}) as r:
        r.raise_for_status()
        buf = b""
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) > MAX_FILE:
                raise ValueError("文件超过 20MB")
        return buf


def nodeimage_upload(key: str, name: str, data: bytes, mime: str) -> str:
    r = requests.post(NODEIMAGE_UPLOAD, headers={"X-API-Key": key, "Accept": "application/json"},
                      files={"image": (name, data, mime)}, timeout=60)
    d = r.json()
    url = ((d.get("links") or {}).get("direct") if isinstance(d, dict) else None)
    if not (r.ok and d.get("success") and url):
        raise RuntimeError(f"NodeImage HTTP {r.status_code} {str(d.get('message') if isinstance(d, dict) else '')[:100]}")
    return url


# ================================================================ HTML 解析（stdlib）
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BLOCK = {"p", "div", "li", "br", "pre", "h1", "h2", "h3", "h4", "tr", "blockquote", "ul", "ol"}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict, parent: "_Node | None") -> None:
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    def cls(self) -> list[str]:
        return (self.attrs.get("class") or "").split()


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {}, None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = _Node(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(n)
        if tag not in _VOID:
            self.cur = n

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(_Node(tag, {k: (v or "") for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        x = self.cur
        while x is not self.root and x.tag != tag:
            x = x.parent
        if x is not self.root:
            self.cur = x.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def _walk(n: _Node):
    for c in n.children:
        if isinstance(c, _Node):
            yield c
            yield from _walk(c)


def _text(n: _Node, skip: frozenset = frozenset()) -> str:
    out: list[str] = []

    def rec(x: _Node) -> None:
        for c in x.children:
            if isinstance(c, str):
                out.append(c)
            elif c.tag in skip or c.tag in ("script", "style"):
                continue
            elif c.tag == "img":
                out.append("[表情]" if "sticker" in c.cls() else "[图片]")
            else:
                if c.tag in _BLOCK:
                    out.append("\n")
                rec(c)
                if c.tag in _BLOCK:
                    out.append("\n")

    rec(n)
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in "".join(out).splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _images(n: _Node, skip: frozenset = frozenset()) -> list[str]:
    """按出现顺序收集图片（正文配图与表情）的绝对地址；skip 里的子树（如引用块）不收。"""
    out: list[str] = []

    def rec(x: _Node) -> None:
        for c in x.children:
            if isinstance(c, str) or c.tag in skip or c.tag in ("script", "style"):
                continue
            if c.tag == "img":
                src = (c.attrs.get("src") or c.attrs.get("data-src") or "").strip()
                url = urllib.parse.urljoin(NSB + "/", src) if src and not src.startswith("data:") else ""
                if url.startswith(("https://", "http://")) and url not in out:
                    out.append(url)
            else:
                rec(c)

    rec(n)
    return out


def parse_post(page: str) -> dict[str, Any]:
    t = _Tree()
    t.feed(page or "")
    t.close()
    nodes = list(_walk(t.root))
    title = ""
    for n in nodes:
        if "post-title-link" in n.cls():
            title = _text(n)
            break
    if not title:
        for n in nodes:
            if n.tag == "h1" and n.parent is not None and "post-title" in n.parent.cls():
                title = _text(n)
                break
    body, body_images, comments = "", [], {}
    for n in nodes:
        if n.tag != "li" or "content-item" not in n.cls():
            continue
        art = next((x for x in _walk(n) if x.tag == "article" and "post-content" in x.cls()), None)
        if art is None:
            continue
        quotes = []
        for b in _walk(art):
            if b.tag != "blockquote":
                continue
            p, nested = b.parent, False
            while p is not None and p is not art:
                if p.tag == "blockquote":
                    nested = True
                    break
                p = p.parent
            if not nested:
                quotes.append(_text(b))
        item = {"quote": "\n".join(q for q in quotes if q), "reply": _text(art, frozenset({"blockquote"})),
                "images": _images(art, frozenset({"blockquote"}))}
        if n.attrs.get("id") == "0":
            body = _text(art)
            body_images = _images(art)
        cid = n.attrs.get("data-comment-id")
        if cid:
            comments[cid] = item
    return {"title": title, "body": body, "body_images": body_images, "comments": comments}


# ================================================================ RSS
def _xml_text(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", s or "")
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s)))
    return re.sub(r"\s+", " ", s).strip()


def parse_rss(xml: str) -> list[dict[str, Any]]:
    posts = []
    for m in re.finditer(r"<item\b[^>]*>([\s\S]*?)</item>", xml or "", re.I):
        it = m.group(1)

        def tag(name: str) -> str:
            mm = re.search(rf"<{name}\b[^>]*>([\s\S]*?)</{name}>", it, re.I)
            return _xml_text(mm.group(1)) if mm else ""

        link = tag("link")
        pid = re.search(r"post-(\d+)", link) or re.search(r"post-(\d+)", tag("guid"))
        if not pid:
            continue
        cats = [_xml_text(c) for c in re.findall(r"<category\b[^>]*>([\s\S]*?)</category>", it, re.I)]
        posts.append({"id": pid.group(1), "title": tag("title"), "link": link or f"{NSB}/post-{pid.group(1)}-1",
                      "categories": [c for c in cats if c], "desc": tag("description")[:300]})
    return posts


def board_slug(name: str) -> str:
    v = (name or "").strip()
    if v.lower() in BOARDS:
        return v.lower()
    for slug, cn in BOARDS.items():
        if v == cn or v.lower() == cn.lower():
            return slug
    return ""


def parse_rule(spec: str) -> dict[str, list]:
    groups, exclude = [], []
    for tok in spec.split():
        if tok.startswith("-") and len(tok) > 1:
            exclude.append(tok[1:])
        else:
            g = [t for t in tok.split("|") if t]
            if g:
                groups.append(g)
    return {"groups": groups, "exclude": exclude}


def rule_str(rule: dict) -> str:
    return " ".join(["|".join(g) for g in rule.get("groups", [])] + ["-" + e for e in rule.get("exclude", [])])


def match_rss(post: dict, rules: list[dict], blocked: list[str], boards: list[str]) -> list[str]:
    text = f"{post['title']} {' '.join(post['categories'])}".lower()
    if any(b and b.lower() in text for b in blocked):
        return []
    if boards:
        slugs = {board_slug(c) for c in post["categories"]}
        if not slugs & set(boards):
            return []
    hit: list[str] = []
    for r in rules:
        if any(e.lower() in text for e in r.get("exclude", [])):
            continue
        checks = [[t for t in g if t.lower() in text] for g in r.get("groups", [])]
        if checks and all(checks):
            for c in checks:
                for t in c:
                    if t not in hit:
                        hit.append(t)
    return hit


# ================================================================ 抽奖（与 NodeSeek 官方/扩展同算法）
_M = 0xFFFFFFFF


def _imul(a: int, b: int) -> int:
    return (a * b) & _M


def cyrb128(s: str) -> list[int]:
    h1, h2, h3, h4 = 1779033703, 3144134277, 1013904242, 2773480762
    units = s.encode("utf-16-le")
    for i in range(0, len(units), 2):
        k = units[i] | (units[i + 1] << 8)  # 与 JS charCodeAt 一致：按 UTF-16 码元
        h1 = h2 ^ _imul(h1 ^ k, 597399067)
        h2 = h3 ^ _imul(h2 ^ k, 2869860233)
        h3 = h4 ^ _imul(h3 ^ k, 951274213)
        h4 = h1 ^ _imul(h4 ^ k, 2716044179)
    h1 = _imul(h3 ^ (h1 >> 18), 597399067)
    h2 = _imul(h4 ^ (h2 >> 22), 2869860233)
    h3 = _imul(h1 ^ (h3 >> 17), 951274213)
    h4 = _imul(h2 ^ (h4 >> 19), 2716044179)
    return [(h1 ^ h2 ^ h3 ^ h4) & _M, (h2 ^ h1) & _M, (h3 ^ h1) & _M, (h4 ^ h1) & _M]


def sfc32(a: int, b: int, c: int, d: int) -> Callable[[], float]:
    st = [a & _M, b & _M, c & _M, d & _M]

    def nxt() -> float:
        a, b, c, d = st
        t = (a + b) & _M
        a = b ^ (b >> 9)
        b = (c + (c << 3)) & _M
        c = ((c << 21) | (c >> 11)) & _M
        d = (d + 1) & _M
        t = (t + d) & _M
        c = (c + t) & _M
        st[:] = [a, b, c, d]
        return t / 4294967296

    return nxt


def lucky_order(randomness: str, length: int) -> list[int]:
    rnd = sfc32(*cyrb128(randomness))
    vals = [(rnd(), i) for i in range(length)]
    return [i for _, i in sorted(vals, key=lambda x: x[0])]


def lucky_rows(info: dict, floors: list[dict], order: list[int]) -> list[dict]:
    rows = [dict(r) for r in floors]
    seen: set = set()
    for i, r in enumerate(rows):
        if i < info["start"]:
            r["dup"] = False
            continue
        mid = r.get("member_id")
        r["dup"] = mid in seen
        seen.add(mid)
    out, avail = [], 0
    for idx in order:
        if avail >= info["count"]:
            break
        if idx >= len(rows):
            continue
        r = rows[idx]
        if int(r.get("floor_id") or 0) < info["start"]:
            r["available"] = False
            continue
        if r["dup"] and info["dedupe"]:
            r["available"] = False
        else:
            r["available"] = True
            avail += 1
        out.append(r)
    out.sort(key=lambda r: int(r.get("floor_id") or 0))
    while out and not out[-1]["available"]:
        out.pop()
    rank = 0
    for r in out:
        if r["available"]:
            rank += 1
            r["number"] = rank
    return out


def parse_lucky_url(url: str) -> dict | None:
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url.strip()).query)
    except Exception:
        return None
    g = lambda k: (q.get(k) or [""])[0]
    try:
        post, t, count = int(g("post")), int(g("time")), int(g("count"))
    except ValueError:
        return None
    if post <= 0 or t <= 0 or count <= 0:
        return None
    start = int(g("start")) if g("start").isdigit() else 1
    # 扩展语义：无 URL 或 duplicate=false 时去重；未带参数视为去重
    return {"post": post, "time": t, "count": count, "start": start, "dedupe": g("duplicate") in ("false", "")}


def split_images(content: str) -> tuple[str, list[str]]:
    urls = IMG_MD.findall(content)
    text = IMG_MD.sub("", content)
    urls += IMG_BARE.findall(text)
    text = IMG_BARE.sub("", text)
    out: list[str] = []
    for u in urls:
        if u not in out:
            out.append(u)
    return text.strip(), out


def system_category(text: str) -> str:
    if "关注的用户" in text:
        return "👤 关注动态"
    if "投喂" in text:
        return "🍗 投喂"
    if "点赞" in text:
        return "👍 点赞"
    return "🔔 系统通知"


# ================================================================ 桥
class Bridge:
    def __init__(
        self,
        store: Store,
        *,
        ns: Callable[..., tuple[int | None, Any]] = ns_request,
        tg: Callable[..., dict] = tg_request,
        fetch: Callable[[str], bytes] = http_get,
        upload: Callable[..., str] = nodeimage_upload,
        clock: Callable[[], float] = time.time,
        nsfetch: Callable[[str, str], bytes] = ns_bytes,
    ) -> None:
        self.store, self.ns, self.tg, self.fetch, self.upload, self.clock = store, ns, tg, fetch, upload, clock
        self.nsfetch = nsfetch
        self.static_dir = Path(store.db_path).parent / "ns-static"
        self.account_id = int(store.get("dm_account_id") or 0)
        self.owner = str(store.get("dm_owner_chat_id") or "").strip()
        self.token = store.get_secret("dm_bot_token")
        self.nodeimage_key = store.get_secret("dm_nodeimage_key")
        self.interval = max(15, int(store.get("dm_interval") or 30))
        self.my_uid = int(store.get("dm_my_uid") or 0)
        self.fail_count, self.alerted, self.cycle_n = 0, False, 0
        self.cf_blocked = False
        self.act_every = max(1, round(ACTIVITY_PERIOD / self.interval))
        self.post_budget = POST_BUDGET
        self._post_cache: dict = {}
        self.peer_info: dict[int, tuple[float, dict]] = {}
        self.last_ok = ""
        self.started_at = clock()
        self.last_ok_ts = 0.0          # NS 侧最近一次成功的时间戳（给 /healthz 用）
        self.last_tg_ok_ts = 0.0       # TG getUpdates 最近一次成功返回
        self.stop = threading.Event()
        self.lock = threading.RLock()
        with store._db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS dm_map(tg_msg_id INTEGER PRIMARY KEY, ns_uid INTEGER NOT NULL, "
                         "ns_name TEXT, created_at TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS br_topics(kind TEXT NOT NULL, ns_uid INTEGER NOT NULL DEFAULT 0, "
                         "thread_id INTEGER NOT NULL, name TEXT, PRIMARY KEY(kind, ns_uid))")
            conn.execute("CREATE TABLE IF NOT EXISTS br_read(ns_msg_id INTEGER PRIMARY KEY, ns_uid INTEGER NOT NULL, "
                         "thread_id INTEGER, created_at REAL)")
            conn.execute("CREATE TABLE IF NOT EXISTS br_lucky(id TEXT PRIMARY KEY, url TEXT, title TEXT, "
                         "draw_at INTEGER, status TEXT, result TEXT, created_at TEXT)")

    # ------------------------------------------------------------ 配置/状态
    @staticmethod
    def configured(store: Store) -> bool:
        return (store.get("dm_enabled") == "1" and bool(store.get("dm_account_id"))
                and bool(store.get("dm_owner_chat_id")) and bool(store.get("dm_my_uid"))
                and bool(store.get_secret("dm_bot_token")))

    def _cookie(self) -> str:
        return self.store.account_secrets(self.account_id).get("cookie", "")

    def _jget(self, key: str, default: Any) -> Any:
        raw = self.store.get(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    def _jset(self, key: str, val: Any) -> None:
        self.store.set(key, json.dumps(val, ensure_ascii=False))

    @property
    def paused(self) -> bool:
        return self.store.get("dm_paused") == "1"

    @property
    def silent(self) -> bool:
        return self.store.get("dm_silent") == "1"

    # ------------------------------------------------------------ TG 原语
    def _call(self, method: str, payload: dict, files: dict | None = None, timeout: int = 30) -> dict:
        try:
            data = self.tg(self.token, method, payload, timeout=timeout, files=files)
        except Exception as exc:
            log.warning("TG %s 异常：%s", method, type(exc).__name__)
            return {"ok": False, "description": type(exc).__name__}
        if not isinstance(data, dict):
            return {"ok": False, "description": "bad response"}
        if not data.get("ok"):
            log.warning("TG %s 失败：%s", method, str(data.get("description"))[:200])
        return data

    @staticmethod
    def _thread_gone(data: dict) -> bool:
        d = str(data.get("description") or "").lower()
        return "thread not found" in d or "topic_deleted" in d or "topic_id_invalid" in d

    def _send(self, text: str, thread: int | None = None, reply_to: int | None = None) -> dict:
        p: dict[str, Any] = {"chat_id": self.owner, "text": text[:4000], "parse_mode": "HTML",
                             "disable_web_page_preview": True}
        if thread:
            p["message_thread_id"] = thread
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if self.silent:
            p["disable_notification"] = True
        return self._call("sendMessage", p)

    def say(self, text: str, *, reply_to: int | None = None, thread: int | None = None) -> int | None:
        d = self._send(text, thread, reply_to)
        if not d.get("ok") and thread and self._thread_gone(d):
            d = self._send(text, None, None)
        return int(d["result"]["message_id"]) if d.get("ok") else None

    def _image_bytes(self, url: str) -> bytes:
        """外站图床直接下载；主站静态资源（表情）走浏览器，并按 URL 落本地缓存——表情是固定一套，取一次就够。"""
        if not url.startswith(NSB + "/"):
            return self.fetch(url)
        if not url.startswith(NS_STATIC):
            return self.nsfetch(url, self._cookie())
        path = urllib.parse.urlparse(url).path
        name = hashlib.sha1(url.encode()).hexdigest()[:20] + (os.path.splitext(path)[1][:6] or ".img")
        cached = self.static_dir / name
        try:
            return cached.read_bytes()
        except OSError:
            pass
        blob = self.nsfetch(url, self._cookie())
        if not blob or len(blob) > MAX_FILE:
            raise ValueError("empty or too large")
        try:
            self.static_dir.mkdir(mode=0o700, exist_ok=True)
            tmp = cached.with_suffix(cached.suffix + ".tmp")
            tmp.write_bytes(blob)
            tmp.replace(cached)
        except OSError as exc:
            log.warning("表情缓存写入失败：%s", type(exc).__name__)
        return blob

    def _photo(self, url: str, thread: int | None) -> dict:
        try:
            blob = self._image_bytes(url)
        except Exception as exc:
            return {"ok": False, "description": f"download {type(exc).__name__}"}
        p: dict[str, Any] = {"chat_id": self.owner}
        if thread:
            p["message_thread_id"] = thread
        if self.silent:
            p["disable_notification"] = True
        return self._call("sendPhoto", p, files={"photo": ("image", blob)}, timeout=60)

    def _react(self, mid: int, emoji: str = "👍") -> bool:
        d = self._call("setMessageReaction", {"chat_id": self.owner, "message_id": mid,
                                              "reaction": [{"type": "emoji", "emoji": emoji}]})
        return bool(d.get("ok"))

    # ------------------------------------------------------------ 话题
    def _topic_row(self, kind: str, uid: int = 0):
        with self.store._db() as conn:
            return conn.execute("SELECT thread_id, name FROM br_topics WHERE kind=? AND ns_uid=?", (kind, uid)).fetchone()

    def _topic_by_thread(self, thread: int):
        with self.store._db() as conn:
            row = conn.execute("SELECT kind, ns_uid, name FROM br_topics WHERE thread_id=?", (thread,)).fetchone()
        return (row["kind"], int(row["ns_uid"]), row["name"] or "") if row else None

    def _forget_topic(self, kind: str, uid: int = 0) -> None:
        with self.store._db() as conn:
            conn.execute("DELETE FROM br_topics WHERE kind=? AND ns_uid=?", (kind, uid))

    def topic(self, kind: str, uid: int = 0, name: str = "") -> int | None:
        with self.lock:
            row = self._topic_row(kind, uid)
            if row:
                return int(row["thread_id"])
            if kind == "dm":
                tname, color = self._dm_name(uid, name), DM_COLOR
            else:
                tname, color = KIND_TOPICS[kind]
            d = self._call("createForumTopic", {"chat_id": self.owner, "name": tname, "icon_color": color})
            if not d.get("ok"):
                return None
            tid = int(d["result"]["message_thread_id"])
            with self.store._db() as conn:
                conn.execute("INSERT OR REPLACE INTO br_topics(kind, ns_uid, thread_id, name) VALUES(?,?,?,?)",
                             (kind, uid, tid, tname))
            log.info("新建话题 kind=%s uid=%d thread=%d", kind, uid, tid)
            return tid

    def _rename(self, thread: int, name: str) -> None:
        self._call("editForumTopic", {"chat_id": self.owner, "message_thread_id": thread, "name": name[:128]})

    # ------------------------------------------------------------ 私信话题名：名字 (LV x xxx天)
    def _peer_info(self, uid: int) -> dict | None:
        """getInfo 取 {name, rank, created}（created=注册时刻 epoch 秒）；失败返回 None，不抛。"""
        hit = self.peer_info.get(uid)
        if hit and self.clock() - hit[0] < PEER_INFO_TTL:
            return hit[1]
        st, d = self.ns("GET", f"{NSB}/api/account/getInfo/{uid}", self._cookie())
        det = (d or {}).get("detail") if isinstance(d, dict) else None
        if st != 200 or not isinstance(det, dict):
            return None
        info: dict = {"name": str(det.get("member_name") or "")}
        try:
            info["rank"] = int(det["rank"])
        except (KeyError, TypeError, ValueError):
            pass
        ca = str(det.get("created_at") or "")
        if ca:
            try:
                info["created"] = datetime.fromisoformat(ca.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        self.peer_info[uid] = (self.clock(), info)
        return info

    def _dm_name(self, uid: int, name: str = "") -> str:
        """好友话题名（不含 👀）。取不到等级/注册时间时只用名字，之后的刷新会补上。"""
        info = self._peer_info(uid) or {}
        base = name or info.get("name") or str(uid)
        parts = []
        if "rank" in info:
            parts.append(f"LV {info['rank']}")
        if "created" in info:
            parts.append(f"{max(0, int((self.clock() - info['created']) // 86400))}天")
        tail = f" ({' '.join(parts)})" if parts else ""
        return base[:120 - len(tail)] + tail

    def _unread(self, uid: int) -> bool:
        with self.store._db() as conn:
            return conn.execute("SELECT 1 FROM br_read WHERE ns_uid=? LIMIT 1", (uid,)).fetchone() is not None

    def refresh_dm_names(self) -> int:
        """把私信话题名刷新成「名字 (LV x xxx天)」：从没刷新过的优先，每个最多一天一次，每轮最多 DM_NAME_PER_CYCLE 个。"""
        done = self._jget("br_dm_name_at", {})
        with self.store._db() as conn:
            rows = conn.execute("SELECT ns_uid, thread_id, name FROM br_topics WHERE kind='dm'").fetchall()
        now = self.clock()
        last = lambda r: float(done.get(str(r["ns_uid"]), 0))
        due = sorted((r for r in rows if now - last(r) >= DM_NAME_REFRESH), key=last)
        n = 0
        for r in due[:DM_NAME_PER_CYCLE]:
            uid, old = int(r["ns_uid"]), r["name"] or ""
            info = self._peer_info(uid)
            if info is None:
                continue                      # 本轮取不到，下轮再试，不记时间
            new = self._dm_name(uid, info.get("name") or "")
            if new != old:
                d = self._call("editForumTopic", {"chat_id": self.owner, "message_thread_id": int(r["thread_id"]),
                                                  "name": ((UNREAD if self._unread(uid) else "") + new)[:128]})
                ok = d.get("ok") or "NOT_MODIFIED" in str(d.get("description") or "")
                if not ok:
                    continue
                with self.store._db() as conn:
                    conn.execute("UPDATE br_topics SET name=? WHERE kind='dm' AND ns_uid=?", (new, uid))
                n += 1
            done[str(uid)] = now
            self._jset("br_dm_name_at", done)
        return n

    def deliver(self, kind: str, text: str, *, uid: int = 0, name: str = "", photos: list[str] | tuple = (),
                root_prefix: str = "") -> list[int] | None:
        """推到对应话题；话题被用户删了就重建一次；建不了话题则退回主对话。None = 失败（调用方别推进游标）。"""
        for attempt in range(2):
            thread = self.topic(kind, uid, name)
            prefix = "" if thread else root_prefix
            ids: list[int] = []
            if text or not photos:
                d = self._send(prefix + (text or "（空消息）"), thread)
                if not d.get("ok"):
                    if thread and self._thread_gone(d) and attempt == 0:
                        self._forget_topic(kind, uid)
                        continue
                    return None
                ids.append(int(d["result"]["message_id"]))
            elif prefix:
                d = self._send(prefix.rstrip(), thread)
                if d.get("ok"):
                    ids.append(int(d["result"]["message_id"]))
            retry = False
            for u in photos:
                d = self._photo(u, thread)
                if not d.get("ok"):
                    if thread and self._thread_gone(d) and attempt == 0 and not ids:
                        self._forget_topic(kind, uid)
                        retry = True
                        break
                    d = self._send(f"🖼 {html.escape(u)}", thread)
                if d.get("ok"):
                    ids.append(int(d["result"]["message_id"]))
            if retry:
                continue
            if photos and not ids:
                return None
            return ids
        return None

    # ------------------------------------------------------------ 映射
    def _remember(self, tg_msg_id: int, uid: int, name: str) -> None:
        with self.store._db() as conn:
            conn.execute("INSERT OR REPLACE INTO dm_map(tg_msg_id, ns_uid, ns_name, created_at) VALUES(?,?,?,?)",
                         (tg_msg_id, uid, name, now_str()))

    def _lookup(self, tg_msg_id: int) -> tuple[int, str] | None:
        with self.store._db() as conn:
            row = conn.execute("SELECT ns_uid, ns_name FROM dm_map WHERE tg_msg_id=?", (tg_msg_id,)).fetchone()
        return (int(row["ns_uid"]), row["ns_name"] or "") if row else None

    # ------------------------------------------------------------ 健康
    def _health(self, ok: bool, why: str = "") -> None:
        if ok:
            if self.alerted:
                self.say("✅ NodeSeek 桥已恢复")
            self.fail_count, self.alerted, self.cf_blocked, self.last_ok = 0, False, False, now_str()
            self.last_ok_ts = self.clock()
            return
        self.fail_count += 1
        log.warning("拉取失败（第 %d 次）：%s", self.fail_count, why)
        if self.fail_count >= ALERT_AFTER and not self.alerted:
            self.alerted = True
            self.say("⚠️ <b>NodeSeek 桥拉取失败</b>\n"
                     f"原因：{html.escape(why[:200])}\n"
                     "多半是登录失效：请到签到面板重新登录该账号，恢复后会自动续上。")

    def _cf_blocked(self, where: str) -> None:
        """浏览器匿名都过不了 NS 的 Cloudflare 验证（服务器 IP 被风控）：跟登录无关。
        连续 ALERT_AFTER 轮才告警，偶发一次静默；之后 5 分钟探测一次。"""
        self.fail_count += 1
        self.cf_blocked = True
        log.warning("%s 被 Cloudflare 风控（浏览器也过不了验证，第 %d 次）", where, self.fail_count)
        if self.fail_count >= ALERT_AFTER and not self.alerted:
            self.alerted = True
            self.say("⚠️ <b>NodeSeek 风控了服务器 IP</b>\n"
                     "浏览器连续几轮都过不了 Cloudflare 验证（与登录无关，<b>不用</b>重新登录）。\n"
                     "桥每 5 分钟探测一次，恢复后会自动通知你。")

    # ------------------------------------------------------------ 帖子
    def _post_page(self, post_id: int, page: int = 1, budgeted: bool = True,
                   need_cid: str | None = None) -> dict | None:
        """抓帖子页（带缓存与每轮额度）。

        need_cid：调用方要找的楼层 comment_id。缓存页只有在确实包含该楼层时才算命中——
        帖子页是会长楼的，比通知更早抓的缓存里不会有新楼层，按时间命中会把新回复的正文弄丢。
        缓存缺楼层时，距上次抓取不足 POST_REFRESH_MIN 就不重抓，直接返回旧页（调用方据此判定未取到）。
        """
        key = (post_id, page)
        hit = self._post_cache.get(key)
        if hit and self.clock() - hit[0] < POST_TTL:
            if need_cid is None or need_cid in hit[1].get("comments", {}):
                return hit[1]
            if self.clock() - hit[0] < POST_REFRESH_MIN:
                return hit[1]
        if budgeted:
            if self.post_budget <= 0:
                return None  # 本轮额度用完：只推列表信息，不抓正文
            self.post_budget -= 1
        st, text = self.ns("GET", f"{NSB}/post-{post_id}-{page}", self._cookie(), accept="text/html")
        if st != 200 or not isinstance(text, str) or "<html" not in text[:3000].lower():
            return None
        try:
            info = parse_post(text)
        except Exception:
            log.exception("解析帖子失败 post=%s", post_id)
            return None
        self._post_cache = {k: v for k, v in self._post_cache.items() if self.clock() - v[0] < POST_TTL}
        self._post_cache[key] = (self.clock(), info)
        return info

    # ------------------------------------------------------------ NS→TG 私信
    def poll_dm(self) -> int:
        cookie = self._cookie()
        if not cookie:
            self._health(False, "账号没有 Cookie")
            return 0
        status, data = self.ns("GET", "message/list", cookie)
        if data == CF_BLOCK:
            self._cf_blocked("message/list")
            return 0
        if status != 200 or not isinstance(data, dict) or data.get("success") is not True:
            self._health(False, f"message/list HTTP {status}")
            return 0
        convs = data.get("msgArray") or []
        raw_cursor = self.store.get("dm_cursor")
        if raw_cursor is None:
            base = max([int(c.get("max_id") or 0) for c in convs] or [0])
            self.store.set("dm_cursor", str(base))
            self._health(True)
            log.info("私信基线建立：cursor=%d my_uid=%s", base, self.my_uid)
            return 0
        cursor = int(raw_cursor)
        forwarded, new_cursor = 0, cursor
        for c in sorted(convs, key=lambda x: int(x.get("max_id") or 0)):
            if int(c.get("max_id") or 0) <= cursor:
                continue
            peer = int(c["receiver_id"]) if int(c["sender_id"]) == self.my_uid else int(c["sender_id"])
            st, conv = self.ns("GET", f"message/with/{peer}", cookie)
            if st != 200 or not isinstance(conv, dict) or conv.get("success") is not True:
                self._health(False, f"message/with HTTP {st}")
                self.store.set("dm_cursor", str(new_cursor))
                return forwarded
            name = str((conv.get("talkTo") or {}).get("member_name")
                       or (c.get("sender_name") if int(c["sender_id"]) == peer else c.get("receiver_name")) or peer)
            is_system = name == "系统通知"
            for m in sorted(conv.get("msgArray") or [], key=lambda m: int(m["id"])):
                mid = int(m["id"])
                if mid <= cursor:
                    continue
                if int(m["sender_id"]) == peer:
                    if not self._forward_dm(peer, name, m, is_system):
                        self.store.set("dm_cursor", str(new_cursor))
                        return forwarded
                    forwarded += 1
                new_cursor = max(new_cursor, mid)
            new_cursor = max(new_cursor, int(c.get("max_id") or 0))
        if new_cursor != cursor:
            self.store.set("dm_cursor", str(new_cursor))
        self._health(True)
        return forwarded

    def _forward_dm(self, peer: int, name: str, m: dict, is_system: bool) -> bool:
        text, imgs = split_images(str(m.get("content") or ""))
        if is_system:
            body = f"<b>{system_category(text)}</b>\n{html.escape(text)[:MAX_TG_TEXT]}"
            pm = re.search(r"/post-(\d+)", text)
            if "关注的用户" in text and pm:
                info = self._post_page(int(pm.group(1)))
                if info:
                    body += f"\n\n<b>{html.escape(info['title'][:200])}</b>"
                    if info["body"]:
                        body += f"\n<blockquote expandable>{html.escape(info['body'][:800])}</blockquote>"
                    extra = [u for u in info.get("body_images") or [] if u not in imgs]
                    body += self._more_images(len(extra))
                    imgs = imgs + extra[:MAX_ACT_PHOTOS]
            return self.deliver("system", body, photos=imgs) is not None
        body = html.escape(text)[:MAX_TG_TEXT]
        ids = self.deliver("dm", body, uid=peer, name=name, photos=imgs,
                           root_prefix=f"💬 <b>{html.escape(name)}</b> <code>{peer}</code>\n")
        if ids is None:
            return False
        for i in ids:
            self._remember(i, peer, name)
        return True

    # ------------------------------------------------------------ 已读状态 👀
    def _track_read(self, uid: int, content: str, thread: int | None) -> None:
        if not thread:
            return
        st, conv = self.ns("GET", f"message/with/{uid}", self._cookie())
        if st != 200 or not isinstance(conv, dict):
            return
        mine = [m for m in conv.get("msgArray") or []
                if int(m.get("sender_id") or 0) == self.my_uid and str(m.get("content") or "") == content]
        if not mine:
            return
        m = max(mine, key=lambda x: int(x["id"]))
        if int(m.get("viewed") or 0) == 1:
            return
        with self.store._db() as conn:
            conn.execute("INSERT OR REPLACE INTO br_read(ns_msg_id, ns_uid, thread_id, created_at) VALUES(?,?,?,?)",
                         (int(m["id"]), uid, thread, self.clock()))
        row = self._topic_row("dm", uid)
        if row:
            self._rename(thread, UNREAD + (row["name"] or ""))

    def poll_read(self) -> None:
        with self.store._db() as conn:
            rows = conn.execute("SELECT ns_msg_id, ns_uid, thread_id, created_at FROM br_read").fetchall()
        by_uid: dict[int, list] = {}
        for r in rows:
            by_uid.setdefault(int(r["ns_uid"]), []).append(r)
        cookie = self._cookie()
        for uid, items in by_uid.items():
            st, conv = self.ns("GET", f"message/with/{uid}", cookie)
            if st != 200 or not isinstance(conv, dict):
                continue
            msgs = {int(m["id"]): m for m in conv.get("msgArray") or []}
            done = []
            for r in items:
                m = msgs.get(int(r["ns_msg_id"]))
                if (m and int(m.get("viewed") or 0) == 1) or (not m and self.clock() - float(r["created_at"]) > 7 * 86400):
                    done.append(int(r["ns_msg_id"]))
            if not done:
                continue
            with self.store._db() as conn:
                conn.executemany("DELETE FROM br_read WHERE ns_msg_id=?", [(d,) for d in done])
            if len(done) == len(items):
                row = self._topic_row("dm", uid)
                if row:
                    self._rename(int(row["thread_id"]), row["name"] or "")

    # ------------------------------------------------------------ 提及 / 回复
    def poll_activity(self, kind: str) -> int:
        """提及/回复：按 id 顺序推送，必须带上楼层正文。

        正文取不到（额度用完 / 抓页失败 / 页里还没有这一楼）时不推、不记已读，本类停在这一条，
        下一轮再试；等满 ACT_DEFER_MAX 仍取不到，才推标题并注明原因。等待起点存库，重启不丢。
        """
        path = {"at": "at-me/list?page=1", "reply": "reply-to-me/list?page=1"}[kind]
        st, data = self.ns("GET", path, self._cookie())
        if st != 200 or not isinstance(data, dict) or not isinstance(data.get("data"), list):
            log.warning("%s 列表 HTTP %s", kind, st)
            return 0
        entries = data["data"]
        key = f"br_act_{kind}"
        pkey = f"br_act_{kind}_pending"
        seen = self._jget(key, None)
        if seen is None:
            self._jset(key, [int(e["id"]) for e in entries][:SEEN_LIMIT])
            return 0
        pending = {str(k): float(v) for k, v in (self._jget(pkey, {}) or {}).items()}
        seen_set, n = set(seen), 0
        for e in sorted(entries, key=lambda x: int(x["id"])):
            eid = int(e["id"])
            if eid in seen_set:
                continue
            if int(e.get("commenter_id") or 0) != self.my_uid:
                status, c = self._activity_comment(e)
                if status != "ok":
                    since = pending.setdefault(str(eid), self.clock())
                    if self.clock() - since < ACT_DEFER_MAX:
                        log.info("%s id=%s 正文暂未取到（%s），下轮重试", kind, eid, status)
                        break
                    log.warning("%s id=%s 等待 %ds 仍未取到正文（%s），只推标题", kind, eid, ACT_DEFER_MAX, status)
                photos = list((c or {}).get("images") or [])[:MAX_ACT_PHOTOS]
                if self.deliver(kind, self._format_activity(kind, e, c, status), photos=photos) is None:
                    break
                n += 1
            pending.pop(str(eid), None)
            seen.insert(0, eid)
            seen_set.add(eid)
            self._jset(key, seen[:SEEN_LIMIT])
        live = {str(int(e["id"])) for e in entries}
        pending = {k: v for k, v in pending.items() if k in live and int(k) not in seen_set}
        if pending != (self._jget(pkey, {}) or {}):
            self._jset(pkey, pending)
        return n

    @staticmethod
    def _activity_page(e: dict) -> int:
        floor = int(e.get("floor_id") or 0)
        return max(1, -(-floor // 10)) if floor > 0 else 1

    def _activity_comment(self, e: dict) -> tuple[str, dict | None]:
        """取通知对应楼层：ok=拿到；nopage=额度用完或抓页失败；missing=页面里没有这一楼。"""
        pid, cid = int(e.get("post_id") or 0), str(e.get("comment_id") or "")
        if not pid or not cid:
            return "missing", None
        info = self._post_page(pid, self._activity_page(e), need_cid=cid)
        if info is None:
            return "nopage", None
        c = info.get("comments", {}).get(cid)
        return ("ok", c) if c else ("missing", None)

    @staticmethod
    def _more_images(n: int) -> str:
        return f"\n<i>（还有 {n - MAX_ACT_PHOTOS} 张图没发，点链接查看）</i>" if n > MAX_ACT_PHOTOS else ""

    def _format_activity(self, kind: str, e: dict, c: dict | None, status: str = "ok") -> str:
        floor = int(e.get("floor_id") or 0)
        url = f"{NSB}/post-{e.get('post_id')}-{self._activity_page(e)}#{floor}"
        who = html.escape(str(e.get("commenter_name") or "NodeSeek 用户"))
        head = f"📣 <b>{who}</b> 提及了你" if kind == "at" else f"💬 <b>{who}</b> 回复了你"
        lines = [head, f'<a href="{html.escape(url)}">{html.escape(str(e.get("title") or "NodeSeek 帖子"))}</a> · {floor}楼']
        if c:
            if c["quote"]:
                lines.append(f"<blockquote>{html.escape(c['quote'][:500])}</blockquote>")
            if c["reply"]:
                lines.append(html.escape(c["reply"][:1500]))
            elif not c.get("images"):
                lines.append("<i>（这一楼没有文字内容）</i>")
            more = self._more_images(len(c.get("images") or []))
            if more:
                lines.append(more.strip())
        elif status == "missing":
            lines.append("<i>（帖子页里找不到这一楼，可能已被删除或隐藏，点链接查看）</i>")
        else:
            lines.append("<i>（正文一直没取到，点链接查看）</i>")
        return "\n".join(lines)

    # ------------------------------------------------------------ RSS 监控
    def poll_rss(self) -> int:
        rules = self._jget("br_rss_rules", [])
        if self.store.get("br_rss_enabled", "1") != "1" or not rules:
            return 0
        st, xml = self.ns("GET", RSS_URL, "", accept="application/rss+xml, application/xml, text/xml")
        if st != 200 or not isinstance(xml, str) or xml == CF_BLOCK:
            log.warning("RSS HTTP %s", st)
            return 0
        posts = parse_rss(xml)
        seen = self._jget("br_rss_seen", None)
        if seen is None:
            self._jset("br_rss_seen", [p["id"] for p in posts])
            return 0
        seen_set, n = set(seen), 0
        blocked, boards = self._jget("br_rss_block", []), self._jget("br_rss_boards", [])
        for p in reversed(posts):
            if p["id"] in seen_set:
                continue
            hit = match_rss(p, rules, blocked, boards)
            if hit:
                board = "、".join(BOARDS.get(board_slug(c), c) for c in p["categories"]) or "未标注"
                text = (f"🆕 <b>{html.escape(p['title'])}</b>\n版块：{html.escape(board)} · 命中：{html.escape('、'.join(hit))}\n"
                        + (f"<blockquote expandable>{html.escape(p['desc'])}</blockquote>\n" if p["desc"] else "")
                        + html.escape(p["link"]))
                if self.deliver("rss", text) is None:
                    break
                n += 1
            seen.insert(0, p["id"])
            seen_set.add(p["id"])
        self._jset("br_rss_seen", seen[:SEEN_LIMIT])
        return n

    # ------------------------------------------------------------ 抽奖
    def lucky_add(self, url: str) -> str:
        info = parse_lucky_url(url)
        if not info:
            return "链接不对：需要 NodeSeek 抽奖页链接（含 post、time、count 参数）"
        lid = f"{info['post']}:{info['time']}"
        page = self._post_page(info["post"], budgeted=False)
        title = (page or {}).get("title") or f"帖子 {info['post']}"
        with self.store._db() as conn:
            conn.execute("INSERT OR REPLACE INTO br_lucky(id, url, title, draw_at, status, result, created_at) "
                         "VALUES(?,?,?,?,?,?,?)", (lid, url.strip(), title, info["time"], "pending", "", now_str()))
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(info["time"] / 1000))
        return f"🎁 已订阅：{html.escape(title)}\n开奖时间：{when}，开奖后会在「抽奖」话题告诉你结果"

    def lucky_result(self, url: str) -> str:
        info = parse_lucky_url(url)
        st, fd = self.ns("GET", f"{NSB}/api/content/floor-data?postId={info['post']}&time={info['time']}", self._cookie())
        if st != 200 or not isinstance(fd, dict) or not fd.get("success") or not isinstance(fd.get("data"), list):
            raise RuntimeError(f"floor-data HTTP {st}")
        rnd = (info["time"] // 1000 - 1595431050) // 30
        randomness = json.loads(self.fetch(DRAND.format(round=rnd)))["randomness"]
        rows = lucky_rows(info, fd["data"], lucky_order(randomness, len(fd["data"])))
        me = next((r for r in rows if str(r.get("member_id")) == str(self.my_uid)), None)
        if me and me.get("available"):
            return f"🎉 中奖了！第 {me.get('floor_id')} 楼，排第 {me.get('number')}"
        joined = any(str(r.get("member_id")) == str(self.my_uid) for r in fd["data"])
        return "未中奖" if joined else "未中奖（没在楼层里找到你的回复）"

    def poll_lucky(self) -> int:
        now_ms = int(self.clock() * 1000)
        with self.store._db() as conn:
            rows = conn.execute("SELECT id, url, title, draw_at FROM br_lucky WHERE status='pending' AND draw_at<=?",
                                (now_ms - 60_000,)).fetchall()
        n = 0
        for r in rows:
            try:
                result = self.lucky_result(r["url"])
            except Exception as exc:
                log.warning("开奖计算失败 %s：%s", r["id"], exc)
                if now_ms - int(r["draw_at"]) < 2 * 86400_000:
                    continue
                result = f"❓ 两天内都没算出结果（{html.escape(str(exc)[:100])}），请到抽奖页自行查看"
            text = f"🎁 <b>{html.escape(r['title'] or '')}</b>\n{result}\n{html.escape(r['url'])}"
            if self.deliver("lucky", text) is None:
                continue
            with self.store._db() as conn:
                conn.execute("UPDATE br_lucky SET status='done', result=? WHERE id=?", (result, r["id"]))
            n += 1
        return n

    # ------------------------------------------------------------ TG→NS
    def _upload_tg_file(self, file_id: str, mime: str) -> str:
        d = self._call("getFile", {"file_id": file_id})
        path = (d.get("result") or {}).get("file_path")
        if not path:
            raise RuntimeError("getFile 失败")
        blob = self.fetch(TGFILE.format(token=self.token, path=path))
        ext = path.rsplit(".", 1)[-1] if "." in path else "jpg"
        return self.upload(self.nodeimage_key, f"tg.{ext}", blob, mime or "image/jpeg")

    def send_to_ns(self, uid: int, name: str, text: str, msg: dict, mid: int, thread: int | None) -> None:
        if self.paused:
            self.say("⏸ 桥已暂停，这条没有发出。发 /resume 恢复。", reply_to=mid, thread=thread)
            return
        content, markdown = text, False
        photo, mime = None, "image/jpeg"
        if msg.get("photo"):
            photo = max(msg["photo"], key=lambda p: int(p.get("file_size") or 0) or int(p.get("width") or 0))["file_id"]
        elif str((msg.get("document") or {}).get("mime_type") or "").startswith("image/"):
            photo, mime = msg["document"]["file_id"], msg["document"]["mime_type"]
        if photo:
            if not self.nodeimage_key:
                self.say("❌ 没配置 NodeImage Key，图片发不了", reply_to=mid, thread=thread)
                return
            try:
                url = self._upload_tg_file(photo, mime)
            except Exception as exc:
                self.say(f"❌ 图片上传图床失败：{html.escape(str(exc)[:150])}", reply_to=mid, thread=thread)
                return
            content, markdown = (text + "\n\n" if text else "") + f"![image]({url})", True
        if not content:
            self.say("这类消息暂不支持（只支持文字和图片）", reply_to=mid, thread=thread)
            return
        status, data = self.ns("POST", "message/send", self._cookie(),
                               {"receiverUid": uid, "content": content, "markdown": markdown})
        if status == 200 and isinstance(data, dict) and data.get("success") is True:
            log.info("TG→NS 已发送 uid=%d len=%d img=%s", uid, len(content), bool(photo))
            if not self._react(mid):
                self.say(f"✅ 已发给 {html.escape(name)}", reply_to=mid, thread=thread)
            try:
                self._track_read(uid, content, thread)
            except Exception:
                log.exception("已读跟踪失败")
        elif data == CF_BLOCK:
            self.say("❌ 没发出去：服务器 IP 正被 NodeSeek 风控拦截，等解封后再发", reply_to=mid, thread=thread)
        elif status is None:
            self.say("⚠️ 发送结果不明（网络异常），为防重复没有重试，请到 NS 网页确认。", reply_to=mid, thread=thread)
        else:
            why = data.get("message") if isinstance(data, dict) else None
            self.say(f"❌ 没发出去：HTTP {status} {html.escape(str(why or ''))[:200]}", reply_to=mid, thread=thread)

    def handle_update(self, upd: dict) -> None:
        msg = upd.get("message")
        if not isinstance(msg, dict):
            return
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        if chat.get("type") != "private" or str(chat.get("id")) != self.owner or str(sender.get("id")) != self.owner:
            return  # 只认本人
        mid = int(msg["message_id"])
        thread = int(msg["message_thread_id"]) if msg.get("message_thread_id") else None
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        if not text and not msg.get("photo") and not msg.get("document") and not msg.get("sticker"):
            return  # 话题创建/改名等服务消息
        if text.startswith("/"):
            self.command(text, mid, thread)
            return
        topic = self._topic_by_thread(thread) if thread else None
        target = None
        if topic and topic[0] == "dm":
            target = (topic[1], topic[2].split(" ", 1)[-1])
        if target is None:
            reply = msg.get("reply_to_message") or {}
            if reply.get("message_id"):
                target = self._lookup(int(reply["message_id"]))
        if not target:
            hint = ("这个话题只用来推送，不能直接回复。回私信请到对应好友的话题里发，或用 /to uid 内容"
                    if topic else "要回给谁？请到对应好友的话题里发，或用 /to uid 内容")
            self.say(hint, reply_to=mid, thread=thread)
            return
        self.send_to_ns(target[0], target[1], text, msg, mid, thread)

    def command(self, text: str, mid: int, thread: int | None) -> None:
        parts = text.split(maxsplit=2)
        cmd = parts[0].split("@")[0].lower()
        a1 = parts[1] if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""
        r = lambda s: self.say(s, reply_to=mid, thread=thread)
        if cmd in ("/start", "/help"):
            r(HELP)
        elif cmd == "/status":
            r(self.status_text())
        elif cmd in ("/pause", "/resume"):
            self.store.set("dm_paused", "1" if cmd == "/pause" else "0")
            r("⏸ 已暂停（不拉取、不发送）" if cmd == "/pause" else "▶️ 已恢复")
        elif cmd == "/silent":
            self.store.set("dm_silent", "1" if a1 == "on" else "0")
            r("🔕 推送改为静音" if a1 == "on" else "🔔 推送恢复提醒")
        elif cmd == "/to":
            self._cmd_to(a1, rest, mid, thread)
        elif cmd == "/kw":
            r(self._cmd_kw(a1, rest))
        elif cmd in ("/block", "/board"):
            r(self._cmd_list(cmd[1:], a1, rest))
        elif cmd == "/rss":
            if a1 in ("on", "off"):
                self.store.set("br_rss_enabled", "1" if a1 == "on" else "0")
            r(f"RSS 监控：{'开' if self.store.get('br_rss_enabled', '1') == '1' else '关'}")
        elif cmd == "/lucky":
            r(self._cmd_lucky(a1, rest))
        elif cmd == "/topics":
            with self.store._db() as conn:
                rows = conn.execute("SELECT kind, ns_uid, name FROM br_topics ORDER BY kind, name").fetchall()
            r("\n".join(f"• {html.escape(x['name'] or '')}" + (f" <code>{x['ns_uid']}</code>" if x["ns_uid"] else "")
                        for x in rows) or "还没有话题")
        elif cmd == "/close":
            t = self._topic_by_thread(thread) if thread else None
            if not t:
                r("在要删除的话题里发 /close")
                return
            self._forget_topic(t[0], t[1])
            self._call("deleteForumTopic", {"chat_id": self.owner, "message_thread_id": thread})
        else:
            r("未知命令，发 /help 看用法")

    def _cmd_to(self, a1: str, rest: str, mid: int, thread: int | None) -> None:
        if not a1.isdigit():
            self.say("用法：/to uid [内容]（uid 是对方主页地址 /space/ 后面的数字）", reply_to=mid, thread=thread)
            return
        uid = int(a1)
        st, d = self.ns("GET", f"{NSB}/api/account/getInfo/{uid}", self._cookie())
        det = (d or {}).get("detail") if isinstance(d, dict) else None
        if st != 200 or not isinstance(det, dict) or not det.get("member_name"):
            self.say(f"❌ 找不到用户 {uid}", reply_to=mid, thread=thread)
            return
        name = str(det["member_name"])
        tid = self.topic("dm", uid, name)
        if tid:
            self._send(f"开始和 <b>{html.escape(name)}</b> 对话，在这个话题里直接发消息就行。", tid)
        if rest:
            self.send_to_ns(uid, name, rest, {}, mid, thread)
        elif not tid:
            self.say("❌ 话题建不了", reply_to=mid, thread=thread)

    def _cmd_kw(self, a1: str, rest: str) -> str:
        rules = self._jget("br_rss_rules", [])
        if a1 == "add" and rest:
            rule = parse_rule(rest)
            if not rule["groups"]:
                return "规则里至少要有一个关键词"
            rules.append(rule)
            self._jset("br_rss_rules", rules)
        elif a1 == "del" and rest.isdigit() and 1 <= int(rest) <= len(rules):
            rules.pop(int(rest) - 1)
            self._jset("br_rss_rules", rules)
        elif a1:
            return "用法：/kw | /kw add 规则 | /kw del 序号"
        lines = [f"{i}. <code>{html.escape(rule_str(x))}</code>" for i, x in enumerate(rules, 1)]
        return "<b>监控规则</b>\n" + ("\n".join(lines) if lines else "（空，RSS 监控不工作）")

    def _cmd_list(self, what: str, a1: str, rest: str) -> str:
        key = "br_rss_block" if what == "block" else "br_rss_boards"
        items = self._jget(key, [])
        val = rest.strip()
        if what == "board" and val:
            val = board_slug(val)
            if not val:
                return "不认识这个版块，可用：" + "、".join(f"{k}({v})" for k, v in BOARDS.items())
        if a1 == "add" and val and val not in items:
            items.append(val)
        elif a1 == "del" and val in items:
            items.remove(val)
        elif a1 not in ("", "add", "del"):
            return f"用法：/{what} add|del 值"
        self._jset(key, items)
        title = "屏蔽词" if what == "block" else "只看版块（空 = 全部）"
        shown = [BOARDS.get(x, x) if what == "board" else x for x in items]
        return f"<b>{title}</b>\n" + (html.escape("、".join(shown)) or "（空）")

    def _cmd_lucky(self, a1: str, rest: str) -> str:
        if a1.startswith("http"):
            return self.lucky_add(a1)
        with self.store._db() as conn:
            rows = conn.execute("SELECT id, title, draw_at, status, result FROM br_lucky ORDER BY draw_at DESC LIMIT 20").fetchall()
        if a1 == "del" and rest.isdigit() and 1 <= int(rest) <= len(rows):
            with self.store._db() as conn:
                conn.execute("DELETE FROM br_lucky WHERE id=?", (rows[int(rest) - 1]["id"],))
            return "已删除"
        lines = []
        for i, x in enumerate(rows, 1):
            when = time.strftime("%m-%d %H:%M", time.localtime(int(x["draw_at"]) / 1000))
            lines.append(f"{i}. {html.escape(x['title'] or '')} · {when} · "
                         + ("待开奖" if x["status"] == "pending" else html.escape(x["result"] or "")))
        return "<b>抽奖订阅</b>\n" + ("\n".join(lines) or "（空）发 /lucky 抽奖链接 订阅")

    def status_text(self) -> str:
        with self.store._db() as conn:
            topics = conn.execute("SELECT count(*) FROM br_topics WHERE kind='dm'").fetchone()[0]
            unread = conn.execute("SELECT count(*) FROM br_read").fetchone()[0]
            lucky = conn.execute("SELECT count(*) FROM br_lucky WHERE status='pending'").fetchone()[0]
        return (f"<b>NodeSeek 桥</b>\n状态：{'⏸ 暂停' if self.paused else ('🚧 服务器 IP 被 NS 风控，5 分钟探测一次' if self.cf_blocked else ('⚠️ 拉取失败' if self.alerted else '✅ 运行中'))}"
                f"{' · 🔕 静音' if self.silent else ''}\n"
                f"账号 uid：<code>{self.my_uid}</code> · 每 {self.interval}s 拉一次\n"
                f"最近一次正常：{self.last_ok or '-'}\n私信话题 {topics} 个 · 等对方已读 {unread} 条\n"
                f"监控规则 {len(self._jget('br_rss_rules', []))} 条（RSS {'开' if self.store.get('br_rss_enabled', '1') == '1' else '关'}）"
                f" · 待开奖 {lucky} 个")

    def poll_tg(self) -> None:
        offset = int(self.store.get("dm_tg_offset") or 0)
        data = self.tg(self.token, "getUpdates",
                       {"offset": offset, "timeout": TG_POLL_TIMEOUT, "allowed_updates": ["message"]},
                       timeout=TG_POLL_TIMEOUT + 15)
        if not data.get("ok"):
            raise RuntimeError(f"getUpdates: {str(data.get('description'))[:200]}")
        self.last_tg_ok_ts = self.clock()
        for upd in data.get("result") or []:
            self.store.set("dm_tg_offset", str(int(upd["update_id"]) + 1))
            try:
                self.handle_update(upd)
            except Exception:
                log.exception("处理 TG 消息出错")

    # ------------------------------------------------------------ 调度
    def _safe(self, fn: Callable[[], Any], name: str) -> None:
        try:
            fn()
        except Exception as exc:
            log.warning("%s 异常：%s: %s", name, type(exc).__name__, str(exc)[:200])

    def cycle(self) -> None:
        if self.paused:
            return
        self.cycle_n += 1
        self.post_budget = POST_BUDGET
        self.poll_dm()
        if self.alerted or self.cf_blocked:
            return
        self._safe(self.poll_read, "read")
        if self.cycle_n % self.act_every == 1 % self.act_every:
            self._safe(lambda: self.poll_activity("at"), "at")
            self._safe(lambda: self.poll_activity("reply"), "reply")
            self._safe(self.poll_rss, "rss")
        self._safe(self.poll_lucky, "lucky")
        self._safe(self.refresh_dm_names, "dm-names")

    def welcome(self) -> None:
        if self.store.get("br_welcomed") == "1":
            return
        tid = self.topic("settings")
        if tid and self._send(HELP, tid).get("ok"):
            self.store.set("br_welcomed", "1")

    def _loop(self, fn: Callable[[], Any], pause: Callable[[], float], name: str) -> None:
        backoff = 5.0
        while not self.stop.is_set():
            try:
                fn()
                backoff = 5.0
                self.stop.wait(pause())
            except Exception as exc:
                log.warning("%s 异常：%s: %s", name, type(exc).__name__, str(exc)[:200])
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 300)

    def start(self) -> None:
        self._safe(self.welcome, "welcome")
        for fn, pause, name in (
            (self.cycle, lambda: CF_BACKOFF if self.cf_blocked else (300 if self.alerted else self.interval), "ns-poll"),
            (self.poll_tg, lambda: 0, "tg-poll"),
        ):
            threading.Thread(target=self._loop, args=(fn, pause, name), name=f"dm-{name}", daemon=True).start()
        log.info("NodeSeek 桥已启动：account=%d interval=%ds", self.account_id, self.interval)

    def health(self) -> tuple[str, str]:
        """给 /healthz 的 (bridge, detail)。bridge 只有 up/down 两值，供 Kuma 关键字 `"bridge":"up"`。
        暂停是用户主动操作，算 up；已告警（登录失效/被 NS 风控连续多轮）或两侧任一长时间无成功则 down。"""
        if self.paused:
            return "up", "paused"
        if self.alerted:
            return "down", "cf-blocked" if self.cf_blocked else "alerted"
        now = self.clock()
        if now - (self.last_ok_ts or self.started_at) > max(NS_STALE_MIN, 5 * self.interval):
            return "down", "ns-stale"
        if now - (self.last_tg_ok_ts or self.started_at) > TG_STALE:
            return "down", "tg-stale"
        return "up", "ok"


_ACTIVE: Bridge | None = None


def health() -> tuple[str, str]:
    """进程内桥的健康状态；没配置或没启动返回 ("off", "off")。"""
    b = _ACTIVE
    if b is None:
        return "off", "off"
    try:
        return b.health()
    except Exception:
        log.exception("桥健康检查出错")
        return "down", "error"


def maybe_start(store: Store) -> Bridge | None:
    global _ACTIVE
    if not Bridge.configured(store):
        return None
    b = Bridge(store)
    b.start()
    _ACTIVE = b
    return b
