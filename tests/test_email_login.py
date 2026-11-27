"""登录通道测试：邮箱验证码登录 + 密码登录的 2FA 第二步。

契约均为 2026-10-15 实测（来源：登录页前端 chunk），此处钉死防止回归：
- 发码 POST /api/email            body {email,mode:"totp",token,source,version}
- 交码 POST /api/account/emailSignIn body {email,code}
- OTP  POST /api/account/signIn   body {otp_code,otp_session}（无 x-captcha-* 头）
- 2FA 响应 success=true 且带 need2FA/otpSession，必须优先于 success 判断
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402
from nscheckin import service  # noqa: E402
from nscheckin.store import Store  # noqa: E402

TOKEN = "1.TOKEN.FOR.TEST"
EMAIL = "someone@example.com"


class FakeSolver:
    def solve(self, *, url, sitekey):
        return TOKEN


class FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    def json(self):
        return self._payload


def _no_captcha(headers):
    low = {k.lower() for k in headers}
    return "x-captcha-token" not in low and "x-captcha-source" not in low


class TestPasswordLogin(unittest.TestCase):
    def _step(self, resp, cookie="c=1"):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append({"url": url, "data": data, "headers": headers})
            return resp, cookie

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome", "chrome110")
        ):
            step = core.login_step("user", "pw", FakeSolver())
        return step, calls

    def test_ok_returns_cookie(self):
        step, calls = self._step(FakeResp(200, {"success": True}))
        self.assertEqual(step.status, "ok")
        self.assertEqual(step.cookie, "c=1")

    def test_plain_success_carrying_session_field_is_not_2fa(self):
        """回归：普通成功即使带了 otpSession 字段也不许弹窗——只认显式 need2FA。"""
        step, _ = self._step(FakeResp(200, {"success": True, "otpSession": "SHOULD-BE-IGNORED"}))
        self.assertEqual(step.status, "ok")
        self.assertEqual(step.cookie, "c=1")

    def test_lowercase_need2fa_supported(self):
        step, _ = self._step(FakeResp(200, {"success": True, "need2fa": True, "otpSession": "S"}))
        self.assertEqual(step.status, "need2fa")

    def test_need2fa_wins_over_success(self):
        """上游在需要 2FA 时同样返回 success=true，若不先判 2FA 会误判为登录成功。"""
        step, calls = self._step(FakeResp(200, {"success": True, "need2FA": True, "otpSession": "SESS-1"}))
        self.assertEqual(step.status, "need2fa")
        self.assertEqual(step.otp_session, "SESS-1")
        self.assertEqual(step.cookie, "")

    def test_wrong_credentials_surface_message(self):
        step, calls = self._step(FakeResp(400, {"success": False, "message": "用户名/邮箱或密码错误"}))
        self.assertEqual(step.status, "error")
        self.assertIn("用户名/邮箱或密码错误", step.message)

    def test_wrapper_reports_need2fa_as_error(self):
        with mock.patch.object(core, "login_step") as step:
            step.return_value = core.LoginStep("need2fa", otp_session="S")
            cookie, err = core.login("u", "p", FakeSolver())
        self.assertIsNone(cookie)
        # 无人值守续期遇到二次验证必须如实报「需人工补码」，且提示两种码源（验证器 / 邮箱）
        self.assertIn("二次验证", err)
        self.assertIn("账号密码登录", err)
        self.assertIn("邮箱", err)


class TestEmailCode(unittest.TestCase):
    def test_send_code_body_and_no_captcha_headers(self):
        resp = FakeResp(200, {"success": True})
        with mock.patch.object(core.CLIENT, "request", return_value=resp) as req:
            ok, msg = core.email_send_code(EMAIL, FakeSolver())
        self.assertTrue(ok)
        args, kwargs = req.call_args
        self.assertEqual((args[0], args[1]), ("POST", core.EMAIL_API))
        self.assertEqual(
            kwargs["json_data"],
            {"email": EMAIL, "mode": "totp", "token": TOKEN, "source": "turnstile", "version": "v3"},
        )
        self.assertTrue(_no_captcha(kwargs["headers"]))

    def test_send_code_propagates_server_message(self):
        with mock.patch.object(
            core.CLIENT, "request", return_value=FakeResp(200, {"success": False, "message": "未发现通过此邮箱注册的账户"})
        ):
            ok, msg = core.email_send_code(EMAIL, FakeSolver())
        self.assertFalse(ok)
        self.assertIn("未发现通过此邮箱注册的账户", msg)

    def test_send_code_needs_email(self):
        with mock.patch.object(core.CLIENT, "request") as req:
            ok, msg = core.email_send_code("not-an-email", FakeSolver())
        self.assertFalse(ok)
        req.assert_not_called()

    def test_email_signin_body_and_cookie(self):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append({"url": url, "data": data, "headers": headers})
            return FakeResp(200, {"success": True}), "ns=abc"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome",)
        ):
            res = core.email_signin(EMAIL, "123456")
        self.assertEqual(res.cookie, "ns=abc")
        self.assertTrue(res.ok)
        self.assertEqual(calls[0]["url"], core.EMAIL_SIGNIN_API)
        self.assertEqual(calls[0]["data"], {"email": EMAIL, "code": "123456"})
        self.assertTrue(_no_captcha(calls[0]["headers"]))

    def test_email_signin_failure(self):
        with mock.patch.object(
            core.CLIENT,
            "login_request",
            side_effect=lambda *a, **k: (FakeResp(200, {"success": False, "message": "邮箱登录失败"}), ""),
        ), mock.patch.object(core, "IMPERSONATE_CANDIDATES", ("chrome",)):
            res = core.email_signin(EMAIL, "000000")
        self.assertFalse(res.ok)
        self.assertIn("邮箱登录失败", res.message)


class TestOtp(unittest.TestCase):
    def test_otp_body_has_session_and_no_captcha(self):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append({"url": url, "data": data, "headers": headers})
            return FakeResp(200, {"success": True}), "ns=xyz"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome",)
        ):
            res = core.otp_signin("654321", "SESS-9")
        self.assertEqual(res.cookie, "ns=xyz")
        self.assertEqual(calls[0]["url"], core.SIGNIN_API)
        self.assertEqual(calls[0]["data"], {"otp_code": "654321", "otp_session": "SESS-9"})
        # 第二步不需要打码：绝不能带 x-captcha-*
        self.assertTrue(_no_captcha(calls[0]["headers"]))

    def test_otp_requires_code_and_session(self):
        with mock.patch.object(core.CLIENT, "login_request") as lr:
            res = core.otp_signin("", "S")
            self.assertFalse(res.ok)
            res = core.otp_signin("123456", "")
            self.assertFalse(res.ok)
            self.assertIn("缺少动态码", res.message)
            lr.assert_not_called()

    def test_otp_failure_message(self):
        with mock.patch.object(
            core.CLIENT,
            "login_request",
            side_effect=lambda *a, **k: (FakeResp(400, {"success": False, "message": "动态码错误"}), ""),
        ), mock.patch.object(core, "IMPERSONATE_CANDIDATES", ("chrome",)):
            res = core.otp_signin("111111", "S")
        self.assertFalse(res.ok)
        self.assertIn("动态码错误", res.message)

    def test_otp_redirect_email_is_reported(self):
        """上游要求转邮箱验证时会回 redirectEmail，必须原样带回面板。"""
        with mock.patch.object(
            core.CLIENT,
            "login_request",
            side_effect=lambda *a, **k: (
                FakeResp(200, {"success": False, "message": "需要邮箱验证", "redirectEmail": "/verify"}),
                "",
            ),
        ), mock.patch.object(core, "IMPERSONATE_CANDIDATES", ("chrome",)):
            res = core.otp_signin("111111", "S")
        self.assertEqual(res.redirect_email, "/verify")

    def test_otp_expired_error_code_is_reported(self):
        with mock.patch.object(
            core.CLIENT,
            "login_request",
            side_effect=lambda *a, **k: (
                FakeResp(200, {"success": False, "message": "验证码已过期", "error": "OTP_EXPIRED_OR_NOT_EXIST"}),
                "",
            ),
        ), mock.patch.object(core, "IMPERSONATE_CANDIDATES", ("chrome",)):
            res = core.otp_signin("111111", "S")
        self.assertEqual(res.error_code, "OTP_EXPIRED_OR_NOT_EXIST")


class TestServiceMapping(unittest.TestCase):
    """service 层把上游信号翻成面板动作（含「不该弹窗」的回归）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        self.store.add_account(label="测试号", username=EMAIL, password="pw", mode="fixed")
        self.acc_id = self.store.list_accounts()[0]["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_solver(self):
        return mock.patch.object(service, "_solver_or_error", return_value=(object(), ""))

    def test_plain_password_success_sets_no_need2fa_flag(self):
        """用户诉求：平常点「账号密码登录」应直接成功，前端不弹输入框。"""
        with self._patch_solver(), mock.patch.object(
            core, "login_step", return_value=core.LoginStep("ok", cookie="ns=ok")
        ), mock.patch.object(service.core, "signed_today", return_value=(["x"], "valid", "")):
            out = service.relogin(self.store, self.acc_id)
        self.assertTrue(out["ok"], out)
        self.assertNotIn("need2fa", out)
        self.assertEqual(self.store.account_secrets(self.acc_id)["cookie"], "ns=ok")
        self.assertEqual(self.store.get_account(self.acc_id)["cookie_ok"], 1)

    def test_need2fa_returns_session_to_frontend(self):
        with self._patch_solver(), mock.patch.object(
            core, "login_step", return_value=core.LoginStep("need2fa", otp_session="SESS-3")
        ):
            out = service.relogin(self.store, self.acc_id)
        self.assertFalse(out["ok"])
        self.assertTrue(out["need2fa"])
        self.assertEqual(out["otp_session"], "SESS-3")

    def test_redirect_email_maps_to_need_email(self):
        with mock.patch.object(
            core, "otp_signin", return_value=core.SubmitResult(message="需要邮箱验证", redirect_email="/verify")
        ):
            out = service.otp_login(self.store, self.acc_id, "123456", "S")
        self.assertFalse(out["ok"])
        self.assertTrue(out["need_email"])
        self.assertIn("发送邮箱验证码", out["message"])

    def test_otp_expired_maps_to_otp_expired(self):
        with mock.patch.object(
            core,
            "otp_signin",
            return_value=core.SubmitResult(message="验证码已过期", error_code="OTP_EXPIRED_OR_NOT_EXIST"),
        ):
            out = service.otp_login(self.store, self.acc_id, "123456", "S")
        self.assertTrue(out["otp_expired"])
        self.assertIn("账号密码登录", out["message"])

    def test_email_login_stores_cookie_on_success(self):
        with mock.patch.object(
            core, "email_signin", return_value=core.SubmitResult(cookie="ns=mail")
        ), mock.patch.object(service.core, "signed_today", return_value=(["x"], "valid", "")):
            out = service.email_login(self.store, self.acc_id, "123456")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.store.account_secrets(self.acc_id)["cookie"], "ns=mail")


class TestEmailAsSecondFactor(unittest.TestCase):
    """用户 2026-10-16 纠正：密码登录的第二次验证**不只有 2FA，也可能是邮箱验证码**。

    钉死四件事：
      ① need2FA 的提示语必须同时覆盖「验证器码」和「邮箱码」，只写 2FA 就是被纠正的错
      ② 上游给的邮箱要记住，并与发码 / 验码**同源**（不同源时码永远验不过）
      ③ 上游回 redirectEmail ⇒ 面板要能就地发邮箱码（need_email + 一键入口），不是丢一句提示
      ④ 登录成功后清掉暂存邮箱，不残留
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        # 故意用「非邮箱用户名」：证明邮箱来自上游，而不是靠用户名凑出来的
        self.acc_id = self.store.add_account(label="二次验证号", username="sxd", password="pw", mode="fixed")
        service._PENDING_EMAILS.clear()

    def tearDown(self):
        service._PENDING_EMAILS.clear()
        self.tmp.cleanup()

    def _patch_solver(self):
        return mock.patch.object(service, "_solver_or_error", return_value=(FakeSolver(), ""))

    def _step(self, payload, cookie=""):
        with mock.patch.object(
            core.CLIENT, "login_request", return_value=(FakeResp(200, payload), cookie)
        ), mock.patch.object(core, "IMPERSONATE_CANDIDATES", ("chrome",)):
            return core.login_step("sxd", "pw", FakeSolver())

    # ---- ① 提示语与信号回传 ----
    def test_need2fa_message_covers_authenticator_and_email(self):
        step = self._step({"success": True, "need2FA": True, "otpSession": "S1"})
        self.assertEqual(step.status, "need2fa")
        self.assertIn("验证器", step.message)
        self.assertIn("邮箱验证码", step.message)

    def test_need2fa_carries_redirect_email(self):
        step = self._step(
            {
                "success": True,
                "need2FA": True,
                "otpSession": "S1",
                "redirectEmail": "/emailSignIn.html?email=a%40b.com",
            }
        )
        self.assertEqual(step.redirect_email, "/emailSignIn.html?email=a%40b.com")

    def test_password_step_failure_with_redirect_email_is_surfaced(self):
        step = self._step({"success": False, "message": "密码错误", "redirectEmail": "/emailSignIn.html?email=a%40b.com"})
        self.assertEqual(step.status, "error")
        self.assertEqual(step.redirect_email, "/emailSignIn.html?email=a%40b.com")

    # ---- ② 邮箱解析与同源 ----
    def test_email_from_redirect_parsing(self):
        self.assertEqual(service._email_from_redirect("x@y.com"), "x@y.com")
        self.assertEqual(service._email_from_redirect("/emailSignIn.html?email=a%40b.com&x=1"), "a@b.com")
        self.assertEqual(service._email_from_redirect("/emailSignIn.html"), "")
        self.assertEqual(service._email_from_redirect(""), "")

    def test_relogin_need2fa_hands_email_to_frontend(self):
        with self._patch_solver(), mock.patch.object(
            core,
            "login_step",
            return_value=core.LoginStep(
                "need2fa", otp_session="S9", redirect_email="/emailSignIn.html?email=up%40stream.com"
            ),
        ):
            out = service.relogin(self.store, self.acc_id)
        self.assertTrue(out["need2fa"])
        self.assertEqual(out["email"], "up@stream.com")  # 上游给的优先，不是账号用户名 sxd
        self.assertEqual(service._PENDING_EMAILS[self.acc_id], "up@stream.com")

    def test_send_code_targets_upstream_email_not_username(self):
        service._PENDING_EMAILS[self.acc_id] = "up@stream.com"
        with self._patch_solver(), mock.patch.object(
            core.CLIENT, "request", return_value=FakeResp(200, {"success": True})
        ) as req:
            out = service.send_email_code(self.store, self.acc_id)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["email"], "up@stream.com")
        body = req.call_args.kwargs["json_data"]
        self.assertEqual(body["email"], "up@stream.com")
        self.assertEqual(body["mode"], "totp")

    def test_email_login_verifies_with_same_upstream_email(self):
        service._PENDING_EMAILS[self.acc_id] = "up@stream.com"
        seen = {}

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            seen.update(data)
            return FakeResp(200, {"success": True}), "ns=new"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome",)
        ), mock.patch.object(service.core, "signed_today", return_value=(["x"], "valid", "")):
            out = service.email_login(self.store, self.acc_id, "654321")
        self.assertTrue(out["ok"], out)
        self.assertEqual(seen["email"], "up@stream.com")  # 发码与验码必须同源
        self.assertEqual(seen["code"], "654321")

    # ---- ③ 上游要求邮箱验证时要变成可点的下一步 ----
    def test_otp_redirect_email_offers_local_send(self):
        with mock.patch.object(
            core,
            "otp_signin",
            return_value=core.SubmitResult(
                message="需要邮箱验证", redirect_email="/emailSignIn.html?email=up%40stream.com"
            ),
        ):
            out = service.otp_login(self.store, self.acc_id, "123456", "S")
        self.assertTrue(out["need_email"])
        self.assertEqual(out["email"], "up@stream.com")
        self.assertIn("发送邮箱验证码", out["message"])
        self.assertEqual(service._PENDING_EMAILS[self.acc_id], "up@stream.com")

    def test_relogin_failure_with_redirect_email_offers_local_send(self):
        with self._patch_solver(), mock.patch.object(
            core,
            "login_step",
            return_value=core.LoginStep(
                "error", message="密码错误", redirect_email="/emailSignIn.html?email=up%40stream.com"
            ),
        ):
            out = service.relogin(self.store, self.acc_id)
        self.assertFalse(out["ok"])
        self.assertTrue(out["need_email"])
        self.assertEqual(out["email"], "up@stream.com")
        self.assertIn("发送邮箱验证码", out["message"])

    def test_account_without_any_email_gets_actionable_error(self):
        """用户名不是邮箱、上游也没给地址时：明确告诉用户怎么办，且不白打上游。"""
        with self._patch_solver(), mock.patch.object(core.CLIENT, "request") as req:
            out = service.send_email_code(self.store, self.acc_id)
        self.assertFalse(out["ok"])
        self.assertIn("注册邮箱", out["message"])
        req.assert_not_called()

    # ---- ④ 收尾清理 ----
    def test_successful_login_clears_pending_email(self):
        service._PENDING_EMAILS[self.acc_id] = "up@stream.com"
        with self._patch_solver(), mock.patch.object(
            core, "login_step", return_value=core.LoginStep("ok", cookie="ns=ok")
        ), mock.patch.object(service.core, "signed_today", return_value=(["x"], "valid", "")):
            out = service.relogin(self.store, self.acc_id)
        self.assertTrue(out["ok"], out)
        self.assertNotIn(self.acc_id, service._PENDING_EMAILS)


class TestEmailRedirectOnSuccess(unittest.TestCase):
    """2026-10-16 真实账号踩到的**第三种**标记：密码这一步上游回

        {"success": true, "redirect": "/emailSignIn.html?email=xxx%40yyy"}

    既没有 need2FA、也**一个 Cookie 都不发**。旧实现把它当成
    「登录成功但未取到 Cookie」→ 面板报错、用户什么也点不了。这里钉死正确行为：
    识别为 need_email（需要邮箱验证码补验）、带上邮箱、且**不许换指纹重试**（白试一次登录）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.db"), os.path.join(self.tmp.name, "k.key"))
        self.acc_id = self.store.add_account(label="附加邮箱验证号", username="sxd", password="pw")
        service._PENDING_EMAILS.clear()

    def tearDown(self):
        service._PENDING_EMAILS.clear()
        self.tmp.cleanup()

    def _step(self, payload, cookie=""):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append(impersonate)
            return FakeResp(200, payload), cookie

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome", "chrome110")
        ):
            return core.login_step("sxd", "pw", FakeSolver()), calls

    # ---- 核心：success + redirect 到邮箱页 ⇒ need_email ----
    def test_success_with_email_redirect_becomes_need_email(self):
        step, calls = self._step({"success": True, "redirect": "/emailSignIn.html?email=me%40example.com"})
        self.assertEqual(step.status, "need_email", step)
        self.assertEqual(step.redirect_email, "/emailSignIn.html?email=me%40example.com")
        self.assertIn("me@example.com", step.message)          # 提示必须写明发到哪个邮箱
        self.assertIn("发送邮箱验证码", step.message)         # 并给出可执行的下一步
        self.assertEqual(len(calls), 1, "识别出邮箱验证后不许再换指纹重试")  # 白试登录 = 风控风险

    def test_redirect_email_key_on_success_also_recognised(self):
        step, _ = self._step({"success": True, "redirectEmail": "someone@example.com"})
        self.assertEqual(step.status, "need_email", step)
        self.assertEqual(core._email_of({"redirectEmail": "someone@example.com"}), "someone@example.com")

    def test_redirect_without_email_is_not_a_signal(self):
        """普通跳转（redirect:"/"）不能被误判成要邮箱验证，否则正常登录也会弹窗。"""
        step, _ = self._step({"success": True, "redirect": "/"}, cookie="ns=ok")
        self.assertEqual(step.status, "ok", step)
        self.assertEqual(step.cookie, "ns=ok")

    def test_success_without_cookie_and_without_signal_stays_error(self):
        step, _ = self._step({"success": True})
        self.assertEqual(step.status, "error", step)
        self.assertIn("未设置会话 Cookie", step.message)

    # ---- 服务层：need_email 要交回前端可点的入口 ----
    def test_relogin_returns_need_email_with_actionable_email(self):
        with mock.patch.object(service, "_solver_or_error", return_value=(FakeSolver(), "")), mock.patch.object(
            core,
            "login_step",
            return_value=core.LoginStep(
                "need_email",
                redirect_email="/emailSignIn.html?email=up%40stream.com",
                message="要求继续做邮箱验证：点「发送邮箱验证码」把码发到 up@stream.com",
            ),
        ):
            out = service.relogin(self.store, self.acc_id)
        self.assertFalse(out["ok"])
        self.assertTrue(out["need_email"], out)
        self.assertFalse(out["need2fa"], out)          # 两种形态必须互斥，前端靠它选窗口
        self.assertEqual(out["email"], "up@stream.com")
        # 记住的邮箱必须用于后续发码/验码（同源），否则码永远验不过
        self.assertEqual(service._email_for_account(self.store.get_account(self.acc_id), self.acc_id), "up@stream.com")

    def test_unattended_wrapper_marks_need_email_as_manual(self):
        with mock.patch.object(
            core, "login_step", return_value=core.LoginStep("need_email", message="x")
        ):
            cookie, err = core.login("u", "p", FakeSolver())
        self.assertIsNone(cookie)
        self.assertIn("账号密码登录", err)
        self.assertIn("邮箱", err)

    # ---- 留痕：用户反馈「记录里没有记录」 ----
    def test_login_result_logging_masks_email_and_maps_stage(self):
        self.assertEqual(service._mask_emails("发到 me@example.com 了"), "发到 m***@example.com 了")
        with self.assertLogs("nscheckin.service", level="INFO") as cap:
            service.log_login_result(1, "relogin", {"ok": False, "need_email": True, "message": "发到 me@example.com"})
        self.assertIn("stage=need_email", cap.output[0])
        self.assertIn("m***@example.com", cap.output[0])
        self.assertNotIn("me@example.com ", cap.output[0])


class TestLongEmailCode(unittest.TestCase):
    """2026-10-18 用户反馈：NodeSeek 邮箱验证码是**长串**，面板输入框写死 maxlength=12 截断。

    钉死：① 前端不得有 maxlength（源码级断言）② 服务端绝不截断/限长
          ③ 从邮件复制夹带的空白要清掉，但码本身必须原样送到上游
    """

    LONG = "AbCdEf0123456789GhIjKlMnOpQrStUv"   # 32 位，远超原来 12 位的上限

    def test_app_js_has_no_code_maxlength(self):
        import re as _re

        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "nscheckin", "static", "app.js")
        src = open(path, encoding="utf-8").read()
        # 只禁 HTML 属性式限长（maxlength="12"）；removeAttribute('maxlength') 属正常兜底手段
        self.assertIsNone(
            _re.search(r"maxlength\s*=\s*[\"']?\d", src),
            "验证码输入框不能再有 maxlength=N 限制（码是长串，会被截断）",
        )

    def test_email_signin_sends_long_code_verbatim(self):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append(data)
            return FakeResp(200, {"success": True}), "ns=long"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome",)
        ):
            res = core.email_signin(EMAIL, self.LONG)
        self.assertTrue(res.ok)
        self.assertEqual(calls[0]["code"], self.LONG, "长码不得被截断")

    def test_email_signin_strips_pasted_whitespace_but_keeps_every_char(self):
        calls = []

        def fake(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append(data)
            return FakeResp(200, {"success": True}), "ns=x"

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome",)
        ):
            core.email_signin(EMAIL, "  " + self.LONG[:16] + "\n\t" + self.LONG[16:] + "  ")
        self.assertEqual(calls[0]["code"], self.LONG)

    def test_service_email_login_passes_long_code_through(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(os.path.join(tmp.name, "t.db"), os.path.join(tmp.name, "k.key"))
        acc_id = store.add_account(label="长码号", username=EMAIL, password="pw", mode="fixed")
        captured = {}

        def fake_signin(email, code, **kw):
            captured["code"] = code
            return core.SubmitResult(cookie="ns=long")

        with mock.patch.object(core, "email_signin", side_effect=fake_signin), mock.patch.object(
            service.core, "signed_today", return_value=(["x"], "valid", "")
        ):
            out = service.email_login(store, acc_id, self.LONG)
        self.assertTrue(out["ok"], out)
        self.assertEqual(captured["code"], self.LONG, "service 层不得截断长码")


if __name__ == "__main__":
    unittest.main(verbosity=2)
