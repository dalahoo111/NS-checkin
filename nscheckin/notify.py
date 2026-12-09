"""Telegram 通知：每个账号用自己的 bot token + chat_id。

交付要求：必须核到 ok:true 且 message_id，才算送达；否则视为失败并如实上报。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests

API = "https://api.telegram.org/bot{token}/sendMessage"


@dataclass
class TgResult:
    ok: bool
    message_id: str | None = None
    error: str | None = None


def send_telegram(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    timeout: int = 15,
    retries: int = 3,
) -> TgResult:
    if not bot_token or not chat_id:
        return TgResult(False, None, "未配置 bot token 或 chat_id")

    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
        "parse_mode": "HTML",
    }
    last_err = "未发送"
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(API.format(token=bot_token), json=payload, timeout=timeout)
            data = resp.json()
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(2 * attempt)
            continue
        if isinstance(data, dict) and data.get("ok") is True:
            mid = (data.get("result") or {}).get("message_id")
            return TgResult(True, None if mid is None else str(mid), None)
        desc = ""
        if isinstance(data, dict):
            desc = str(data.get("description") or "")
        last_err = f"HTTP {resp.status_code} {desc}".strip()
        if resp.status_code in (400, 401, 403, 404):
            break  # 配置错误，重试无意义
        time.sleep(2 * attempt)
    return TgResult(False, None, last_err)


def format_account_result(*, label: str, username: str, mode: str, result: str, message: str, when: str) -> str:
    mode_cn = "运气签到（试试手气）" if mode == "lucky" else "固定签到"
    if result == "success":
        head = "✅ 签到成功"
    elif result == "already":
        head = "🟡 今日已签到"
    elif result == "blocked":
        head = "🚧 服务器 IP 被 NodeSeek 风控，签到稍后自动重试"
    else:
        head = "❌ 签到失败"
    who = label or username or "未命名账号"
    lines = [
        f"<b>{head}</b>",
        f"账号：<code>{_esc(who)}</code>",
        f"模式：{mode_cn}",
        f"结果：{_esc(message or result)}",
        f"时间：{when}",
    ]
    return "\n".join(lines)


def format_need_cookie(
    *, label: str, username: str, reason: str, when: str, hint: str = "", login_mode: str = ""
) -> str:
    who = label or username or "未命名账号"
    mode_cn = {"password": "账号密码", "email": "邮箱动态验证码", "sms": "短信动态验证"}.get(login_mode, "")
    lines = [
        "<b>⚠️ Cookie 失效，需要处理</b>",
        f"账号：<code>{_esc(who)}</code>",
    ]
    if mode_cn:
        lines.append(f"登录方式：{mode_cn}")
    lines.append(f"原因：{_esc(reason)}")
    lines.append(
        f"处理：{_esc(hint)}" if hint
        else "处理：打开签到面板，按该账号的登录方式点对应按钮重新登录（账号密码 / 邮箱验证码 / 短信验证）"
    )
    lines.append(f"时间：{when}")
    return "\n".join(lines)


def _esc(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
