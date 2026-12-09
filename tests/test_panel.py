"""面板接口测试：真起 Flask test client，打真实路由。

本文件的作用就是把「接口 500 / 鉴权漏掉 / CSRF 失效 / 明文回显」这类
只有跑起来才暴露的问题挡在部署之前。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402
from nscheckin import panel  # noqa: E402
from nscheckin.store import Store  # noqa: E402


class FakeScheduler:
    def __init__(self):
        self.reloads = 0

    def describe(self):
        return {"mode": "fixed", "desc": "每天 09:30", "jobs": [{"id": "daily", "next": "2026-10-16 09:30:00"}]}

    def reload(self):
        self.reloads += 1


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        self.store.set_admin_password("SmokeTest#2026")
        self.sched = FakeScheduler()
        app = panel.create_app(self.store, self.sched)
        app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def login(self):
        resp = self.client.post("/login", data={"password": "SmokeTest#2026"})
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as sess:
            return sess["csrf"]

    # ---- 鉴权 ----
    def test_index_requires_login(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    def test_api_requires_login(self):
        self.assertEqual(self.client.get("/api/state").status_code, 401)

    def test_wrong_password_denied(self):
        resp = self.client.post("/login", data={"password": "nope"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("口令不正确", resp.get_data(as_text=True))

    def test_healthz_open(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        # 监控要靠这个字段区分「进程活着」和「排程真的加载了」
        self.assertIn("scheduler", data)
        self.assertIn(data["scheduler"], ("ready", "not-ready"))
        # 私信桥单独监控用 "bridge":"up"；测试进程里没启动桥 → off
        self.assertIn(data["bridge"], ("up", "down", "off"))
        self.assertIn("bridge_detail", data)

    # ---- 状态接口（曾因缺 import 直接 500）----
    def test_state_endpoint_works(self):
        self.login()
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["accounts"], [])
        self.assertIn("settings", data)
        self.assertIn("schedule", data)

    # ---- CSRF ----
    def test_post_without_csrf_rejected(self):
        self.login()
        resp = self.client.post("/api/accounts", data={"label": "x", "username": "y"})
        self.assertEqual(resp.status_code, 400)

    # ---- 账号 CRUD + 不泄漏明文 ----
    def test_account_crud_and_no_plaintext_leak(self):
        csrf = self.login()
        resp = self.client.post(
            "/api/accounts",
            data={
                "label": "主号",
                "username": "demo_user",
                "password": "SecretPW123",
                "mode": "lucky",
                "tg_bot_token": "123456:AAEEzz",
                "tg_chat_id": "123456789",
                "tg_enabled": "1",
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        acc_id = resp.get_json()["id"]

        raw = self.client.get("/api/state").get_data(as_text=True)
        self.assertNotIn("SecretPW123", raw)
        self.assertNotIn("AAEEzz", raw)

        data = self.client.get("/api/state").get_json()
        acc = data["accounts"][0]
        self.assertEqual(acc["mode"], "lucky")
        self.assertTrue(acc["has_password"])
        self.assertTrue(acc["has_tg_token"])
        self.assertFalse(acc["has_cookie"])

        # 编辑：密文字段留空表示不修改
        resp = self.client.post(
            f"/api/accounts/{acc_id}",
            data={"label": "主号2", "username": "demo_user", "password": "", "mode": "fixed"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        acc = self.client.get("/api/state").get_json()["accounts"][0]
        self.assertEqual(acc["label"], "主号2")
        self.assertEqual(acc["mode"], "fixed")
        self.assertTrue(acc["has_password"], "留空不得清掉已存密码")

        # 删除
        resp = self.client.post(f"/api/accounts/{acc_id}/delete", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get("/api/state").get_json()["accounts"], [])

    # ---- 设置 ----
    def test_settings_save_and_reschedule(self):
        csrf = self.login()
        resp = self.client.post(
            "/api/settings",
            data={
                "schedule_mode": "window",
                "window_start": "08:30",
                "window_end": "20:00",
                "fixed_time": "09:30",
                "solver_type": "yescaptcha",
                "solver_base": "",
                "solver_client_key": "key-abc",
                "catch_up": "1",
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.sched.reloads, 1)
        s = self.store.all_settings()
        self.assertEqual(s["schedule_mode"], "window")
        self.assertEqual(s["window_start"], "08:30")
        # 密钥加密存储，明文不得出现在 settings 表里
        self.assertEqual(self.store.get_secret("solver_client_key"), "key-abc")
        self.assertNotEqual(self.store.get("solver_client_key"), "key-abc")

    def test_admin_password_change_requires_current(self):
        csrf = self.login()
        resp = self.client.post(
            "/api/admin-password",
            data={"current_password": "wrong", "new_password": "BrandNewPass99"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            "/api/admin-password",
            data={"current_password": "SmokeTest#2026", "new_password": "BrandNewPass99"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.store.check_admin_password("BrandNewPass99"))


    # ---- 登录通道端点（邮箱验证码 + 2FA，2026-10-15 新增）----
    def _create_account(self, csrf) -> int:
        resp = self.client.post(
            "/api/accounts",
            data={"label": "测试号", "username": "someone@example.com", "password": "pw", "mode": "fixed"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        return self.store.list_accounts()[0]["id"]

    def test_login_endpoints_require_csrf(self):
        self.login()
        for path in ("email-code", "email-login", "otp", "sms-start", "sms-check"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(f"/api/accounts/1/{path}").status_code, 400)

    def test_sms_endpoints_passthrough(self):
        csrf = self.login()
        acc_id = self._create_account(csrf)
        start = {"ok": True, "code": "1234", "sms_text": "nodeseek1234", "receiver": core.SMS_RECEIVER}
        with mock.patch("nscheckin.service.sms_start", return_value=start) as s_fn:
            resp = self.client.post(f"/api/accounts/{acc_id}/sms-start", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["sms_text"], "nodeseek1234")
        self.assertEqual(s_fn.call_args[0][1], acc_id)

        with mock.patch("nscheckin.service.sms_check", return_value={"ok": False, "waiting": True}) as c_fn:
            resp = self.client.post(f"/api/accounts/{acc_id}/sms-check", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["waiting"])
        self.assertEqual(c_fn.call_args[0][1], acc_id)

    # ---- 三种登录方式：身份字段校验 + 裸 Cookie 模式已移除 ----
    def test_login_mode_fields_validated(self):
        csrf = self.login()
        cases = [
            ({"label": "x", "login_mode": "password", "username": "u"}, "密码"),
            ({"label": "x", "login_mode": "email", "username": "not-an-email"}, "邮箱"),
            ({"label": "x", "login_mode": "sms"}, "手机号"),
        ]
        for data, keyword in cases:
            with self.subTest(mode=data["login_mode"]):
                resp = self.client.post("/api/accounts", data=data, headers={"X-CSRF-Token": csrf})
                self.assertEqual(resp.status_code, 400)
                self.assertIn(keyword, resp.get_json()["message"])
        self.assertEqual(self.store.list_accounts(), [])

    def test_sms_account_roundtrip(self):
        csrf = self.login()
        resp = self.client.post(
            "/api/accounts",
            data={"label": "短信号", "login_mode": "sms", "phone": "+8613800138000", "mode": "fixed"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        acc = self.client.get("/api/state").get_json()["accounts"][0]
        self.assertEqual(acc["login_mode"], "sms")
        self.assertEqual(acc["phone"], "+8613800138000")
        self.assertFalse(acc["has_cookie"], "新建短信账号不应有任何 Cookie")

    def test_raw_cookie_field_is_gone(self):
        """用户要求去掉裸 Cookie 模式：即使表单塞 cookie，也不得入库。"""
        csrf = self.login()
        resp = self.client.post(
            "/api/accounts",
            data={
                "label": "老的cookie号",
                "login_mode": "password",
                "username": "u",
                "password": "pw",
                "cookie": "ns=pretend-i-am-logged-in",
            },
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        acc_id = self.store.list_accounts()[0]["id"]
        self.assertFalse(self.store.get_account(acc_id)["cookie_ok"])
        self.assertFalse(self.store.account_secrets(acc_id)["cookie"])
        # 编辑接口同样不得接受 cookie
        resp = self.client.post(
            f"/api/accounts/{acc_id}",
            data={"label": "改", "cookie": "ns=again", "cookie_ok": "1"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.store.account_secrets(acc_id)["cookie"])
        self.assertNotIn("pretend-i-am-logged-in", self.client.get("/api/state").get_data(as_text=True))

    def test_switching_mode_requires_matching_identity(self):
        """把账号从密码改成短信，必须带上手机号，否则拒绝（避免建出永远登不上的账号）。"""
        csrf = self.login()
        acc_id = self._create_account(csrf)
        resp = self.client.post(
            f"/api/accounts/{acc_id}",
            data={"login_mode": "sms"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.store.get_account(acc_id)["login_mode"], "password")

    def test_email_code_endpoint_passthrough(self):
        csrf = self.login()
        acc_id = self._create_account(csrf)
        payload = {"ok": True, "message": "验证码已发送", "email": "someone@example.com"}
        with mock.patch("nscheckin.service.send_email_code", return_value=payload) as fn:
            resp = self.client.post(f"/api/accounts/{acc_id}/email-code", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])
        self.assertEqual(fn.call_args[0][1], acc_id)

    def test_email_login_receives_stripped_code(self):
        csrf = self.login()
        acc_id = self._create_account(csrf)
        with mock.patch("nscheckin.service.email_login", return_value={"ok": True, "message": "登录成功"}) as fn:
            resp = self.client.post(
                f"/api/accounts/{acc_id}/email-login",
                data={"code": " 123456 "},
                headers={"X-CSRF-Token": csrf},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(fn.call_args[0][1:], (acc_id, "123456"))

    def test_otp_endpoint_receives_code_and_session(self):
        csrf = self.login()
        acc_id = self._create_account(csrf)
        with mock.patch("nscheckin.service.otp_login", return_value={"ok": True, "message": "登录成功"}) as fn:
            resp = self.client.post(
                f"/api/accounts/{acc_id}/otp",
                data={"otp_code": "654321", "otp_session": "SESS-1"},
                headers={"X-CSRF-Token": csrf},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(fn.call_args[0][1:], (acc_id, "654321", "SESS-1"))

    def test_relogin_exposes_need2fa_to_frontend(self):
        """前端靠 need2fa / otp_session 决定是否弹出动态码输入框。"""
        csrf = self.login()
        acc_id = self._create_account(csrf)
        with mock.patch(
            "nscheckin.service.relogin",
            return_value={"ok": False, "need2fa": True, "otp_session": "SESS-2", "message": "请输入动态验证码"},
        ):
            resp = self.client.post(f"/api/accounts/{acc_id}/relogin", headers={"X-CSRF-Token": csrf})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["need2fa"])
        self.assertEqual(data["otp_session"], "SESS-2")

    def test_login_actions_are_logged_with_masked_email(self):
        """用户 2026-10-16 反馈「登录失败但记录里查不到」→ 登录类端点必须留痕（邮箱掩码）。"""
        csrf = self.login()
        acc_id = self.store.add_account(label="留痕号", username="u", password="p")
        with mock.patch.object(
            panel.service,
            "relogin",
            return_value={
                "ok": False,
                "need2fa": False,
                "need_email": True,
                "email": "me@example.com",
                "message": "要求继续做邮箱验证：点「发送邮箱验证码」把码发到 me@example.com",
            },
        ), self.assertLogs("nscheckin.service", level="INFO") as cap:
            resp = self.client.post(f"/api/accounts/{acc_id}/relogin", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["need_email"])  # 留痕不改变返回内容
        self.assertIn("stage=need_email", cap.output[0])
        self.assertIn("m***@example.com", cap.output[0])   # 邮箱已掩码
        self.assertNotIn("把码发到 me@example.com", cap.output[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
