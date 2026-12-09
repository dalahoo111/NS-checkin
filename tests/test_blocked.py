"""浏览器代发与风控处理：请求经浏览器、IP 风控 vs Cookie 失效、重试与通知。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402
from nscheckin import scheduler as sch  # noqa: E402
from nscheckin import service  # noqa: E402
from nscheckin.store import Store  # noqa: E402

CF_PAGE = "<html><title>NodeSeek | security check</title>window.__CF$cv$params={r:'x'}</html>"


def ledger_today():
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return 200, json.dumps({"success": True, "data": [[5, 100, "签到收益 鸡腿", ts]]})


def ledger_empty():
    return 200, json.dumps({"success": True, "data": []})


class Browser:
    """替身：模拟 ns-solver /fetch。mode: ok / ip_blocked / account_challenged / down。"""

    def __init__(self, mode="ok", *, ledger=ledger_today, attendance=None):
        self.mode, self.ledger, self.attendance = mode, ledger, attendance
        self.calls = []

    def __call__(self, method, url, headers, body, cookie):
        kind = "ledger" if "credit" in url else ("attendance" if "attendance" in url else "other")
        self.calls.append((method, kind, cookie, dict(headers), body))
        if self.mode == "ip_blocked":
            raise core.BrowserBlocked("超时仍停在安全验证页（title='Just a moment...'）")
        if self.mode == "down":
            raise RuntimeError("ConnectionError")
        if self.mode == "account_challenged":
            return {"status": 403, "text": CF_PAGE, "account_challenged": True}
        if kind == "ledger":
            st, txt = self.ledger()
        elif kind == "attendance":
            st, txt = self.attendance or (200, json.dumps({"success": True, "message": "获得 5 鸡腿"}))
        else:
            st, txt = 200, "{}"
        return {"status": st, "text": txt}


class NoCurl:
    def request(self, *a, **k):
        raise AssertionError("nodeseek 主站请求不应再走 curl_cffi")


class BlockTests(unittest.TestCase):
    def setUp(self):
        self._orig = (core.CLIENT, core._BROWSER_FETCH)
        core.CLIENT = NoCurl()
        core._IP_BLOCKED_AT = 0.0

    def tearDown(self):
        core.CLIENT, core._BROWSER_FETCH = self._orig
        core._IP_BLOCKED_AT = 0.0

    def _use(self, browser):
        core.set_browser_fetch(browser)
        return browser

    def test_requests_go_through_browser_with_cookie_split_out(self):
        b = self._use(Browser(ledger=ledger_empty))
        out = core.checkin("ns=1", lucky=True)
        self.assertEqual(out.result, core.OK)
        methods = [(c[0], c[1]) for c in b.calls]
        self.assertEqual(methods.count(("POST", "attendance")), 1)        # POST 只发一次
        post = next(c for c in b.calls if c[0] == "POST")
        self.assertEqual(post[2], "ns=1")                                 # Cookie 单独交给浏览器上下文
        self.assertNotIn("cookie", {k.lower() for k in post[3]})          # 不塞进 fetch 请求头
        self.assertEqual(post[4], "{}")

    def test_already_signed_never_posts(self):
        b = self._use(Browser())
        self.assertEqual(core.checkin("ns=1", lucky=False).result, core.ALREADY)
        self.assertNotIn("POST", [c[0] for c in b.calls])

    def test_ip_blocked_is_not_cookie_invalid(self):
        b = self._use(Browser("ip_blocked"))
        out = core.checkin("ns=1", lucky=False)
        self.assertEqual(out.result, core.BLOCKED)
        self.assertIsNone(out.cookie_valid)                               # 不能把 Cookie 判成失效
        self.assertNotIn("POST", [c[0] for c in b.calls])
        self.assertTrue(core.ip_blocked())

    def test_account_challenged_means_cookie_invalid(self):
        self._use(Browser("account_challenged"))
        out = core.checkin("ns=1", lucky=False)
        self.assertEqual(out.result, core.INVALID)
        self.assertFalse(out.cookie_valid)
        self.assertFalse(core.ip_blocked())

    def test_browser_down_is_error_without_post(self):
        b = self._use(Browser("down"))
        out = core.checkin("ns=1", lucky=False)
        self.assertEqual(out.result, core.ERROR)
        self.assertNotIn("POST", [c[0] for c in b.calls])

    def test_success_clears_block_flag(self):
        self._use(Browser("ip_blocked"))
        core.checkin("ns=1", lucky=False)
        self.assertTrue(core.ip_blocked())
        self._use(Browser())
        core.checkin("ns=1", lucky=False)
        self.assertFalse(core.ip_blocked())

    def test_other_hosts_still_use_curl(self):
        self._use(Browser())
        self.assertIsNone(core._via_browser("GET", "https://rss.nodeseek.com/", {}, None, 10))

    def test_no_browser_configured_falls_back_to_curl(self):
        self._use(lambda *a: None)
        self.assertIsNone(core._via_browser("GET", "https://www.nodeseek.com/x", {}, None, 10))


class ServiceBlockedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        self.aid = self.store.add_account(label="号", username="u", password="pw", cookie="ns=1",
                                          mode="fixed", tg_bot_token="1:x", tg_chat_id="1")
        self.store.update_account(self.aid, {"tg_enabled": 1, "cookie_ok": 1})

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, trigger):
        blocked = core.Outcome(result=core.BLOCKED, message=core.BLOCKED_MSG, lucky=False, cookie_valid=None)
        with mock.patch.object(core, "checkin", return_value=blocked), \
                mock.patch.object(core, "login") as login, \
                mock.patch.object(service.solvers, "solver_ready", return_value=True), \
                mock.patch.object(service, "_notify_account", return_value="9") as note:
            out = service.run_account(self.store, self.aid, trigger=trigger)
        return out, login, note

    def test_blocked_keeps_cookie_and_never_relogins(self):
        out, login, note = self._run("schedule")
        self.assertEqual(out["result"], "blocked")
        self.assertFalse(login.called)
        self.assertEqual(self.store.get_account(self.aid)["cookie_ok"], 1)
        self.assertIn("自动重试", out["message"])
        self.assertTrue(note.called)

    def test_retry_is_silent(self):
        _out, _login, note = self._run("blocked_retry")
        self.assertFalse(note.called)


class SchedulerRetryTests(unittest.TestCase):
    def test_after_run_schedules_only_blocked_and_stops_at_max(self):
        s = sch.PanelScheduler.__new__(sch.PanelScheduler)
        s.sched = mock.Mock()
        s._after_run([{"id": 1, "result": "blocked"}, {"id": 2, "result": "success"}])
        kw = s.sched.add_job.call_args.kwargs
        self.assertEqual(kw["args"], [[1], 1])
        s.sched.reset_mock()
        s._after_run([{"id": 1, "result": "blocked"}], attempt=service.BLOCKED_RETRY_MAX)
        self.assertFalse(s.sched.add_job.called)
        s._after_run([{"id": 2, "result": "success"}])
        self.assertFalse(s.sched.add_job.called)


if __name__ == "__main__":
    unittest.main()
