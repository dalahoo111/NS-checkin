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
            return 200, POST_HTML
        if url == d.RSS_URL:
            return 200, self.rss
        if "/api/content/floor-data" in url:
            return 200, {"success": True, "data": self.floors}
        if "/api/account/getInfo/" in url:
            return 200, {"success": True, "detail": {"member_name": "Newbie"}}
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

        self.b = d.Bridge(self.store, ns=self.ns, tg=self.tg, fetch=fetch, upload=upload, clock=lambda: self.now)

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
        self.assertTrue(topics[0]["name"].endswith("Peer"))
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
        self.assertTrue(self.tg.sent("createForumTopic")[0]["name"].endswith("Newbie"))
        self.assertEqual(self.ns_sends()[0][2], {"receiverUid": 321, "content": "你好呀", "markdown": False})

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

    def test_parse_post(self):
        p = d.parse_post(POST_HTML)
        self.assertEqual(p["title"], "出 HK 小鸡")
        self.assertEqual(p["body"], "主楼正文")
        self.assertEqual(p["comments"]["77"]["reply"], "我的回复 [图片]")


if __name__ == "__main__":
    unittest.main()
