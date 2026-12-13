"""NodeSeek 桥离线测试：假 NS + 假 TG。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import bridge as d  # noqa: E402
from nscheckin.store import Store  # noqa: E402

ME, PEER, OWNER = 100, 200, "999"

POST_HTML = """<!DOCTYPE html><html><body>
<div class="post-title"><h1><a class="post-title-link" href="/post-5-1">出 HK 小鸡</a></h1></div>
<ul><li data-comment-id="11" id="0" class="content-item"><article class="post-content"><p>主楼正文</p></article></li>
<li data-comment-id="77" id="3" class="content-item"><div class="author-info">x</div>
<article class="post-content"><blockquote><p>被引用的话<blockquote>更深</blockquote></p></blockquote><p>我的回复 <img src="a.png"></p></article></li></ul>
</body></html>"""

STICKER = "https://www.nodeseek.com/static/image/sticker/xhj/003.png"
EXT_IMG = "https://cdn.nodeimage.com/i/abc.png"
EXT_IMG2 = "https://wsrv.nl/?url=x&default=y"
IMG_HTML = """<!DOCTYPE html><html><body>
<div class="post-title"><h1><a class="post-title-link" href="/post-5-1">带图帖</a></h1></div>
<ul><li data-comment-id="90" id="0" class="content-item"><article class="post-content"><p>主楼 <img src="https://wsrv.nl/?url=x&amp;default=y" alt="s"></p></article></li>
<li data-comment-id="91" id="2" class="content-item"><article class="post-content">
<blockquote><p>引用 <img src="https://img.example.com/quoted.png"></p></blockquote>
<p>好耶 <img class="sticker" src="/static/image/sticker/xhj/003.png" loading="lazy" alt="xhj003"> 看图 <img src="https://cdn.nodeimage.com/i/abc.png" alt="image"></p></article></li>
<li data-comment-id="92" id="3" class="content-item"><article class="post-content"><p>重复 <img src="https://cdn.nodeimage.com/i/abc.png"><img src="https://cdn.nodeimage.com/i/abc.png"></p></article></li>
<li data-comment-id="93" id="4" class="content-item"><article class="post-content"><p><img class="sticker" src="/static/image/sticker/xhj/003.png" alt="xhj003"></p></article></li></ul>
</body></html>"""

RSS = """<rss><channel>
<item><title><![CDATA[出香港便宜小鸡]]></title><link>https://www.nodeseek.com/post-901-1</link><category>trade</category><description>d1</description></item>
<item><title>香港测试机</title><link>https://www.nodeseek.com/post-902-1</link><category>trade</category></item>
<item><title>HK 便宜 VPS</title><link>https://www.nodeseek.com/post-903-1</link><category>daily</category></item>
</channel></rss>"""


class FakeNS:
    def __init__(self):
        self.msgs, self.calls = [], []
        self.list_status, self.send_status = 200, 200
        self.at, self.reply, self.viewed = [], [], set()
        self.rss = "<rss></rss>"
        self.floors = []
        self.post_html, self.post_status = POST_HTML, 200

    def add(self, mid, s, r, content="hi"):
        self.msgs.append((mid, s, r, content))

    def __call__(self, method, url, cookie, body=None, accept="application/json"):
        self.calls.append((method, url, body))
        if url == "message/list":
            if self.list_status != 200:
                return self.list_status, None
            convs = {}
            for mid, s, r, c in self.msgs:
                peer = r if s == ME else s
                if peer not in convs or mid > convs[peer]["max_id"]:
                    convs[peer] = {"sender_id": s, "receiver_id": r, "max_id": mid, "sender_name": "x", "receiver_name": "y"}
            return 200, {"success": True, "msgArray": list(convs.values())}
        if url.startswith("message/with/"):
            peer = int(url.rsplit("/", 1)[1])
            arr = [{"id": m, "sender_id": s, "receiver_id": r, "content": c, "viewed": int(m in self.viewed)}
                   for m, s, r, c in self.msgs if peer in (s, r)]
            return 200, {"success": True, "msgArray": arr, "talkTo": {"member_name": "Peer"}}
        if url == "message/send":
            if self.send_status is None:
                return None, "net"
            if self.send_status == 200:
                self.add(max([m[0] for m in self.msgs] or [0]) + 1, ME, body["receiverUid"], body["content"])
            return self.send_status, {"success": self.send_status == 200, "message": "no"}
        if url.startswith("at-me/"):
            return 200, {"success": True, "data": self.at}
        if url.startswith("reply-to-me/"):
            return 200, {"success": True, "data": self.reply}
        if url.startswith(d.NSB + "/post-"):
            return self.post_status, self.post_html
        if url == d.RSS_URL:
            return 200, self.rss
        if "/api/content/floor-data" in url:
            return 200, {"success": True, "data": self.floors}
        if "/api/account/getInfo/" in url:
            self.info_calls = getattr(self, "info_calls", 0) + 1
            if getattr(self, "info_fail", False):
                return 403, None
            return 200, {"success": True, "detail": {"member_name": "Newbie", "rank": 3,
                                                     "created_at": "2026-06-26T16:16:44.000Z"}}
        raise AssertionError(url)


class FakeTG:
    def __init__(self):
        self.calls, self.next_id, self.next_thread = [], 1000, 50
        self.fail_send = False
        self.gone_threads = set()

    def sent(self, method="sendMessage"):
        return [p for m, p in self.calls if m == method]

    def __call__(self, token, method, payload, timeout=20, files=None):
        self.calls.append((method, payload))
        if method == "createForumTopic":
            self.next_thread += 1
            return {"ok": True, "result": {"message_thread_id": self.next_thread}}
        if method in ("sendMessage", "sendPhoto"):
            if payload.get("message_thread_id") in self.gone_threads:
                return {"ok": False, "description": "Bad Request: message thread not found"}
            if self.fail_send:
                return {"ok": False, "description": "boom"}
            self.next_id += 1
            return {"ok": True, "result": {"message_id": self.next_id}}
        if method == "getFile":
            return {"ok": True, "result": {"file_path": "photos/x.jpg"}}
        if method == "getUpdates":
            return {"ok": True, "result": []}
        return {"ok": True, "result": True}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        aid = self.store.add_account(label="big", username="u@example.com", password="p", mode="lucky")
        self.store.update_account(aid, {"cookie": "c=1"})
        for k, v in {"dm_enabled": "1", "dm_account_id": str(aid), "dm_my_uid": str(ME), "dm_owner_chat_id": OWNER}.items():
            self.store.set(k, v)
        self.store.set_secret("dm_bot_token", "1:abc")
        self.store.set_secret("dm_nodeimage_key", "k" * 32)
        self.ns, self.tg = FakeNS(), FakeTG()
        self.uploads, self.now = [], 1_800_000_000.0
        self.fetched = []

        def fetch(url):
            self.fetched.append(url)
            if url.startswith("https://api.drand.sh/"):
                return json.dumps({"randomness": "a1f9c2e0d4b8" * 5 + "abcd"}).encode()
            return b"IMG"

        def upload(key, name, data, mime):
            self.uploads.append((name, data, mime))
            return "https://cdn.nodeimage.com/i/up.png"

        self.nsfetched = []

        def nsfetch(url, cookie):
            self.nsfetched.append(url)
            return b"STICKER"

        self.b = d.Bridge(self.store, ns=self.ns, tg=self.tg, fetch=fetch, upload=upload, clock=lambda: self.now,
                          nsfetch=nsfetch)

    def tearDown(self):
        self.tmp.cleanup()

    def msg(self, text=None, thread=None, chat=OWNER, sender=OWNER, reply_to=None, **extra):
        m = {"message_id": 50, "chat": {"id": int(chat), "type": "private"}, "from": {"id": int(sender)}}
        if text is not None:
            m["text"] = text
        if thread:
            m["message_thread_id"] = thread
        if reply_to:
            m["reply_to_message"] = {"message_id": reply_to}
        m.update(extra)
        return {"update_id": 1, "message": m}

    def ns_sends(self):
        return [c for c in self.ns.calls if c[1] == "message/send"]

    # ---------------- /healthz 健康状态
    def test_health_up_after_both_sides_ok(self):
        self.b.poll_dm()
        self.b.poll_tg()
        self.assertEqual(self.b.health(), ("up", "ok"))

    def test_health_grace_then_stale_without_success(self):
        self.assertEqual(self.b.health(), ("up", "ok"))             # 刚启动有宽限期
        self.now += d.TG_STALE + 1
        self.assertEqual(self.b.health(), ("down", "tg-stale"))
        self.b.poll_tg()
        self.assertEqual(self.b.health(), ("up", "ok"))
        self.now += max(d.NS_STALE_MIN, 5 * self.b.interval) - d.TG_STALE
        self.b.poll_tg()
        self.assertEqual(self.b.health(), ("down", "ns-stale"))

    def test_health_down_when_alerted_and_recovers(self):
        self.b.poll_tg()
        self.ns.list_status = 403
        for _ in range(d.ALERT_AFTER):
            self.b.poll_dm()
        self.assertEqual(self.b.health(), ("down", "alerted"))
        self.ns.list_status = 200
        self.b.poll_dm()
        self.assertEqual(self.b.health(), ("up", "ok"))

    def test_health_down_when_cf_blocked_alerted(self):
        self.ns.list_status = 200
        orig = self.ns.__call__
        self.b.ns = lambda m, u, c, body=None, accept="application/json": (403, d.CF_BLOCK) if u == "message/list" else orig(m, u, c, body, accept)
        for _ in range(d.ALERT_AFTER):
            self.b.poll_dm()
        self.assertEqual(self.b.health(), ("down", "cf-blocked"))

    def test_health_paused_counts_as_up(self):
        self.store.set("dm_paused", "1")
        self.now += 10 * d.NS_STALE_MIN
        self.assertEqual(self.b.health(), ("up", "paused"))

    def test_module_health_off_when_not_started(self):
        old, d._ACTIVE = d._ACTIVE, None
        try:
            self.assertEqual(d.health(), ("off", "off"))
            d._ACTIVE = self.b
            self.assertEqual(d.health(), ("up", "ok"))
        finally:
            d._ACTIVE = old

    # ---------------- 私信
    def test_configured(self):
        self.assertTrue(d.Bridge.configured(self.store))
        self.store.set("dm_enabled", "0")
        self.assertFalse(d.Bridge.configured(self.store))

    def test_baseline_does_not_forward_history(self):
        self.ns.add(5, PEER, ME, "old")
        self.assertEqual(self.b.poll_dm(), 0)
        self.assertEqual(self.store.get("dm_cursor"), "5")
        self.assertEqual(self.tg.calls, [])

    def test_dm_goes_to_per_peer_topic_once(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "a<b")
        self.ns.add(7, ME, PEER, "mine")
        self.ns.add(8, PEER, ME, "second")
        self.ns.add(9, 300, ME, "other person")
        self.assertEqual(self.b.poll_dm(), 3)
        topics = self.tg.sent("createForumTopic")
        self.assertEqual(len(topics), 2)
        self.assertEqual(topics[0]["name"], "Peer (LV 3 202天)")
        sends = self.tg.sent()
        self.assertEqual(sends[0]["text"], "a&lt;b")
        self.assertEqual(sends[0]["message_thread_id"], sends[1]["message_thread_id"])
        self.assertNotEqual(sends[0]["message_thread_id"], sends[2]["message_thread_id"])
        self.assertFalse(any("mine" in p["text"] for p in sends))
        self.assertEqual(self.b.poll_dm(), 0)

    def test_deleted_topic_is_recreated(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "x")
        self.b.poll_dm()
        old = self.tg.sent()[-1]["message_thread_id"]
        self.tg.gone_threads.add(old)
        self.ns.add(7, PEER, ME, "y")
        self.assertEqual(self.b.poll_dm(), 1)
        self.assertNotEqual(self.tg.sent()[-1]["message_thread_id"], old)
        self.assertEqual(len(self.tg.sent("createForumTopic")), 2)

    def test_push_failure_keeps_cursor(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "x")
        self.tg.fail_send = True
        self.assertEqual(self.b.poll_dm(), 0)
        self.assertEqual(self.store.get("dm_cursor"), "5")
        self.tg.fail_send = False
        self.assertEqual(self.b.poll_dm(), 1)

    def test_ns_images_become_photos(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "看图 ![image](https://cdn.nodeimage.com/i/abc.png)")
        self.b.poll_dm()
        self.assertEqual(self.tg.sent()[-1]["text"], "看图")
        self.assertEqual(len(self.tg.sent("sendPhoto")), 1)
        self.assertIn("https://cdn.nodeimage.com/i/abc.png", self.fetched)

    def test_system_message_goes_to_system_topic_with_post(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.msgs.append((6, 1, ME, "你关注的用户 xx 发布了新帖 /post-5-1"))
        orig = self.ns.__class__.__call__

        def call(slf, method, url, cookie, body=None, accept="application/json"):
            st, data = orig(slf, method, url, cookie, body, accept)
            if url == "message/with/1":
                data["talkTo"] = {"member_name": "系统通知"}
            return st, data

        self.ns.__class__.__call__ = call
        try:
            self.b.poll_dm()
        finally:
            self.ns.__class__.__call__ = orig
        self.assertEqual(self.tg.sent("createForumTopic")[0]["name"], "📢 系统")
        text = self.tg.sent()[-1]["text"]
        self.assertIn("关注动态", text)
        self.assertIn("出 HK 小鸡", text)
        self.assertIn("主楼正文", text)

    # ---------------- TG→NS
    def _open_topic(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "hi")
        self.b.poll_dm()
        return self.tg.sent()[-1]["message_thread_id"]

    def test_text_in_topic_sends_to_peer_once_with_read_marker(self):
        thread = self._open_topic()
        self.b.handle_update(self.msg("hello", thread=thread))
        self.assertEqual(self.ns_sends(), [("POST", "message/send", {"receiverUid": PEER, "content": "hello", "markdown": False})])
        self.assertTrue(self.tg.sent("setMessageReaction"))
        renames = self.tg.sent("editForumTopic")
        self.assertTrue(renames[-1]["name"].startswith(d.UNREAD))
        sent_id = max(m[0] for m in self.ns.msgs)
        self.ns.viewed.add(sent_id)
        self.b.poll_read()
        self.assertFalse(self.tg.sent("editForumTopic")[-1]["name"].startswith(d.UNREAD))

    def test_tg_photo_uploaded_and_sent_as_markdown(self):
        thread = self._open_topic()
        self.b.handle_update(self.msg(None, thread=thread, caption="看", photo=[
            {"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 99}]))
        self.assertEqual(self.tg.sent("getFile")[0]["file_id"], "big")
        self.assertEqual(len(self.uploads), 1)
        body = self.ns_sends()[0][2]
        self.assertTrue(body["markdown"])
        self.assertEqual(body["content"], "看\n\n![image](https://cdn.nodeimage.com/i/up.png)")

    def test_ambiguous_send_not_retried(self):
        thread = self._open_topic()
        self.ns.send_status = None
        self.b.handle_update(self.msg("hello", thread=thread))
        self.assertEqual(len(self.ns_sends()), 1)
        self.assertIn("结果不明", self.tg.sent()[-1]["text"])

    def test_strangers_ignored(self):
        thread = self._open_topic()
        n = len(self.tg.calls)
        self.b.handle_update(self.msg("hack", thread=thread, chat="555", sender="555"))
        self.b.handle_update(self.msg("hack", thread=thread, sender="555"))
        self.b.handle_update(self.msg("/pause", sender="555"))
        self.assertEqual(self.ns_sends(), [])
        self.assertEqual(len(self.tg.calls), n)
        self.assertNotEqual(self.store.get("dm_paused"), "1")

    def test_root_reply_fallback_and_hint(self):
        self.b._remember(1234, PEER, "Peer")
        self.b.handle_update(self.msg("yo", reply_to=1234))
        self.assertEqual(self.ns_sends()[0][2]["receiverUid"], PEER)
        self.b.handle_update(self.msg("who?"))
        self.assertIn("要回给谁", self.tg.sent()[-1]["text"])
        self.assertEqual(len(self.ns_sends()), 1)

    def test_pause_blocks_send(self):
        thread = self._open_topic()
        self.b.handle_update(self.msg("/pause"))
        self.b.handle_update(self.msg("hello", thread=thread))
        self.assertEqual(self.ns_sends(), [])
        self.b.cycle()
        self.b.handle_update(self.msg("/resume"))
        self.b.handle_update(self.msg("hello", thread=thread))
        self.assertEqual(len(self.ns_sends()), 1)

    def test_to_command_opens_topic_and_sends(self):
        self.b.handle_update(self.msg("/to 321 你好呀"))
        self.assertEqual(self.tg.sent("createForumTopic")[0]["name"], "Newbie (LV 3 202天)")
        self.assertEqual(self.ns_sends()[0][2], {"receiverUid": 321, "content": "你好呀", "markdown": False})

    # ---------------- 私信话题名：名字 (LV x xxx天)
    def test_dm_topic_name_has_level_and_days_no_emoji(self):
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "hi")
        self.b.poll_dm()
        self.assertEqual(self.tg.sent("createForumTopic")[0]["name"], "Peer (LV 3 202天)")

    def test_dm_topic_name_falls_back_to_name_when_info_fails(self):
        self.ns.info_fail = True
        self.ns.add(5, PEER, ME)
        self.b.poll_dm()
        self.ns.add(6, PEER, ME, "hi")
        self.b.poll_dm()
        self.assertEqual(self.tg.sent("createForumTopic")[0]["name"], "Peer")

    def _legacy_topic(self, uid=PEER, name="🐶 Old", thread=77):
        with self.store._db() as conn:
            conn.execute("INSERT INTO br_topics(kind, ns_uid, thread_id, name) VALUES('dm',?,?,?)", (uid, thread, name))

    def _edits(self):
        return self.tg.sent("editForumTopic")

    def test_refresh_renames_legacy_topic_once_per_day(self):
        self._legacy_topic()
        self.assertEqual(self.b.refresh_dm_names(), 1)
        self.assertEqual(self._edits()[-1], {"chat_id": OWNER, "message_thread_id": 77, "name": "Newbie (LV 3 202天)"})
        self.assertEqual(self.b._topic_row("dm", PEER)["name"], "Newbie (LV 3 202天)")
        self.assertEqual(self.b.refresh_dm_names(), 0)          # 当天不再刷
        self.now += 86400
        self.b.peer_info.clear()
        self.assertEqual(self.b.refresh_dm_names(), 1)          # 隔天天数 +1
        self.assertEqual(self._edits()[-1]["name"], "Newbie (LV 3 203天)")

    def test_refresh_keeps_unread_mark_and_limits_per_cycle(self):
        self._legacy_topic(PEER, "🐶 A", 77)
        self._legacy_topic(300, "🐱 B", 78)
        with self.store._db() as conn:
            conn.execute("INSERT INTO br_read(ns_msg_id, ns_uid, thread_id, created_at) VALUES(1,?,77,?)", (PEER, self.now))
        self.assertEqual(self.b.refresh_dm_names(), 1)
        self.assertEqual(len(self._edits()), 1)
        self.assertEqual(self.b.refresh_dm_names(), 1)
        names = {p["message_thread_id"]: p["name"] for p in self._edits()}
        self.assertEqual(names[77], "👀 Newbie (LV 3 202天)")
        self.assertEqual(names[78], "Newbie (LV 3 202天)")

    def test_refresh_retries_when_info_fails(self):
        self._legacy_topic()
        self.ns.info_fail = True
        self.assertEqual(self.b.refresh_dm_names(), 0)
        self.assertEqual(self._edits(), [])
        self.ns.info_fail = False
        self.assertEqual(self.b.refresh_dm_names(), 1)

    # ---------------- 提及 / 回复
    def test_activity_baseline_then_new_with_content(self):
        e = {"id": 1, "post_id": 5, "comment_id": 77, "floor_id": 3, "title": "T", "commenter_id": 9, "commenter_name": "Bob"}
        self.ns.reply = [e]
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.ns.reply = [dict(e, id=2), dict(e, id=3, commenter_id=ME), e]
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertEqual(self.tg.sent("createForumTopic")[0]["name"], "💬 回复")
        text = self.tg.sent()[-1]["text"]
        self.assertIn("Bob", text)
        self.assertIn("<blockquote>被引用的话\n更深</blockquote>", text)
        self.assertIn("我的回复 [图片]", text)
        self.assertEqual(self.b.poll_activity("reply"), 0)

    # ---------------- 提及 / 回复：正文必须取到才推
    def _reply(self, eid, cid, floor, **kw):
        return dict({"id": eid, "post_id": 5, "comment_id": cid, "floor_id": floor, "title": "T",
                     "commenter_id": 9, "commenter_name": "Bob"}, **kw)

    def _post_calls(self):
        return len([c for c in self.ns.calls if "/post-" in c[1]])

    def test_activity_stale_page_cache_refetches_new_floor(self):
        """回归（2026-11-30）：缓存页早于新楼层，2-7 楼只推了标题。"""
        self.ns.reply = [self._reply(1, 77, 3)]
        self.b.poll_activity("reply")                     # 基线
        self.ns.reply = [self._reply(2, 77, 3), self._reply(1, 77, 3)]
        self.assertEqual(self.b.poll_activity("reply"), 1)   # 抓页并缓存（只有 77）
        self.ns.post_html = POST_HTML.replace("</ul>", '<li data-comment-id="88" id="4" class="content-item">'
                                              '<article class="post-content"><p>新的四楼</p></article></li></ul>')
        self.ns.reply = [self._reply(3, 88, 4)] + self.ns.reply
        self.now += 10                                    # 缓存太新：不重抓，也不推
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.assertNotIn("新的四楼", self.tg.sent()[-1]["text"])
        self.now += d.POST_REFRESH_MIN
        self.b.post_budget = d.POST_BUDGET
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertIn("新的四楼", self.tg.sent()[-1]["text"])
        self.assertEqual(self._post_calls(), 2)
        self.assertEqual(self.store.get("br_act_reply_pending"), "{}")

    def test_activity_waits_when_budget_exhausted_and_keeps_order(self):
        self.ns.reply = [self._reply(1, 77, 3)]
        self.b.poll_activity("reply")
        self.ns.reply = [self._reply(3, 11, 0), self._reply(2, 77, 3), self._reply(1, 77, 3)]
        self.b.post_budget = 0
        sent = len(self.tg.sent())
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.assertEqual(len(self.tg.sent()), sent)       # 一条都没推，3 也没越过 2
        self.assertNotIn(2, json.loads(self.store.get("br_act_reply")))
        self.b.post_budget = d.POST_BUDGET
        self.assertEqual(self.b.poll_activity("reply"), 2)
        texts = [m["text"] for m in self.tg.sent()[sent:]]
        self.assertIn("我的回复", texts[0])
        self.assertIn("主楼正文", texts[1])

    def test_activity_fetch_failure_falls_back_after_deadline(self):
        self.ns.reply = [self._reply(1, 77, 3)]
        self.b.poll_activity("reply")
        self.ns.reply = [self._reply(2, 77, 3)] + self.ns.reply
        self.ns.post_status = 403
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.assertIn("2", json.loads(self.store.get("br_act_reply_pending")))
        # 重启后等待起点仍在
        self.b = d.Bridge(self.store, ns=self.ns, tg=self.tg, clock=lambda: self.now)
        self.now += d.ACT_DEFER_MAX - 1
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.now += 2
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertIn("正文一直没取到", self.tg.sent()[-1]["text"])
        self.assertEqual(self.store.get("br_act_reply_pending"), "{}")

    def test_activity_deleted_floor_notes_reason(self):
        self.ns.reply = [self._reply(1, 77, 3)]
        self.b.poll_activity("reply")
        self.ns.reply = [self._reply(2, 999, 3)] + self.ns.reply
        self.assertEqual(self.b.poll_activity("reply"), 0)
        self.now += d.ACT_DEFER_MAX
        self.b.post_budget = d.POST_BUDGET
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertIn("可能已被删除", self.tg.sent()[-1]["text"])

    def test_post_page_cache_requires_needed_floor(self):
        self.assertIsNotNone(self.b._post_page(5, need_cid="77"))
        self.b._post_page(5, need_cid="77")               # 命中
        self.now += d.POST_REFRESH_MIN
        self.b._post_page(5, need_cid="88")               # 缓存缺 88 → 重抓
        self.assertEqual(self._post_calls(), 2)

    # ---------------- RSS
    def test_rss_rules_block_and_board(self):
        self.ns.rss = RSS
        self.b.command("/kw add 香港|HK 便宜", 1, None)
        self.b.command("/block add 测试", 1, None)
        self.assertEqual(self.b.poll_rss(), 0)  # 基线
        self.store.set("br_rss_seen", "[]")
        self.assertEqual(self.b.poll_rss(), 2)  # 901 + 903；902 被屏蔽
        self.store.set("br_rss_seen", "[]")
        self.b.command("/board add 交易", 1, None)
        self.assertEqual(self.b.poll_rss(), 1)  # 只剩 trade 版块的 901
        self.assertIn("post-901", self.tg.sent()[-1]["text"])

    def test_rule_parsing(self):
        r = d.parse_rule("香港|HK 便宜 -测试")
        self.assertEqual(r, {"groups": [["香港", "HK"], ["便宜"]], "exclude": ["测试"]})
        self.assertEqual(d.rule_str(r), "香港|HK 便宜 -测试")

    # ---------------- 抽奖
    def test_lucky_algorithm_matches_js(self):
        # 期望值由原扩展 JS（node 执行 buildLuckyDrawOrder/buildLuckyDrawResultRows）算出
        floors = [{"floor_id": i + 1, "member_id": 1000 + (i % 29)} for i in range(37)]
        rows = d.lucky_rows({"start": 2, "count": 5, "dedupe": True}, floors,
                            d.lucky_order("a1f9c2e0d4b8" * 5 + "abcd", 37))
        self.assertEqual([(r["floor_id"], r["number"]) for r in rows], [(5, 1), (12, 2), (15, 3), (18, 4), (21, 5)])

    def test_lucky_subscribe_and_notify(self):
        t_ms = int((self.now - 3600) * 1000)
        self.ns.floors = [{"floor_id": i + 1, "member_id": (ME if i == 11 else 1000 + i)} for i in range(37)]
        self.b.command(f"/lucky https://www.nodeseek.com/lucky?post=5&time={t_ms}&count=5&start=2&duplicate=false", 1, None)
        self.assertIn("已订阅", self.tg.sent()[-1]["text"])
        self.assertEqual(self.b.poll_lucky(), 1)
        text = self.tg.sent()[-1]["text"]
        self.assertIn("中奖了", text)
        self.assertIn("出 HK 小鸡", text)
        self.assertEqual(self.b.poll_lucky(), 0)

    # ---------------- 健康 / 解析
    def test_failure_alerts_once_then_recovers(self):
        self.ns.list_status = 403
        for _ in range(6):
            self.b.poll_dm()
        self.assertEqual(len([p for p in self.tg.sent() if "拉取失败" in p["text"]]), 1)
        self.ns.list_status = 200
        self.b.poll_dm()
        self.assertIn("已恢复", self.tg.sent()[-1]["text"])

    def test_cf_block_alerts_once_with_right_reason_and_backs_off(self):
        orig = self.ns.__class__.__call__
        blocked = {"on": True}

        def call(slf, method, url, cookie, body=None, accept="application/json"):
            if blocked["on"]:
                slf.calls.append((method, url, body))
                return 403, d.CF_BLOCK
            return orig(slf, method, url, cookie, body, accept)

        self.ns.__class__.__call__ = call
        try:
            for _ in range(2):
                self.b.cycle()
            # 偶发被拦（不到 ALERT_AFTER 轮）不告警
            self.assertFalse(any("风控了服务器 IP" in p["text"] for p in self.tg.sent()))
            for _ in range(2):
                self.b.cycle()
            texts = [p["text"] for p in self.tg.sent()]
            self.assertEqual(len([x for x in texts if "风控了服务器 IP" in x]), 1)
            self.assertFalse(any("重新登录该账号" in x for x in texts))
            self.assertTrue(self.b.cf_blocked)
            # 被拦时每轮只发 message/list 一个请求，不再拉提及/回复/RSS
            self.assertTrue(all(c[1] == "message/list" for c in self.ns.calls))
            blocked["on"] = False
            self.b.cycle()
            self.assertFalse(self.b.cf_blocked)
            self.assertIn("已恢复", self.tg.sent()[-1]["text"])
        finally:
            self.ns.__class__.__call__ = orig

    def test_is_cf_block(self):
        self.assertTrue(d.is_cf_block("<title>NodeSeek | security check</title>"))
        self.assertTrue(d.is_cf_block("<title>Just a moment...</title>"))
        self.assertFalse(d.is_cf_block('{"success":false}'))

    def test_post_page_budget_and_cache(self):
        self.b.post_budget = 1
        self.assertIsNotNone(self.b._post_page(5))
        self.assertIsNotNone(self.b._post_page(5))      # 命中缓存，不占额度
        self.assertIsNone(self.b._post_page(6))         # 额度用完
        self.assertIsNotNone(self.b._post_page(6, budgeted=False))
        self.assertEqual(len([c for c in self.ns.calls if "/post-" in c[1]]), 2)

    def test_parse_post(self):
        p = d.parse_post(POST_HTML)
        self.assertEqual(p["title"], "出 HK 小鸡")
        self.assertEqual(p["body"], "主楼正文")
        self.assertEqual(p["comments"]["77"]["reply"], "我的回复 [图片]")
        self.assertEqual(p["comments"]["77"]["images"], ["https://www.nodeseek.com/a.png"])

    # ---------------- 帖子/回复里的图片与表情（2026-12-09：原先只剩「[图片]」文字）
    def test_parse_post_images_and_stickers(self):
        p = d.parse_post(IMG_HTML)
        c = p["comments"]["91"]
        self.assertEqual(c["reply"], "好耶 [表情] 看图 [图片]")
        self.assertEqual(c["images"], [STICKER, EXT_IMG])           # 顺序保持，引用块里的图不收
        self.assertNotIn("https://img.example.com/quoted.png", c["images"])
        self.assertEqual(p["body_images"], [EXT_IMG2])
        self.assertEqual(d.parse_post(IMG_HTML)["comments"]["92"]["images"], [EXT_IMG])  # 重复只收一次

    def test_activity_sends_images_and_stickers(self):
        self.ns.post_html = IMG_HTML
        self.ns.reply = [self._reply(1, 91, 2)]
        self.b.poll_activity("reply")                     # 基线
        self.ns.reply = [self._reply(2, 91, 2), self._reply(1, 91, 2)]
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertIn("好耶 [表情] 看图 [图片]", self.tg.sent()[-1]["text"])
        self.assertEqual(len(self.tg.sent("sendPhoto")), 2)
        self.assertEqual(self.nsfetched, [STICKER])        # 表情走浏览器
        self.assertIn(EXT_IMG, self.fetched)               # 外站图床直接下
        self.assertNotIn(STICKER, self.fetched)

    def test_sticker_cached_on_disk(self):
        self.assertEqual(self.b._image_bytes(STICKER), b"STICKER")
        self.assertEqual(self.b._image_bytes(STICKER), b"STICKER")
        self.assertEqual(self.nsfetched, [STICKER])        # 第二次读缓存，不再打主站
        self.assertEqual(len(list(self.b.static_dir.iterdir())), 1)

    def test_sticker_fetch_failure_falls_back_to_link(self):
        def boom(url, cookie):
            raise RuntimeError("blocked")
        self.b.nsfetch = boom
        self.assertIsNotNone(self.b.deliver("reply", "x", photos=[STICKER]))
        self.assertIn(STICKER, self.tg.sent()[-1]["text"])
        self.assertFalse(self.b.static_dir.exists() and any(self.b.static_dir.iterdir()))

    def test_activity_caps_photos(self):
        many = "".join(f'<img src="https://img.example.com/{i}.png">' for i in range(d.MAX_ACT_PHOTOS + 3))
        self.ns.post_html = IMG_HTML.replace("<p>重复", f"<p>{many}重复")
        self.ns.reply = [self._reply(1, 92, 3)]
        self.b.poll_activity("reply")
        self.ns.reply = [self._reply(2, 92, 3), self._reply(1, 92, 3)]
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertEqual(len(self.tg.sent("sendPhoto")), d.MAX_ACT_PHOTOS)
        self.assertIn("还有 4 张图没发", self.tg.sent()[-1]["text"])

    def test_image_only_floor_not_marked_empty(self):
        self.ns.post_html = IMG_HTML
        self.ns.reply = [self._reply(1, 93, 4)]
        self.b.poll_activity("reply")
        self.ns.reply = [self._reply(2, 93, 4), self._reply(1, 93, 4)]
        self.assertEqual(self.b.poll_activity("reply"), 1)
        self.assertNotIn("没有文字内容", self.tg.sent()[-1]["text"])
        self.assertEqual(self.nsfetched, [STICKER])

    def test_browser_get_bytes(self):
        import base64
        from nscheckin import core
        calls = []

        def fake(method, url, headers, body, cookie, binary=False):
            calls.append((url, cookie, binary))
            if url.endswith("/404.png"):
                return {"status": 404, "b64": False, "text": "nf"}
            return {"status": 200, "b64": True, "content_type": "image/png", "text": base64.b64encode(b"PNG").decode()}

        old = core._BROWSER_FETCH
        core.set_browser_fetch(fake)
        try:
            self.assertEqual(core.browser_get_bytes(STICKER, "c=1"), b"PNG")
            self.assertEqual(calls[-1], (STICKER, "c=1", True))
            with self.assertRaises(RuntimeError):
                core.browser_get_bytes("https://www.nodeseek.com/static/404.png")
            with self.assertRaises(ValueError):
                core.browser_get_bytes("https://evil.example.com/x.png")
        finally:
            core.set_browser_fetch(old)


if __name__ == "__main__":
    unittest.main()
