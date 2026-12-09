"""业务编排：单账号签到、按登录方式的续期、逐账号通知、结果落库。

续期语义（2026-10-15 起按账号的「登录方式」决定）：
- 平时用 Cookie 直接签到；
- Cookie 失效且方式是**密码**、有用户名+密码、已配置打码 ⇒ 自动登录换新 Cookie 后重试一次；
- **邮箱验证码 / 短信动态验证**必须人工参与（收邮箱码 / 用手机发短信），
  一律明确提示去面板点对应按钮，既不静默失败，也不假装能自动完成。
- ⚠️ 密码方式的**第二次验证不一定是验证器**：也可能收到邮箱验证码。上游在密码这步不会自己发
  邮件，因此面板必须能就地触发发码（/api/email mode=totp）并把码交给 email_signin 验
  （发码通道与验码通道必须配对）；上游回 redirectEmail 时尤其要走这条。
"""

from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any

from . import core
from . import notify
from . import solvers
from .store import SHANGHAI, Store, normalize_login_mode, now_str

log = logging.getLogger("nscheckin.service")

RUN_LOCK = threading.Lock()
BLOCKED_RETRY_MINUTES = 30
BLOCKED_RETRY_MAX = 8

# 按账号的签到锁：防止手动签到与定时任务对同一账号并发（run_all 的 RUN_LOCK 不变）
_ACCOUNT_LOCKS: dict[int, threading.Lock] = {}
_ACCOUNT_LOCKS_GUARD = threading.Lock()


def _get_account_lock(account_id: int) -> threading.Lock:
    with _ACCOUNT_LOCKS_GUARD:
        lock = _ACCOUNT_LOCKS.get(account_id)
        if lock is None:
            lock = _ACCOUNT_LOCKS[account_id] = threading.Lock()
        return lock

_EMAIL_MASK_RE = re.compile(r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")


def _mask_emails(text: str) -> str:
    """日志里把邮箱打码（首字符 + 域名），避免账号信息直接落 journal。"""
    return _EMAIL_MASK_RE.sub(r"\1***@\2", text or "")


def log_login_result(account_id: int, action: str, result: dict[str, Any]) -> None:
    """登录类操作的统一留痕（journal 级；只记阶段与掩码后的消息，绝不记密码/Cookie）。

    背景：runs 表只记签到，登录尝试原本完全不留痕，出问题无从查证（2026-10-16 用户反馈）。
    """
    if result.get("ok"):
        stage = "ok"
    elif result.get("need2fa"):
        stage = "need2fa"
    elif result.get("need_email"):
        stage = "need_email"
    else:
        stage = "fail"
    log.info(
        "登录操作 account=%d action=%s stage=%s message=%s",
        account_id, action, stage, _mask_emails(str(result.get("message") or "")),
    )

ACCOUNT_GAP_SECONDS = 3


def _fmt_when() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def _notify_account(store: Store, acc: dict[str, Any], secrets: dict[str, str], text: str) -> str | None:
    if not acc.get("tg_enabled"):
        return None
    token = secrets.get("tg_bot_token") or ""
    chat_id = acc.get("tg_chat_id") or ""
    res = notify.send_telegram(token, chat_id, text)
    if res.ok:
        return res.message_id
    return None


RENEW_HINT = {
    "password": (
        "请在面板点「账号密码登录」：弹出二次验证时，验证器动态码直接填；"
        "若该账号的验证码是发到邮箱的，点「发送邮箱验证码」收码后填入"
    ),
    "email": "请在面板点「发送邮箱验证码」，用邮箱收到的验证码登录",
    "sms": "请在面板点「短信验证登录」，按提示用手机发送指定短信完成验证",
}


# --------------------------------------------------------------------------
# 二次验证里的邮箱码：地址解析与暂存
#   发码与验码必须用**同一个邮箱**，否则码永远验不过。邮箱来源两条：
#     ① 账号的「用户名」本身就是注册邮箱（用户自己填的）
#     ② 上游回 redirectEmail（如 /emailSignIn.html?email=xxx%40yyy，原前端直接当 href 用）
#   上游指定的那个优先，并暂存在内存里（不下库：它是登录过程中的瞬时状态）。
# --------------------------------------------------------------------------

_PENDING_EMAILS: dict[int, str] = {}  # account_id -> 上游指定的邮箱


def _email_from_redirect(redirect_email: str) -> str:
    """从 redirectEmail 里取出邮箱（可能是裸邮箱，也可能是带 ?email= 的入口地址）。"""
    return core._email_in(redirect_email)


def _remember_redirect_email(account_id: int, redirect_email: str) -> str:
    """把上游指定的邮箱记下来，返回解析结果（供前端显示用）。"""
    email = _email_from_redirect(redirect_email)
    if email:
        _PENDING_EMAILS[account_id] = email
    return email


def _email_for_account(acc: dict[str, Any], account_id: int) -> str:
    """本次发码/验码该用哪个邮箱：优先上游指定的，其次账号上的注册邮箱。"""
    pending = _PENDING_EMAILS.get(account_id, "")
    if "@" in pending:
        return pending
    username = (acc.get("username") or "").strip()
    return username if "@" in username else ""


def _renew_hint(login_mode: str, username: str, password: str, settings: dict[str, Any], solver_key: str) -> str:
    """Cookie 失效且无法自动续期时，按登录方式给出可执行的下一步。"""
    base = RENEW_HINT.get(login_mode, RENEW_HINT["password"])
    if login_mode != "password":
        return f"该账号是{_MODE_CN.get(login_mode, login_mode)}方式，无法自动续期；{base}"
    if not username or not password:
        return f"未配置用户名或密码，无法自动续期；{base}"
    if not solvers.solver_ready(settings, solver_key):
        return f"未配置打码服务，无法自动续期；{base}"
    return f"自动续期未成功；{base}"


_MODE_CN = {"password": "账号密码", "email": "邮箱验证码", "sms": "短信验证"}


def run_account(store: Store, account_id: int, *, trigger: str = "manual") -> dict[str, Any]:
    """执行一个账号的签到（含混合续期与通知）。返回给面板用的结果字典。

    按账号加非阻塞锁：面板手动签到与定时任务不会对同一账号并发签到。
    """
    lock = _get_account_lock(account_id)
    if not lock.acquire(blocking=False):
        return {"ok": False, "result": "skip", "message": "该账号正在签到，请稍后再试", "id": account_id}
    try:
        return _run_account_locked(store, account_id, trigger=trigger)
    finally:
        lock.release()


def _run_account_locked(store: Store, account_id: int, *, trigger: str) -> dict[str, Any]:
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "result": "error", "message": "账号不存在", "id": account_id}

    secrets = store.account_secrets(account_id)
    lucky = (acc.get("mode") or "fixed") == "lucky"
    cookie = secrets.get("cookie") or ""
    username = acc.get("username") or ""
    password = secrets.get("password") or ""

    settings = store.all_settings()
    solver_key = store.get_secret("solver_client_key")
    login_mode = normalize_login_mode(acc.get("login_mode"))
    # 自动续期只可能走密码通道：邮箱码要人收、短信要人发。
    can_relogin = (
        login_mode == "password"
        and bool(username and password and solvers.solver_ready(settings, solver_key))
    )

    outcome = core.checkin(cookie, lucky)
    relogin_note = ""
    extra_alert: str | None = None

    if outcome.result == core.INVALID and can_relogin:
        solver = solvers.build_solver(settings, solver_key)
        new_cookie, err = core.login(username, password, solver)
        if new_cookie:
            store.update_account(account_id, {"cookie": new_cookie, "cookie_ok": 1})
            outcome = core.checkin(new_cookie, lucky)
            relogin_note = "（已自动登录续期 Cookie）"
        else:
            relogin_note = f"（自动登录失败：{err}）"
            store.update_account(account_id, {"cookie_ok": 0})
    elif outcome.result == core.INVALID:
        store.update_account(account_id, {"cookie_ok": 0})
        extra_alert = _renew_hint(login_mode, username, password, settings, solver_key)

    if outcome.result == core.BLOCKED:
        if trigger in ("schedule", "catch_up"):
            outcome.message = f"{outcome.message}；每 {BLOCKED_RETRY_MINUTES} 分钟自动重试，不用重新登录"
        elif trigger != "blocked_retry":
            outcome.message = f"{outcome.message}；请过一会儿再点「立即签到」，不用重新登录"

    message = (outcome.message or outcome.result) + relogin_note
    base_message = message  # 未拼接 extra_alert 的说明，供 need_cookie 通知作 reason
    if extra_alert:
        # 让面板卡片与 TG 通知都直接给出「下一步怎么做」，而不是只说「Cookie 失效」
        message = f"{message}｜{extra_alert}"

    # 通知语义：默认每次跑完都报；账号若勾选「仅失败时通知」，成功/已签到则静默。
    tg_message_id = None
    if extra_alert:
        # Cookie 失效且无法自动续期：只发 need_cookie 一条，避免同一句处理提示出现两次
        if acc.get("tg_enabled"):
            tg_message_id = _notify_account(
                store,
                acc,
                secrets,
                notify.format_need_cookie(
                    label=acc.get("label") or "",
                    username=username,
                    reason=base_message,
                    when=_fmt_when(),
                    hint=extra_alert,
                    login_mode=login_mode,
                ),
            )
    elif acc.get("tg_enabled") and not (outcome.result == core.BLOCKED and trigger == "blocked_retry"):
        # 被风控：只在第一次报；重试期间静默，重试成功时按正常结果通知
        should_send = (not outcome.ok) or (not acc.get("tg_only_fail"))
        if should_send:
            tg_message_id = _notify_account(
                store,
                acc,
                secrets,
                notify.format_account_result(
                    label=acc.get("label") or "",
                    username=username,
                    mode=acc.get("mode") or "fixed",
                    result=outcome.result,
                    message=message,
                    when=_fmt_when(),
                ),
            )

    cookie_ok = outcome.cookie_valid
    store.mark_result(
        account_id,
        result=outcome.result,
        message=message,
        mode=acc.get("mode") or "fixed",
        tg_message_id=tg_message_id,
        cookie_ok=cookie_ok,
    )

    return {
        "ok": outcome.ok,
        "id": account_id,
        "result": outcome.result,
        "message": message,
        "confirmed": outcome.confirmed,
        "trigger": trigger,
        "tg_message_id": tg_message_id,
    }


def run_all(store: Store, *, trigger: str = "schedule") -> list[dict[str, Any]]:
    """串行跑全部启用账号；加锁避免与手动触发重叠。"""
    if not RUN_LOCK.acquire(blocking=False):
        return [{"ok": False, "result": "skip", "message": "已有签到任务在运行，本次跳过"}]
    try:
        results = []
        accounts = store.list_accounts(only_enabled=True)
        for idx, acc in enumerate(accounts):
            if idx:
                time.sleep(ACCOUNT_GAP_SECONDS)
            results.append(run_account(store, acc["id"], trigger=trigger))
        return results
    finally:
        RUN_LOCK.release()


def _solver_or_error(store: Store) -> tuple[Any, str]:
    """取打码器；未配置时返回 (None, 提示语)。"""
    settings = store.all_settings()
    solver_key = store.get_secret("solver_client_key")
    if not solvers.solver_ready(settings, solver_key):
        return None, "未配置打码服务，密码通道无法自动登录（邮箱验证码 / 短信验证不需要打码）"
    return solvers.build_solver(settings, solver_key), ""


def _store_login_cookie(store: Store, account_id: int, cookie: str, ok_message: str) -> dict[str, Any]:
    """登录成功后统一收尾：查流水校验 Cookie → 入库 → 返回面板消息。"""
    probe, state, _err = core.signed_today(cookie)
    if probe is None and state == core.INVALID:
        store.update_account(account_id, {"cookie": cookie, "cookie_ok": 0})
        return {"ok": False, "message": "登录返回成功，但新 Cookie 校验失败"}
    store.update_account(account_id, {"cookie": cookie, "cookie_ok": 1})
    _PENDING_EMAILS.pop(account_id, None)  # 已登录成功，兜底邮箱不再需要
    return {"ok": True, "message": ok_message}


def relogin(store: Store, account_id: int) -> dict[str, Any]:
    """面板「账号密码登录」：只续期，不签到。

    需要二次验证时把 otpSession 交回前端（用户补码后走 otp_login）。第二因子**可能是验证器，
    也可能发到邮箱**，所以同时把可用的邮箱和上游给的 redirectEmail 一起交回，让前端能就地
    提供「发送邮箱验证码」这条补验路径。
    """
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    secrets = store.account_secrets(account_id)
    username = acc.get("username") or ""
    password = secrets.get("password") or ""
    if not username or not password:
        return {
            "ok": False,
            "message": "该账号未配置用户名或密码；若它是邮箱验证码 / 短信验证类型，请用对应的登录按钮",
        }

    solver, err = _solver_or_error(store)
    if not solver:
        return {"ok": False, "message": err}

    step = core.login_step(username, password, solver)
    if step.status in ("need2fa", "need_email"):
        store.update_account(account_id, {"cookie_ok": 0})
        email = _remember_redirect_email(account_id, step.redirect_email) or _email_for_account(acc, account_id)
        # need_email：上游用 {"success":true,"redirect":"/emailSignIn.html?email=…"} 把这一步
        # 转成邮箱验证（实测形态，既不是 need2fa 也不是失败）→ 就地摆好发码入口。
        return {
            "ok": False,
            "need2fa": step.status == "need2fa",
            "need_email": step.status == "need_email",
            "otp_session": step.otp_session,
            "email": email,
            "redirect_email": step.redirect_email,
            "message": step.message,
        }
    if step.status != "ok":
        store.update_account(account_id, {"cookie_ok": 0})
        if step.redirect_email:
            # 上游在失败响应里直接给了邮箱验证入口：把它变成可点的下一步
            email = _remember_redirect_email(account_id, step.redirect_email) or _email_for_account(acc, account_id)
            return {
                "ok": False,
                "need_email": True,
                "email": email,
                "message": (
                    f"登录失败：{step.message}；上游提示可用邮箱验证码登录，"
                    f"点「发送邮箱验证码」把码发到 {email or '注册邮箱'}"
                ),
            }
        return {"ok": False, "message": f"登录失败：{step.message}"}
    return _store_login_cookie(store, account_id, step.cookie, "登录成功，Cookie 已更新并校验通过")


def send_email_code(store: Store, account_id: int) -> dict[str, Any]:
    """发送邮箱登录验证码（半自动第一步，需要打码）。

    邮箱优先用上游在 redirectEmail 里指定的那个（二次验证的兜底路径），否则用账号上的注册邮箱；
    发码与后面的 email_login 必须落在**同一个邮箱**，所以这里返回实际使用的地址给前端显示。
    """
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    email = _email_for_account(acc, account_id)
    if not email:
        return {
            "ok": False,
            "message": (
                "该账号没有可用邮箱：请把「用户名」填成注册邮箱，"
                "或先点「账号密码登录」让上游给出邮箱验证入口"
            ),
        }
    solver, err = _solver_or_error(store)
    if not solver:
        return {"ok": False, "message": err}
    ok, message = core.email_send_code(email, solver)
    return {"ok": ok, "message": message, "email": email}


def email_login(store: Store, account_id: int, code: str) -> dict[str, Any]:
    """提交邮箱验证码换 Cookie（半自动第二步）。"""
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    email = _email_for_account(acc, account_id)
    if not email:
        return {"ok": False, "message": "该账号没有可用邮箱（请把「用户名」填成注册邮箱）"}
    if not code:
        return {"ok": False, "message": "请填写收到的验证码"}
    res = core.email_signin(email, code)
    if not res.ok:
        store.update_account(account_id, {"cookie_ok": 0})
        return {"ok": False, "message": f"邮箱验证码校验失败：{res.message}"}
    return _store_login_cookie(store, account_id, res.cookie, "登录成功，Cookie 已更新并校验通过")


def otp_login(store: Store, account_id: int, otp_code: str, otp_session: str) -> dict[str, Any]:
    """完成二次验证（验证器动态码）并换 Cookie。

    ⚠️ 这里只收**验证器（TOTP）**的码。若账号的第二因子是**邮箱验证码**，码由
    /api/email(mode=totp) 发出，必须提交给 email_login（发码与验码通道配对）。

    把上游两种“不是码错”的分支翻成明确指引（来源：登录页前端 index-Ch-FrRLP.js）：
      · redirectEmail 有值      → 上游提示可用邮箱验证码登录（忘记 2FA 的兜底），改走邮箱通道
      · OTP_EXPIRED_OR_NOT_EXIST → 动态码过期/会话失效，需重新发起密码登录
    """
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    if not otp_code:
        return {"ok": False, "message": "请填写动态验证码"}
    res = core.otp_signin(otp_code, otp_session)
    if not res.ok:
        store.update_account(account_id, {"cookie_ok": 0})
        if res.redirect_email or "邮箱" in res.message:
            email = _remember_redirect_email(account_id, res.redirect_email) or _email_for_account(
                acc, account_id
            )
            return {
                "ok": False,
                "need_email": True,
                "email": email,
                "message": (
                    f"上游提示可用邮箱验证码登录（忘记 2FA 的兜底）："
                    f"点「发送邮箱验证码」把码发到 {email or '注册邮箱'}，收到后填入提交"
                ),
            }
        if res.error_code == "OTP_EXPIRED_OR_NOT_EXIST":
            return {
                "ok": False,
                "otp_expired": True,
                "message": "动态码已过期或会话失效：请重新点「账号密码登录」再填入新动态码",
            }
        return {"ok": False, "message": f"动态码校验失败：{res.message}"}
    return _store_login_cookie(store, account_id, res.cookie, "登录成功（已通过二次验证），Cookie 已更新并校验通过")


# --------------------------------------------------------------------------
# 短信动态验证（反向验证：需用户用手机发短信到上游号码，面板轮询并换 Cookie）
# 契约来源：老版前端 /static/js/smsSignIn.*.js（2026-10-15 实测）
# --------------------------------------------------------------------------

_SMS_CHALLENGES: dict[int, tuple[str, str, float]] = {}  # account_id -> (code, phone, expire_at)
SMS_CHALLENGE_TTL = 600  # 面板侧保留挑战码时长（秒）：远大于上游 100 秒有效期


def sms_start(store: Store, account_id: int) -> dict[str, Any]:
    """生成 4 位挑战码并给出「发什么短信、发到哪里」的指引。

    「用手机发那条短信」是物理世界动作，只能由用户本人完成，面板不假装能代做。
    """
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    phone = (acc.get("phone") or "").strip()
    if not phone:
        return {"ok": False, "message": "该账号未填写手机号（含国家码，如 +8613800138000）"}
    code = core.sms_new_code()
    _SMS_CHALLENGES[account_id] = (code, phone, time.time() + SMS_CHALLENGE_TTL)
    text = core.sms_text(code)
    return {
        "ok": True,
        "code": code,
        "sms_text": text,
        "receiver": core.SMS_RECEIVER,
        "phone": phone,
        "poll_times": core.SMS_POLL_TIMES,
        "poll_interval": core.SMS_POLL_INTERVAL,
        "message": f"请用 {phone} 发送短信「{text}」到 {core.SMS_RECEIVER}，面板会自动检测",
    }


def _sms_code_of(account_id: int, phone: str) -> str:
    """取该账号当前的挑战码；过期或手机号被改过即作废（挑战必须与当时的手机号绑定）。"""
    item = _SMS_CHALLENGES.get(account_id)
    if not item:
        return ""
    code, bound_phone, expire_at = item
    if time.time() > expire_at or bound_phone != phone:
        _SMS_CHALLENGES.pop(account_id, None)
        return ""
    return code


def sms_check(store: Store, account_id: int) -> dict[str, Any]:
    """轮询一次上游挑战状态；通过则立刻换取 Cookie 入库。

    刻意做成「一次查询」而非服务端连轮：前端每 5 秒调一次，能显示进度、可随时取消，
    也不会把长耗时压在单个 request 里（CF 回源有超时）。
    """
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    phone = (acc.get("phone") or "").strip()
    if not phone:
        return {"ok": False, "message": "该账号未填写手机号"}
    code = _sms_code_of(account_id, phone)
    if not code:
        return {"ok": False, "need_restart": True, "message": "挑战码已过期，请重新点「短信验证登录」"}
    passed, message, ttl = core.sms_check(phone, code)
    if not passed:
        return {"ok": False, "waiting": True, "message": message or "尚未收到该手机号发来的短信"}
    res = core.sms_signin(phone, code)
    if not res.ok:
        store.update_account(account_id, {"cookie_ok": 0})
        return {"ok": False, "message": f"短信验证已通过，但登录失败：{res.message}"}
    _SMS_CHALLENGES.pop(account_id, None)
    out = _store_login_cookie(store, account_id, res.cookie, "登录成功（已通过短信验证），Cookie 已更新并校验通过")
    out["ttl"] = ttl
    return out


def test_telegram(store: Store, account_id: int) -> dict[str, Any]:
    acc = store.get_account(account_id)
    if not acc:
        return {"ok": False, "message": "账号不存在"}
    secrets = store.account_secrets(account_id)
    res = notify.send_telegram(
        secrets.get("tg_bot_token") or "",
        acc.get("tg_chat_id") or "",
        "\n".join(
            [
                "<b>🔔 NodeSeek 签到面板测试通知</b>",
                f"账号：<code>{notify._esc(acc.get('label') or acc.get('username') or '未命名')}</code>",
                f"时间：{_fmt_when()}",
            ]
        ),
    )
    if res.ok:
        return {"ok": True, "message": f"已送达，message_id={res.message_id}"}
    return {"ok": False, "message": f"发送失败：{res.error}"}


def run_accounts(store: Store, ids: list[int], *, trigger: str) -> list[dict[str, Any]]:
    """只跑指定账号（被风控后的重试用），同样串行、与整批任务互斥。"""
    if not RUN_LOCK.acquire(blocking=False):
        return [{"ok": False, "result": "skip", "message": "已有签到任务在运行，本次跳过", "id": i} for i in ids]
    try:
        results = []
        for idx, aid in enumerate(ids):
            if idx:
                time.sleep(ACCOUNT_GAP_SECONDS)
            results.append(run_account(store, aid, trigger=trigger))
        return results
    finally:
        RUN_LOCK.release()


def missing_today(store: Store) -> list[dict[str, Any]]:
    out = []
    for acc in store.list_accounts(only_enabled=True):
        rows = store.runs_on(acc["id"], now_str()[:10])
        if not any(r["result"] in ("success", "already") for r in rows):
            out.append(
                {
                    "id": acc["id"],
                    "label": acc.get("label") or acc.get("username") or f"#{acc['id']}",
                    "ran": bool(rows),
                    "last_result": acc.get("last_result") or "",
                }
            )
    return out
