"""Turnstile 打码适配：YesCaptcha（托管）、CloudFreed（自建）、自建浏览器（ns-solver）。

协议来自当前维护实现，不自行发明字段：
- YesCaptcha: POST {base}/createTask
    {"clientKey":k,"task":{"type":"TurnstileTaskProxyless","websiteURL":u,"websiteKey":s}}
    → {"errorId":0,"taskId":...}
  轮询 POST {base}/getTaskResult {"clientKey":k,"taskId":t}
    → {"status":"completed","solution":{"token":...}}
- CloudFreed: POST {base}/createTask，body 为 JSON 字符串
    {"clientKey":k,"type":"Turnstile","url":u,"siteKey":s} → {"taskId":...}
  轮询 POST {base}/getTaskResult {"clientKey":k,"taskId":t}
    → {"status":"completed","result":{"response":{"token":...}}}（兼容 response 直接为字符串）
- 自建浏览器（自建打码服务，需自行部署）：POST {base}/solve，Header X-Auth-Token
    body {"siteurl":u} → {"ok":true,"token":...}（单次请求，无需轮询）
"""

from __future__ import annotations

import json
import time

import requests

DEFAULT_YESCAPTCHA_BASE = "https://api.yescaptcha.com"
MAX_RETRIES = 20
POLL_INTERVAL = 6
# 自建浏览器打码：服务端要跑真实浏览器（约 8~10s），超时须显著放宽
SELFHOSTED_TIMEOUT = 180


class SolverError(RuntimeError):
    pass


class _Base:
    def __init__(self, *, api_base_url: str, client_key: str, timeout: int = 30) -> None:
        self.base = (api_base_url or "").rstrip("/")
        self.client_key = client_key
        self.timeout = timeout

    def solve(self, *, url: str, sitekey: str) -> str:  # pragma: no cover - 抽象
        raise NotImplementedError


class YesCaptchaSolver(_Base):
    def __init__(self, *, api_base_url: str = "", client_key: str = "", advanced: bool = False, timeout: int = 30) -> None:
        super().__init__(api_base_url=api_base_url or DEFAULT_YESCAPTCHA_BASE, client_key=client_key, timeout=timeout)
        self.advanced = advanced

    def solve(self, *, url: str, sitekey: str) -> str:
        if not self.client_key:
            raise SolverError("未配置 YesCaptcha 密钥")
        task_type = "TurnstileTaskProxylessM1" if self.advanced else "TurnstileTaskProxyless"
        payload = {
            "clientKey": self.client_key,
            "task": {"type": task_type, "websiteURL": url, "websiteKey": sitekey},
        }
        try:
            resp = requests.post(f"{self.base}/createTask", json=payload, timeout=self.timeout)
            data = resp.json()
        except Exception as exc:
            raise SolverError(f"创建打码任务失败：{type(exc).__name__}: {exc}") from exc
        if data.get("errorId") != 0:
            raise SolverError(f"创建打码任务被拒：{data.get('errorDescription') or data.get('errorCode')}")
        task_id = data.get("taskId")
        if not task_id:
            raise SolverError("创建打码任务未返回 taskId")

        for _ in range(MAX_RETRIES):
            time.sleep(POLL_INTERVAL)
            try:
                r = requests.post(
                    f"{self.base}/getTaskResult",
                    json={"clientKey": self.client_key, "taskId": task_id},
                    timeout=self.timeout,
                )
                res = r.json()
            except Exception:
                continue
            if res.get("status") == "completed":
                token = (res.get("solution") or {}).get("token")
                if not token:
                    raise SolverError("打码完成但未返回 token")
                return token
            if res.get("errorId") not in (0, None):
                raise SolverError(f"打码失败：{res.get('errorDescription')}")
        raise SolverError(f"打码超时（轮询 {MAX_RETRIES} 次）")


class CloudFreedSolver(_Base):
    def solve(self, *, url: str, sitekey: str) -> str:
        if not self.base:
            raise SolverError("未配置 CloudFreed 服务地址")
        payload = json.dumps(
            {"clientKey": self.client_key, "type": "Turnstile", "url": url, "siteKey": sitekey}
        )
        headers = {"Content-Type": "application/json"}
        try:
            resp = requests.post(f"{self.base}/createTask", data=payload, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            raise SolverError(f"创建打码任务失败：{type(exc).__name__}: {exc}") from exc
        task_id = data.get("taskId")
        if not task_id:
            raise SolverError("创建打码任务未返回 taskId")

        result_payload = json.dumps({"clientKey": self.client_key, "taskId": task_id})
        for _ in range(MAX_RETRIES):
            time.sleep(POLL_INTERVAL)
            try:
                r = requests.post(f"{self.base}/getTaskResult", data=result_payload, headers=headers, timeout=self.timeout)
                r.raise_for_status()
                res = r.json()
            except Exception:
                continue
            if res.get("status") == "completed":
                response_obj = (res.get("result") or {}).get("response")
                if isinstance(response_obj, dict):
                    token = response_obj.get("token")
                else:
                    token = response_obj
                if not token:
                    raise SolverError("打码完成但未返回 token")
                return token
        raise SolverError(f"打码超时（轮询 {MAX_RETRIES} 次）")


class SelfHostedSolver(_Base):
    """自建浏览器打码服务（ns-solver）：点目标页**自身**的 Turnstile 组件取 token。

    非第三方协议，本机自建：
        POST {base}/solve    Header: X-Auth-Token: <key>
        body {"siteurl": url}
        -> {"ok":true,"token":"...","elapsed":N} / {"ok":false,"error":"..."}

    服务端内部已完成真实点击与等待（约 8~10 秒），单次请求即返回 token，无需轮询。
    sitekey 参数不使用：组件由页面自身脚本渲染，服务端不需要 sitekey。
    """

    def solve(self, *, url: str, sitekey: str) -> str:
        if not self.base:
            raise SolverError("未配置自建打码服务地址")
        if not self.client_key:
            raise SolverError("未配置自建打码服务鉴权口令")
        try:
            resp = requests.post(
                f"{self.base}/solve",
                json={"siteurl": url},
                headers={"X-Auth-Token": self.client_key},
                timeout=self.timeout,
            )
            data = resp.json()
        except Exception as exc:
            raise SolverError(f"打码请求失败：{type(exc).__name__}: {exc}") from exc
        if not data.get("ok"):
            raise SolverError(f"打码失败：{data.get('error') or '未知错误'}")
        token = data.get("token")
        if not token:
            raise SolverError("打码服务未返回 token")
        return token


class SolverBlocked(SolverError):
    """浏览器匿名也过不了 Cloudflare 验证（服务器 IP 被风控）。"""


def browser_fetch(settings: dict[str, str], client_key: str, method: str, url: str,
                  headers: dict[str, str], body: str | None, cookie: str,
                  timeout: int = 180, binary: bool = False) -> dict | None:
    """让自建浏览器（ns-solver /fetch）代发请求，返回 {status, text, account_challenged}。

    没有配置自建浏览器时返回 None（调用方退回 curl_cffi）。"""
    if (settings.get("solver_type") or "").lower() not in ("browser", "selfhosted"):
        return None
    base = (settings.get("solver_base") or "").rstrip("/")
    if not base or not client_key:
        return None
    payload = {"url": url, "method": method, "headers": headers, "body": body, "cookie": cookie}
    if binary:
        payload["binary"] = True   # 图片等二进制：ns-solver 以 base64 回传（b64=true）
    resp = requests.post(f"{base}/fetch",
                         json=payload,
                         headers={"X-Auth-Token": client_key}, timeout=timeout)
    try:
        data = resp.json()
    except ValueError as exc:
        raise SolverError(f"代发服务返回非 JSON（HTTP {resp.status_code}）") from exc
    if not data.get("ok"):
        err = str(data.get("error") or "未知错误")
        if "安全验证页" in err:
            raise SolverBlocked(err)
        raise SolverError(f"代发失败：{err}")
    return data


class NoopSolver(_Base):
    def solve(self, *, url: str, sitekey: str) -> str:
        raise SolverError("未配置打码服务，无法自动登录")


def build_solver(settings: dict[str, str], client_key: str):
    kind = (settings.get("solver_type") or "none").lower()
    base = settings.get("solver_base") or ""
    if kind == "yescaptcha":
        return YesCaptchaSolver(
            api_base_url=base or DEFAULT_YESCAPTCHA_BASE,
            client_key=client_key,
            advanced=(settings.get("solver_advanced") == "1"),
        )
    if kind == "cloudfreed":
        return CloudFreedSolver(api_base_url=base, client_key=client_key)
    if kind in ("browser", "selfhosted"):
        return SelfHostedSolver(api_base_url=base, client_key=client_key, timeout=SELFHOSTED_TIMEOUT)
    return NoopSolver(api_base_url=base, client_key=client_key)


def solver_ready(settings: dict[str, str], client_key: str) -> bool:
    kind = (settings.get("solver_type") or "none").lower()
    if kind == "yescaptcha":
        return bool(client_key)
    if kind == "cloudfreed":
        return bool(settings.get("solver_base"))
    if kind in ("browser", "selfhosted"):
        return bool(settings.get("solver_base")) and bool(client_key)
    return False
