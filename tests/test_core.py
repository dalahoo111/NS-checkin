"""离线夹具测试：不联网、不接触真实 NodeSeek。

覆盖用户明确关心的语义：
1. 流水已显示今日签到 → 绝不重复 POST。
2. 正常签到成功。
3. POST 403 但流水确认已入账 → 判成功（歧义结果不瞎重试）。
4. POST 403 且流水无记录 → 判 Cookie 失效。
5. 只读流水就返回未登录 → Cookie 失效，且不发 POST。
6. 流水接口网络异常 → 主动放弃签到（不做盲目 POST）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402
from nscheckin import store as store_mod  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")


def ledger_ok(rows):
    return (200, json.dumps({"success": True, "data": rows}))


def today_row(amount=5, desc="签到收益 鸡腿"):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [amount, 100, desc, ts]


def yesterday_row(amount=5, desc="签到收益 鸡腿"):
    from datetime import timedelta

    ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [amount, 100, desc, ts]


class FakeClient:
    def __init__(self, plan: dict[str, list]) -> None:
        self.plan = {k: list(v) for k, v in plan.items()}
        self.calls: list[tuple[str, str]] = []

    @staticmethod
    def _key(url: str) -> str:
        if "attendance" in url:
            return "attendance"
        if "/api/account/credit/" in url:
            return "ledger"
        if "signIn" in url:
            return "login"
        return url

    def request(self, method, url, *, headers=None, json_data=None, timeout=25, impersonate="chrome"):
        key = self._key(url)
        self.calls.append((method, key))
        if key not in self.plan or not self.plan[key]:
            raise AssertionError(f"未预期的请求: {method} {url}")
        item = self.plan[key][0]
        if isinstance(item, Exception):
            self.plan[key][0] = item  # 保留，模拟持续不通
            raise item
        self.plan[key].pop(0)
        status, body = item
        return core.Resp(status, body)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self._orig = core.CLIENT
        self._orig_candidates = core.IMPERSONATE_CANDIDATES
        # 指纹轮换是独立议题，这里固定单一指纹以保证用例确定性
        core.IMPERSONATE_CANDIDATES = ("chrome",)
        core._IMPERSONATE_CACHE = None

    def tearDown(self):
        core.CLIENT = self._orig
        core.IMPERSONATE_CANDIDATES = self._orig_candidates
        core._IMPERSONATE_CACHE = None

    def _use(self, plan):
        fake = FakeClient(plan)
        core.CLIENT = fake
        return fake

    # ---- 解析 ----
    def test_parse_attendance_success(self):
        self.assertEqual(core.parse_attendance(200, json.dumps({"success": True, "message": "获得 5 鸡腿"})),
                         (core.OK, "获得 5 鸡腿"))

    def test_parse_attendance_already(self):
        result, msg = core.parse_attendance(200, json.dumps({"success": False, "message": "您已完成签到"}))
        self.assertEqual(result, core.ALREADY)

    def test_parse_attendance_403_challenge(self):
        result, _ = core.parse_attendance(403, "<html>Just a moment...</html>")
        self.assertEqual(result, core.FORBIDDEN)

    def test_parse_attendance_non_json(self):
        result, _ = core.parse_attendance(502, "<html>bad gateway</html>")
        self.assertEqual(result, core.ERROR)

    def test_parse_ledger_both_shapes(self):
        list_shape = {"success": True, "data": [[5, 10, "签到收益 鸡腿", "2026-10-15T01:00:00Z"]]}
        dict_shape = {"success": True, "data": [{"amount": 3, "description": "签到收益 鸡腿", "timestamp": "2026-10-15T01:00:00Z"}]}
        self.assertEqual(core.parse_ledger(list_shape)[0]["amount"], 5)
        self.assertEqual(core.parse_ledger(dict_shape)[0]["amount"], 3)

    def test_timezone_conversion(self):
        dt = core.to_shanghai("2026-10-15T01:00:00Z")
        self.assertEqual(dt.strftime("%Y-%m-%d %H:%M"), "2026-10-15 09:00")

    # ---- 幂等 ----
    def test_no_post_when_already_signed(self):
        fake = self._use({"ledger": [ledger_ok([today_row()])]})
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.ALREADY)
        self.assertTrue(outcome.confirmed)
        self.assertNotIn(("POST", "attendance"), fake.calls)

    def test_normal_success(self):
        fake = self._use({
            "ledger": [ledger_ok([])],
            "attendance": [(200, json.dumps({"success": True, "message": "签到成功，获得 5 鸡腿"}))],
        })
        outcome = core.checkin("cookie=1", lucky=True)
        self.assertEqual(outcome.result, core.OK)
        self.assertIn(("POST", "attendance"), fake.calls)

    def test_ambiguous_403_confirmed_by_ledger(self):
        fake = self._use({
            "ledger": [ledger_ok([]), ledger_ok([today_row()])],
            "attendance": [(403, "<html>Just a moment...</html>")],
        })
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.OK)
        self.assertTrue(outcome.confirmed)
        self.assertEqual(len([c for c in fake.calls if c[0] == "POST"]), 1, "歧义结果不得重复 POST")

    def test_ambiguous_403_not_in_ledger_is_cookie_problem(self):
        self._use({
            "ledger": [ledger_ok([]), ledger_ok([])],
            "attendance": [(403, "<html>Just a moment...</html>")],
        })
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.INVALID)
        self.assertFalse(outcome.cookie_valid)

    def test_ledger_says_invalid_no_post(self):
        fake = self._use({"ledger": [(403, "<html>Just a moment...</html>")]})
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.INVALID)
        self.assertNotIn(("POST", "attendance"), fake.calls)

    def test_ledger_network_error_aborts(self):
        fake = self._use({"ledger": [ConnectionError("dns fail")]})
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.ERROR)
        self.assertIn("放弃签到", outcome.message)
        self.assertNotIn(("POST", "attendance"), fake.calls)

    def test_no_cookie(self):
        self._use({})
        outcome = core.checkin("", lucky=False)
        self.assertEqual(outcome.result, core.INVALID)

    def test_fingerprint_fallback_on_read_only_request(self):
        """只读请求允许换指纹：首个 403 挑战、第二个成功。"""
        core.IMPERSONATE_CANDIDATES = ("chrome", "firefox")
        fake = self._use({"ledger": [(403, "<html>Just a moment...</html>"), ledger_ok([today_row()])]})
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.ALREADY)
        self.assertEqual([c for c in fake.calls if c[0] == "GET"], [("GET", "ledger")] * 2)

    def test_attendance_post_never_repeats_across_fingerprints(self):
        """变更接口即使遇到 403 挑战也只发一次。"""
        core.IMPERSONATE_CANDIDATES = ("chrome", "firefox", "safari18_0")
        fake = self._use({
            "ledger": [ledger_ok([]), ledger_ok([])],
            "attendance": [(403, "<html>Just a moment...</html>")],
        })
        outcome = core.checkin("cookie=1", lucky=False)
        self.assertEqual(outcome.result, core.INVALID)
        posts = [c for c in fake.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1, f"签到 POST 必须只发一次，实际 {len(posts)} 次")


class StoreTests(unittest.TestCase):
    def test_encryption_round_trip_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store_mod.Store(os.path.join(tmp, "t.db"), os.path.join(tmp, "k.key"))
            acc_id = st.add_account(
                label="主号", username="demo_user", password="p@ss", cookie="cf_clearance=abc",
                mode="lucky", tg_bot_token="123:ABC", tg_chat_id="999", tg_enabled=True,
            )
            secrets_map = st.account_secrets(acc_id)
            self.assertEqual(secrets_map["password"], "p@ss")
            self.assertEqual(secrets_map["cookie"], "cf_clearance=abc")
            self.assertEqual(secrets_map["tg_bot_token"], "123:ABC")

            with open(os.path.join(tmp, "t.db"), "rb") as fh:
                raw = fh.read()
            self.assertNotIn(b"p@ss", raw, "密码不得明文落库")
            self.assertNotIn(b"cf_clearance=abc", raw, "Cookie 不得明文落库")
            self.assertNotIn(b"123:ABC", raw, "Bot Token 不得明文落库")

            mode = oct(os.stat(os.path.join(tmp, "k.key")).st_mode & 0o777)
            self.assertEqual(mode, "0o600", "主密钥权限必须是 0600")

            acc = st.get_account(acc_id)
            self.assertEqual(acc["mode"], "lucky")

    def test_password_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = store_mod.Store(os.path.join(tmp, "t.db"), os.path.join(tmp, "k.key"))
            self.assertFalse(st.admin_set())
            st.set_admin_password("hunter2hunter2")
            self.assertTrue(st.admin_set())
            self.assertTrue(st.check_admin_password("hunter2hunter2"))
            self.assertFalse(st.check_admin_password("wrong"))


class SchedulerTests(unittest.TestCase):
    def test_target_passed_logic(self):
        from nscheckin import scheduler as sch

        self.assertTrue(sch.PanelScheduler._target_passed({"schedule_mode": "fixed", "fixed_time": "00:01"}))
        self.assertFalse(sch.PanelScheduler._target_passed({"schedule_mode": "fixed", "fixed_time": "23:59"}))

    def test_hhmm_parse_fallback(self):
        from nscheckin import scheduler as sch

        self.assertEqual(sch._parse_hhmm("07:05", (9, 0)), (7, 5))
        self.assertEqual(sch._parse_hhmm("garbage", (9, 0)), (9, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
