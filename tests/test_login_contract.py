"""登录契约回归测试。

2026-10-15 实测事故：面板把 Turnstile token 放进 body，NodeSeek 直接回
422 `"token" is not allowed`。正确契约（登录页 chunk index-Ch-FrRLP.js）：
  body    : 只有 username / password
  headers : x-captcha-token、x-captcha-source=turnstile
本文件把这些钉死，避免回归。
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import core  # noqa: E402

TOKEN = "1.FAKE.TOKEN.FOR.TEST"


class FakeSolver:
    def solve(self, *, url, sitekey):
        return TOKEN


class FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload, ensure_ascii=False)


class TestLoginContract(unittest.TestCase):
    def _run(self, resp, cookie="ns_cookie=abc; other=1"):
        calls: list[dict] = []

        def fake_login_request(url, *, data, headers, timeout=25, impersonate="chrome"):
            calls.append({"url": url, "data": data, "headers": headers, "impersonate": impersonate})
            return resp, cookie

        with mock.patch.object(core.CLIENT, "login_request", side_effect=fake_login_request), mock.patch.object(
            core, "IMPERSONATE_CANDIDATES", ("chrome", "chrome110")
        ):
            out = core.login("user@example.com", "pw", FakeSolver())
        return out, calls

    def test_body_contains_only_username_and_password(self):
        out, calls = self._run(FakeResp(200, {"success": True}))
        self.assertEqual(out, ("ns_cookie=abc; other=1", None))
        data = calls[0]["data"]
        self.assertEqual(set(data), {"username", "password"})
        # 回归守卫：这两个字段一旦进 body，服务端就 422
        self.assertNotIn("token", data)
        self.assertNotIn("source", data)

    def test_token_goes_into_headers(self):
        out, calls = self._run(FakeResp(200, {"success": True}))
        headers = {k.lower(): v for k, v in calls[0]["headers"].items()}
        self.assertEqual(headers["x-captcha-token"], TOKEN)
        self.assertEqual(headers["x-captcha-source"], "turnstile")
        self.assertEqual(headers["content-type"], "application/json")

    def test_wrong_credentials_message_surfaces(self):
        out, calls = self._run(FakeResp(400, {"success": False, "message": "用户名/邮箱或密码错误"}))
        self.assertIsNone(out[0])
        self.assertIn("用户名/邮箱或密码错误", out[1])

    def test_need_2fa_reported_clearly(self):
        out, calls = self._run(FakeResp(200, {"success": False, "need2FA": True, "otpSession": "sess"}))
        self.assertIsNone(out[0])
        # 提示必须说清这是「需要人工补码的二次验证」，且两种码源（验证器 / 邮箱）都要提到
        self.assertIn("二次验证", out[1])
        self.assertIn("验证器", out[1])
        self.assertIn("邮箱验证码", out[1])

    def test_success_without_cookie_is_error(self):
        out, calls = self._run(FakeResp(200, {"success": True}), cookie="")
        self.assertIsNone(out[0])
        self.assertIn("未设置会话 Cookie", out[1])

    def test_solver_failure_is_reported(self):
        class BadSolver:
            def solve(self, *, url, sitekey):
                raise RuntimeError("solver down")

        with mock.patch.object(core.CLIENT, "login_request") as lr:
            out = core.login("user@example.com", "pw", BadSolver())
        self.assertIsNone(out[0])
        self.assertIn("打码失败", out[1])
        lr.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
