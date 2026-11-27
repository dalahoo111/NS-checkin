"""打码适配器测试：自建浏览器打码（ns-solver）协议与配置判定。

不联网：requests.post 全部打桩。
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nscheckin import solvers  # noqa: E402


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class TestBuildSolver(unittest.TestCase):
    def test_browser_kind_builds_selfhosted_solver(self):
        for kind in ("browser", "selfHosted", "selfhosted"):
            with self.subTest(kind=kind):
                s = solvers.build_solver(
                    {"solver_type": kind, "solver_base": "https://solver.example.com"}, "tok-123"
                )
                self.assertIsInstance(s, solvers.SelfHostedSolver)
                self.assertEqual(s.base, "https://solver.example.com")
                self.assertEqual(s.client_key, "tok-123")
                # 真实浏览器打码耗时更长，超时必须放宽
                self.assertEqual(s.timeout, solvers.SELFHOSTED_TIMEOUT)
                self.assertGreaterEqual(s.timeout, 120)

    def test_none_kind_builds_noop(self):
        s = solvers.build_solver({"solver_type": "none"}, "")
        self.assertIsInstance(s, solvers.NoopSolver)


class TestSolverReady(unittest.TestCase):
    def test_browser_requires_base_and_key(self):
        cases = [
            ({"solver_type": "browser", "solver_base": "https://solver.example.com"}, "k", True),
            ({"solver_type": "browser", "solver_base": ""}, "k", False),
            ({"solver_type": "browser", "solver_base": "https://solver.example.com"}, "", False),
            ({"solver_type": "browser"}, "", False),
        ]
        for settings, key, expected in cases:
            with self.subTest(settings=settings, key=key):
                self.assertEqual(solvers.solver_ready(settings, key), expected)

    def test_other_kinds_unchanged(self):
        self.assertTrue(solvers.solver_ready({"solver_type": "yescaptcha"}, "k"))
        self.assertFalse(solvers.solver_ready({"solver_type": "yescaptcha"}, ""))
        self.assertTrue(solvers.solver_ready({"solver_type": "cloudfreed", "solver_base": "http://x:3000"}, ""))
        self.assertFalse(solvers.solver_ready({"solver_type": "cloudfreed"}, ""))


class TestSelfHostedSolver(unittest.TestCase):
    def _solver(self, base="https://solver.example.com", key="tok-123"):
        return solvers.SelfHostedSolver(api_base_url=base, client_key=key, timeout=180)

    def test_solve_sends_expected_request_and_returns_token(self):
        s = self._solver()
        with mock.patch.object(
            solvers.requests, "post", return_value=FakeResp({"ok": True, "token": "1.abcDEF", "elapsed": 8.1})
        ) as post:
            token = s.solve(url="https://www.nodeseek.com/signIn.html", sitekey="0xIGNORED")
        self.assertEqual(token, "1.abcDEF")
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://solver.example.com/solve")
        self.assertEqual(kwargs["json"], {"siteurl": "https://www.nodeseek.com/signIn.html"})
        self.assertEqual(kwargs["headers"]["X-Auth-Token"], "tok-123")
        self.assertEqual(kwargs["timeout"], 180)

    def test_base_trailing_slash_is_not_doubled(self):
        s = self._solver(base="https://solver.example.com/")
        with mock.patch.object(
            solvers.requests, "post", return_value=FakeResp({"ok": True, "token": "t"})
        ) as post:
            s.solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
        self.assertEqual(post.call_args[0][0], "https://solver.example.com/solve")

    def test_service_reported_failure_raises(self):
        s = self._solver()
        with mock.patch.object(
            solvers.requests, "post", return_value=FakeResp({"ok": False, "error": "点击 3 次后仍未获得 token"})
        ):
            with self.assertRaises(solvers.SolverError) as ctx:
                s.solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
        self.assertIn("点击 3 次后仍未获得 token", str(ctx.exception))

    def test_ok_without_token_raises(self):
        s = self._solver()
        with mock.patch.object(solvers.requests, "post", return_value=FakeResp({"ok": True})):
            with self.assertRaises(solvers.SolverError) as ctx:
                s.solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
        self.assertIn("未返回 token", str(ctx.exception))

    def test_network_error_raises_solver_error(self):
        s = self._solver()
        with mock.patch.object(solvers.requests, "post", side_effect=OSError("connection refused")):
            with self.assertRaises(solvers.SolverError) as ctx:
                s.solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
        self.assertIn("打码请求失败", str(ctx.exception))

    def test_missing_base_or_key_raises_without_request(self):
        with mock.patch.object(solvers.requests, "post") as post:
            with self.assertRaises(solvers.SolverError):
                self._solver(base="").solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
            with self.assertRaises(solvers.SolverError):
                self._solver(key="").solve(url="https://www.nodeseek.com/signIn.html", sitekey="x")
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
