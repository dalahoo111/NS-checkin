"""三种登录方式测试（2026-10-15 重构：去掉裸 Cookie，改为三通道 + 按需二次验证）。

契约来源全部是真实前端实测（非推测）：
- 密码：POST /api/account/signIn {username,password} + x-captcha-*，可能返回 need2FA
- 邮箱：POST /api/email 发码（需打码）→ POST /api/account/emailSignIn {email,code}
- 短信：GET /api/sms-challenge/phone/<手机号>?code=<4位> 轮询 → POST /api/account/smsSignIn {phone,code}
        挑战码**由客户端生成**，用户需用该手机号把 nodeseek<码> 发到上游号码（反向验证，无需打码）

本文件钉死的行为：
1. 短信请求的 URL / body / 头（不得混入 x-captcha-*，也不得漏掉 code）；
2. 挑战码只存在内存、按账号隔离、用完即弃；
3. 只有密码通道会自动续期，邮箱/短信通道必须给出可执行的人工提示（绝不假装自动完成）；
4. 老库升级后自动获得 login_mode / phone 两列且默认走密码通道。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402
from nscheckin import service  # noqa: E402
from nscheckin.store import Store, normalize_login_mode  # noqa: E402

PHONE = "+8613800138000"


class FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    def json(self):
        return self._payload


def _no_captcha(headers) -> bool:
    low = {k.lower() for k in headers}
    return "x-captcha-token" not in low and "x-captcha-source" not in low


# --------------------------------------------------------------------------- core 契约
class TestSmsContract(unittest.TestCase):
    def test_code_shape_and_sms_text(self):
        for _ in range(50):
            code = core.sms_new_code()
            self.assertEqual(len(code), 4)
            self.assertTrue(code.isdigit(), code)
        self.assertEqual(core.sms_text("1234"), "nodeseek1234")
        self.assertEqual(core.SMS_RECEIVER, "+1 6027538623")
        self.assertEqual((core.SMS_POLL_TIMES, core.SMS_POLL_INTERVAL), (12, 5))

    def test_check_url_method_and_headers(self):
        calls = []

        def fake(method, url, *, headers, json_data=None, timeout=25, impersonate="chrome"):
            calls.append({"method": method, "url": url, "headers": headers, "data": json_data})
            return FakeResp(200, {"success": True, "timeout": 77})

        with mock.patch.object(core.CLIENT, "request", side_effect=fake):
            passed, _msg, ttl = core.sms_check(PHONE, "1234")
        self.assertTrue(passed)
        self.assertEqual(ttl, 77)
        self.assertEqual(calls[0]["method"], "GET")
        self.assertEqual(
            calls[0]["url"], "https://www.nodeseek.com/api/sms-challenge/phone/+8613800138000?code=1234"
        )
        self.assertIsNone(calls[0]["data"], "轮询是 GET，不应带 body")
        self.assertTrue(_no_captcha(calls[0]["headers"]), "短信轮询不需要打码头")

    def test_check_reports_not_passed_yet(self):
        with mock.patch.object(
            core.CLIENT, "request", side_effect=lambda *a, **k: FakeResp(200, {"success": False})
        ):
            passed, _msg, ttl = core.sms_check(PHONE, "1234")
        self.assertFalse(passed)
        self.assertEqual(ttl, 0)

    def test_check_without_phone_short_circuits(self):
        with mock.patch.object(core.CLIENT, "request") as fn:
            passed, msg, _ttl = core.sms_check("", "1234")
        self.assertFalse(passed)
        self.assertIn("手机号", msg)
        fn.assert_not_called()

    def test_signin_body_and_cookie(self):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append({"url": url, "data": data, "headers": headers})
            return FakeResp(200, {"success": True}), "ns=sms-cookie"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake):
            res = core.sms_signin(PHONE, "1234")
        self.assertTrue(res.ok)
        self.assertEqual(res.cookie, "ns=sms-cookie")
        self.assertEqual(calls[0]["url"], "https://www.nodeseek.com/api/account/smsSignIn")
        self.assertEqual(calls[0]["data"], {"phone": PHONE, "code": "1234"})
        self.assertTrue(_no_captcha(calls[0]["headers"]), "短信登录不需要打码头")

    def test_signin_requires_phone_and_code(self):
        with mock.patch.object(core.CLIENT, "login_request") as fn:
            res = core.sms_signin(PHONE, "  ")
        self.assertFalse(res.ok)
        fn.assert_not_called()


# --------------------------------------------------------------------------- service 编排
class TestSmsService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        # 挑战码是进程内存态：测试之间必须清空，否则不同库里同 id 的账号会互相串码
        service._SMS_CHALLENGES.clear()

    def tearDown(self):
        service._SMS_CHALLENGES.clear()
        self.tmp.cleanup()

    def _account(self, *, phone: str = PHONE) -> int:
        return self.store.add_account(label="测试号", login_mode="sms", phone=phone, mode="fixed")

    def test_start_requires_phone(self):
        acc_id = self._account(phone="")
        out = service.sms_start(self.store, acc_id)
        self.assertFalse(out["ok"])
        self.assertIn("手机号", out["message"])

    def test_start_returns_full_guide(self):
        acc_id = self._account()
        out = service.sms_start(self.store, acc_id)
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(out["code"]), 4)
        self.assertEqual(out["sms_text"], "nodeseek" + out["code"])
        self.assertEqual(out["receiver"], core.SMS_RECEIVER)
        self.assertEqual(out["phone"], PHONE)
        self.assertEqual((out["poll_times"], out["poll_interval"]), (12, 5))

    def test_check_without_start_asks_restart(self):
        acc_id = self._account()
        out = service.sms_check(self.store, acc_id)
        self.assertFalse(out["ok"])
        self.assertTrue(out["need_restart"], out)

    def test_check_waits_until_upstream_sees_the_sms(self):
        acc_id = self._account()
        service.sms_start(self.store, acc_id)
        with mock.patch.object(core, "sms_check", return_value=(False, "还没收到", 0)):
            out = service.sms_check(self.store, acc_id)
        self.assertFalse(out["ok"])
        self.assertTrue(out["waiting"])
        self.assertIn("还没收到", out["message"])
        self.assertEqual(self.store.get_account(acc_id)["cookie_ok"], 0)

    def test_check_passed_stores_verified_cookie_then_burns_challenge(self):
        acc_id = self._account()
        service.sms_start(self.store, acc_id)
        with mock.patch.object(core, "sms_check", return_value=(True, "", 100)), mock.patch.object(
            core, "sms_signin", return_value=core.SubmitResult(cookie="ns=sms")
        ), mock.patch.object(service.core, "signed_today", return_value=(["x"], "valid", "")):
            out = service.sms_check(self.store, acc_id)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["ttl"], 100)
        self.assertEqual(self.store.account_secrets(acc_id)["cookie"], "ns=sms")
        self.assertEqual(self.store.get_account(acc_id)["cookie_ok"], 1)
        self.assertTrue(service.sms_check(self.store, acc_id)["need_restart"], "挑战码必须用完即弃")

    def test_signin_failure_does_not_claim_success(self):
        acc_id = self._account()
        service.sms_start(self.store, acc_id)
        with mock.patch.object(core, "sms_check", return_value=(True, "", 100)), mock.patch.object(
            core, "sms_signin", return_value=core.SubmitResult(message="手机号未绑定")
        ):
            out = service.sms_check(self.store, acc_id)
        self.assertFalse(out["ok"])
        self.assertIn("手机号未绑定", out["message"])
        self.assertEqual(self.store.get_account(acc_id)["cookie_ok"], 0)

    def test_challenge_code_is_per_account(self):
        a = self._account()
        b = self._account()
        out_a = service.sms_start(self.store, a)
        out_b = service.sms_start(self.store, b)
        seen = []

        def fake(phone, code):
            seen.append(code)
            return False, "", 0

        with mock.patch.object(core, "sms_check", side_effect=fake):
            service.sms_check(self.store, a)
            service.sms_check(self.store, b)
        self.assertEqual(seen, [out_a["code"], out_b["code"]])
        self.assertNotEqual(out_a["code"], out_b["code"])


# --------------------------------------------------------------------------- 续期策略
class TestModeAwareRenew(unittest.TestCase):
    """只有密码通道能无人值守续期；另外两种必须给出人工可执行提示。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))

    def tearDown(self):
        self.tmp.cleanup()

    def _mk(self, login_mode: str, *, username: str = "u", phone: str = "") -> int:
        return self.store.add_account(
            label="测试号",
            username=username,
            login_mode=login_mode,
            phone=phone,
            password="pw",
            cookie="ns=old",
            mode="fixed",
        )

    @staticmethod
    def _invalid() -> core.Outcome:
        return core.Outcome(result=core.INVALID, message="Cookie 已失效", lucky=False, cookie_valid=False)

    def test_password_mode_still_auto_relogins(self):
        acc_id = self._mk("password")
        good = core.Outcome(result=core.OK, message="签到成功", lucky=False, cookie_valid=True)
        with mock.patch.object(service.solvers, "solver_ready", return_value=True), mock.patch.object(
            service.solvers, "build_solver", return_value=object()
        ), mock.patch.object(core, "login", return_value=("ns=new", "")) as login_fn, mock.patch.object(
            core, "checkin", side_effect=[self._invalid(), good]
        ):
            out = service.run_account(self.store, acc_id)
        self.assertTrue(login_fn.called, "密码通道应自动登录续期")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.store.account_secrets(acc_id)["cookie"], "ns=new")

    def test_email_mode_never_auto_relogins_and_says_what_to_do(self):
        acc_id = self._mk("email", username="a@b.com")
        with mock.patch.object(service.solvers, "solver_ready", return_value=True), mock.patch.object(
            core, "login"
        ) as login_fn, mock.patch.object(core, "checkin", return_value=self._invalid()):
            out = service.run_account(self.store, acc_id)
        login_fn.assert_not_called()
        self.assertIn("邮箱验证码", out["message"])
        self.assertIn("发送邮箱验证码", out["message"])

    def test_sms_mode_points_to_sms_login_button(self):
        acc_id = self._mk("sms", phone=PHONE)
        with mock.patch.object(core, "checkin", return_value=self._invalid()), mock.patch.object(
            core, "login"
        ) as login_fn:
            out = service.run_account(self.store, acc_id)
        login_fn.assert_not_called()
        self.assertIn("短信验证登录", out["message"])

    def test_password_mode_without_solver_explains_why(self):
        acc_id = self._mk("password")
        with mock.patch.object(service.solvers, "solver_ready", return_value=False), mock.patch.object(
            core, "checkin", return_value=self._invalid()
        ):
            out = service.run_account(self.store, acc_id)
        self.assertIn("打码", out["message"])

    def test_invalid_cookie_marks_account_needing_relogin(self):
        acc_id = self._mk("email", username="a@b.com")
        with mock.patch.object(core, "checkin", return_value=self._invalid()):
            service.run_account(self.store, acc_id)
        self.assertEqual(self.store.get_account(acc_id)["cookie_ok"], 0)


# --------------------------------------------------------------------------- 数据模型
OLD_ACCOUNTS_SCHEMA = """
CREATE TABLE accounts (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  label             TEXT    NOT NULL DEFAULT '',
  username          TEXT    NOT NULL DEFAULT '',
  password_enc      BLOB,
  cookie_enc        BLOB,
  cookie_updated_at TEXT,
  cookie_ok         INTEGER NOT NULL DEFAULT 0,
  mode              TEXT    NOT NULL DEFAULT 'fixed',
  enabled           INTEGER NOT NULL DEFAULT 1,
  tg_enabled        INTEGER NOT NULL DEFAULT 0,
  tg_only_fail      INTEGER NOT NULL DEFAULT 0,
  tg_bot_token_enc  BLOB,
  tg_chat_id        TEXT    NOT NULL DEFAULT '',
  note              TEXT    NOT NULL DEFAULT '',
  created_at        TEXT
);
"""


class TestStoreMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dbfile = os.path.join(self.tmp.name, "old.db")
        conn = sqlite3.connect(self.dbfile)
        conn.executescript(OLD_ACCOUNTS_SCHEMA)
        conn.execute(
            "INSERT INTO accounts (label, username, cookie_ok, mode, created_at)"
            " VALUES ('老账号', 'old-user', 1, 'fixed', '2026-01-01 00:00:00')"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_db_gains_login_mode_and_phone(self):
        store = Store(self.dbfile, os.path.join(self.tmp.name, "k.key"))
        conn = sqlite3.connect(self.dbfile)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        conn.close()
        self.assertIn("login_mode", cols)
        self.assertIn("phone", cols)

        acc = store.list_accounts()[0]
        self.assertEqual(acc["label"], "老账号", "迁移不得丢数据")
        self.assertEqual(acc["login_mode"], "password", "老账号默认按密码通道处理")
        self.assertEqual(acc["phone"], "")

    def test_migration_is_idempotent(self):
        Store(self.dbfile, os.path.join(self.tmp.name, "k.key"))
        Store(self.dbfile, os.path.join(self.tmp.name, "k.key"))  # 再开一次不得报错
        store = Store(self.dbfile, os.path.join(self.tmp.name, "k.key"))
        self.assertEqual(len(store.list_accounts()), 1)

    def test_normalize_login_mode(self):
        self.assertEqual(normalize_login_mode("sms"), "sms")
        self.assertEqual(normalize_login_mode(" EMAIL "), "email")
        self.assertEqual(normalize_login_mode("password"), "password")
        for bad in ("", None, "cookie", "totp", "xxx"):
            self.assertEqual(normalize_login_mode(bad), "password")


if __name__ == "__main__":
    unittest.main(verbosity=2)
