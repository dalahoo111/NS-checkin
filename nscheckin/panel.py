"""Flask 面板：单口令登录 + 多账号管理 + 立即签到 + 定时设置。

安全取舍（单用户自用面板，够用且不过度设计）：
- 会话 Cookie 签名密钥随机生成并落库；HttpOnly + SameSite=Lax。
- 所有写操作要求 CSRF token（放在会话里，JS 通过请求头携带）。
- 登录失败计数内存限速，连续 5 次锁 5 分钟。
- 页面与接口都不回显密码 / Cookie / Bot Token 明文。
"""

from __future__ import annotations

import functools
import os
import re
import secrets
import threading
import time
from typing import Any, Callable

from flask import Flask, jsonify, redirect, render_template, request, session, url_for

from . import bridge as bridge_mod
from . import service
from . import solvers
from .store import Store, normalize_login_mode

LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 300


def _login_check(
    login_mode: str, username: str, phone: str, password: str, *, has_stored_password: bool = False
) -> str:
    """按登录方式校验身份字段是否齐全；返回错误文案（空串 = 通过）。

    三种方式对应 NodeSeek 的三条登录通道，身份字段各不相同：
      password → 用户名/邮箱 + 密码（可触发 2FA）
      email    → 注册邮箱（登录时收动态验证码）
      sms      → 手机号（登录时用该号发短信到上游号码完成挑战）
    """
    if login_mode == "password":
        if not username:
            return "「账号密码」方式需要填写用户名（或注册邮箱）"
        if not password and not has_stored_password:
            return "「账号密码」方式需要填写密码"
    elif login_mode == "email":
        if "@" not in username:
            return "「邮箱验证码」方式需要在「用户名 / 邮箱」里填写注册邮箱"
    elif login_mode == "sms":
        if not phone:
            return "「短信验证」方式需要填写手机号（含国家码，如 +8613800138000）"
    return ""

_fail_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


def create_app(store: Store, sched) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.secret_key = store.session_secret()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("NS_PANEL_INSECURE_COOKIE") != "1",
        MAX_CONTENT_LENGTH=1 * 1024 * 1024,
    )

    # ---------------- 工具 ----------------
    def _csrf() -> str:
        token = session.get("csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf"] = token
        return token

    def require_csrf() -> bool:
        try:
            sent = request.headers.get("X-CSRF-Token") or (request.form.get("csrf") if request.form else "")
            return bool(sent) and secrets.compare_digest(
                str(sent).encode("utf-8"), str(session.get("csrf") or "").encode("utf-8")
            )
        except Exception:  # noqa: BLE001 — 任何异常一律视为校验失败，不能变成 500
            return False

    def login_required(view: Callable):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if not session.get("authed"):
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "message": "未登录"}), 401
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapper

    def write_required(view: Callable):
        @functools.wraps(view)
        @login_required
        def wrapper(*args, **kwargs):
            if request.method == "POST" and not require_csrf():
                return jsonify({"ok": False, "message": "CSRF 校验失败，请刷新页面"}), 400
            return view(*args, **kwargs)

        return wrapper

    def account_public(acc: dict[str, Any]) -> dict[str, Any]:
        runs = store.runs_on(acc["id"], time.strftime("%Y-%m-%d"))
        today_ok = any(r["result"] in ("success", "already") for r in runs)
        return {
            "id": acc["id"],
            "label": acc.get("label") or "",
            "username": acc.get("username") or "",
            "login_mode": normalize_login_mode(acc.get("login_mode")),
            "phone": acc.get("phone") or "",
            "mode": acc.get("mode") or "fixed",
            "enabled": bool(acc.get("enabled")),
            "note": acc.get("note") or "",
            "cookie_ok": bool(acc.get("cookie_ok")),
            "cookie_updated_at": acc.get("cookie_updated_at") or "",
            "has_password": bool(acc.get("password_enc")),
            "has_cookie": bool(acc.get("cookie_enc")),
            "tg_enabled": bool(acc.get("tg_enabled")),
            "tg_only_fail": bool(acc.get("tg_only_fail")),
            "tg_chat_id": acc.get("tg_chat_id") or "",
            "has_tg_token": bool(acc.get("tg_bot_token_enc")),
            "last_run_at": acc.get("last_run_at") or "",
            "last_result": acc.get("last_result") or "",
            "last_message": acc.get("last_message") or "",
            "today_ok": today_ok,
            "today_runs": len(runs),
        }

    def settings_public() -> dict[str, Any]:
        s = store.all_settings()
        key = store.get_secret("solver_client_key")
        return {
            "schedule_mode": s.get("schedule_mode") or "fixed",
            "fixed_time": s.get("fixed_time") or "09:30",
            "window_start": s.get("window_start") or "09:00",
            "window_end": s.get("window_end") or "21:00",
            "catch_up": s.get("catch_up") == "1",
            "solver_type": s.get("solver_type") or "none",
            "solver_base": s.get("solver_base") or "",
            "solver_advanced": s.get("solver_advanced") == "1",
            "solver_ready": solvers.solver_ready(s, key),
            "has_solver_key": bool(key),
        }

    # ---------------- 登录 ----------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = ""
        if request.method == "POST":
            ip = request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"
            now = time.time()
            with _fail_lock:
                hits = [t for t in _fails.get(ip, []) if now - t < LOGIN_LOCK_SECONDS]
                _fails[ip] = hits
                locked = len(hits) >= LOGIN_MAX_FAILS

            if locked:
                error = "尝试次数过多，请 5 分钟后再试"
            else:
                password = request.form.get("password") or ""
                if store.check_admin_password(password):
                    with _fail_lock:
                        _fails.pop(ip, None)
                    session.clear()
                    session["authed"] = True
                    session["csrf"] = secrets.token_urlsafe(32)
                    return redirect(url_for("index"))
                with _fail_lock:
                    _fails.setdefault(ip, []).append(now)
                error = "口令不正确"
        return render_template("login.html", error=error, is_first=not store.admin_set())

    @app.route("/logout", methods=["POST", "GET"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------------- 页面 ----------------
    @app.route("/")
    @login_required
    def index():
        return render_template("index.html", csrf=_csrf())

    @app.route("/api/state")
    @login_required
    def api_state():
        return jsonify(
            {
                "ok": True,
                "accounts": [account_public(a) for a in store.list_accounts()],
                "settings": settings_public(),
                "schedule": sched.describe(),
                "runs": store.recent_runs(40),
                "missing_today": service.missing_today(store),
            }
        )

    # ---------------- 账号 ----------------
    @app.post("/api/accounts")
    @write_required
    def api_account_create():
        form = request.form
        label = (form.get("label") or "").strip()
        username = (form.get("username") or "").strip()
        phone = (form.get("phone") or "").strip()
        login_mode = normalize_login_mode(form.get("login_mode"))
        password = form.get("password") or ""
        if not label and not username and not phone:
            return jsonify({"ok": False, "message": "请至少填写备注名或账号标识"}), 400
        err = _login_check(login_mode, username, phone, password)
        if err:
            return jsonify({"ok": False, "message": err}), 400
        acc_id = store.add_account(
            label=label,
            username=username,
            login_mode=login_mode,
            phone=phone,
            password=password,
            mode=form.get("mode") or "fixed",
            enabled=form.get("enabled") == "1",
            tg_bot_token=(form.get("tg_bot_token") or "").strip(),
            tg_chat_id=(form.get("tg_chat_id") or "").strip(),
            tg_enabled=form.get("tg_enabled") == "1",
            tg_only_fail=form.get("tg_only_fail") == "1",
            note=(form.get("note") or "").strip(),
        )
        return jsonify({"ok": True, "message": "账号已添加", "id": acc_id})

    @app.post("/api/accounts/<int:account_id>")
    @write_required
    def api_account_update(account_id: int):
        acc = store.get_account(account_id)
        if not acc:
            return jsonify({"ok": False, "message": "账号不存在"}), 404
        form = request.form
        fields: dict[str, Any] = {}
        for plain in ("label", "username", "note", "mode", "tg_chat_id", "phone"):
            if plain in form:
                fields[plain] = (form.get(plain) or "").strip()
        if "mode" in fields and fields["mode"] not in ("fixed", "lucky"):
            fields["mode"] = "fixed"
        if "login_mode" in form:
            fields["login_mode"] = normalize_login_mode(form.get("login_mode"))
        for flag in ("enabled", "tg_enabled", "tg_only_fail"):
            if flag in form:
                fields[flag] = 1 if form.get(flag) == "1" else 0
        # 密文字段：留空表示不修改，避免误清空
        for secret_field in ("password", "tg_bot_token"):
            if secret_field in form and (form.get(secret_field) or "").strip():
                fields[secret_field] = form.get(secret_field).strip()
        # 登录方式 / 身份字段完整性（密码留空 = 不改，按库里已有的判断）
        cur = store.account_secrets(account_id)
        err = _login_check(
            fields.get("login_mode", normalize_login_mode(acc.get("login_mode"))),
            fields.get("username", acc.get("username") or ""),
            fields.get("phone", acc.get("phone") or ""),
            fields.get("password", ""),
            has_stored_password=bool(cur.get("password")),
        )
        if err:
            return jsonify({"ok": False, "message": err}), 400
        store.update_account(account_id, fields)
        return jsonify({"ok": True, "message": "已保存"})

    @app.post("/api/accounts/<int:account_id>/delete")
    @write_required
    def api_account_delete(account_id: int):
        if not store.get_account(account_id):
            return jsonify({"ok": False, "message": "账号不存在"}), 404
        store.delete_account(account_id)
        return jsonify({"ok": True, "message": "已删除"})

    @app.post("/api/accounts/<int:account_id>/checkin")
    @write_required
    def api_account_checkin(account_id: int):
        if not store.get_account(account_id):
            return jsonify({"ok": False, "message": "账号不存在"}), 404
        result = service.run_account(store, account_id, trigger="manual")
        return jsonify(result)

    def _login_reply(account_id: int, action: str, result: dict):
        """登录类操作的统一出口：先留痕（journal，邮箱掩码）再原样返回。"""
        try:
            service.log_login_result(account_id, action, result)
        except Exception:  # noqa: BLE001 — 留痕失败绝不影响登录本身
            pass
        return jsonify(result)

    @app.post("/api/accounts/<int:account_id>/relogin")
    @write_required
    def api_account_relogin(account_id: int):
        return _login_reply(account_id, "relogin", service.relogin(store, account_id))

    @app.post("/api/accounts/<int:account_id>/email-code")
    @write_required
    def api_account_email_code(account_id: int):
        """半自动第一步：打码后请求发送邮箱登录验证码。"""
        return _login_reply(account_id, "email-code", service.send_email_code(store, account_id))

    @app.post("/api/accounts/<int:account_id>/email-login")
    @write_required
    def api_account_email_login(account_id: int):
        """半自动第二步：提交用户从邮箱取回的验证码换 Cookie。"""
        code = (request.form.get("code") or "").strip()
        return _login_reply(account_id, "email-login", service.email_login(store, account_id, code))

    @app.post("/api/accounts/<int:account_id>/otp")
    @write_required
    def api_account_otp(account_id: int):
        """密码登录的 2FA 第二步：提交动态码与 otpSession 换 Cookie。"""
        otp_code = (request.form.get("otp_code") or "").strip()
        otp_session = (request.form.get("otp_session") or "").strip()
        return _login_reply(account_id, "otp", service.otp_login(store, account_id, otp_code, otp_session))

    @app.post("/api/accounts/<int:account_id>/sms-start")
    @write_required
    def api_account_sms_start(account_id: int):
        """短信动态验证第一步：生成挑战码并给出「发什么短信、发到哪里」。"""
        return _login_reply(account_id, "sms-start", service.sms_start(store, account_id))

    @app.post("/api/accounts/<int:account_id>/sms-check")
    @write_required
    def api_account_sms_check(account_id: int):
        """短信动态验证第二步：轮询一次上游挑战（前端每 5 秒调一次）。"""
        return _login_reply(account_id, "sms-check", service.sms_check(store, account_id))

    @app.post("/api/accounts/<int:account_id>/test-tg")
    @write_required
    def api_account_test_tg(account_id: int):
        return jsonify(service.test_telegram(store, account_id))

    @app.post("/api/run-all")
    @write_required
    def api_run_all():
        results = service.run_all(store, trigger="manual")
        ok = sum(1 for r in results if r.get("ok"))
        return jsonify({"ok": True, "message": f"完成：{ok}/{len(results)} 成功", "results": results})

    # ---------------- 设置 ----------------
    @app.post("/api/settings")
    @write_required
    def api_settings():
        form = request.form
        # 先整体校验：任一字段不合法就 400，不写入任何字段
        text_values: dict[str, str] = {}
        for key in ("schedule_mode", "fixed_time", "window_start", "window_end", "solver_type", "solver_base"):
            if key in form:
                text_values[key] = (form.get(key) or "").strip()
        hhmm = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
        bad = ""
        if "schedule_mode" in text_values and text_values["schedule_mode"] not in ("fixed", "window"):
            bad = "schedule_mode 只能是 fixed 或 window"
        for key in ("fixed_time", "window_start", "window_end"):
            if not bad and key in text_values and not hhmm.match(text_values[key]):
                bad = f"{key} 必须是 HH:MM（00:00 到 23:59）"
        if (
            not bad
            and "solver_type" in text_values
            and text_values["solver_type"] not in ("none", "yescaptcha", "cloudfreed", "browser", "selfhosted")
        ):
            bad = "solver_type 只能是 none、yescaptcha、cloudfreed、browser、selfhosted"
        if (
            not bad
            and text_values.get("solver_base")
            and not text_values["solver_base"].startswith(("http://", "https://"))
        ):
            bad = "solver_base 必须以 http:// 或 https:// 开头"
        if bad:
            return jsonify({"ok": False, "message": bad}), 400
        for key, value in text_values.items():
            store.set(key, value)
        for key in ("catch_up", "solver_advanced"):
            if key in form:
                store.set(key, "1" if form.get(key) == "1" else "0")
        if "solver_client_key" in form and (form.get("solver_client_key") or "").strip():
            store.set_secret("solver_client_key", form.get("solver_client_key").strip())
        sched.reload()
        return jsonify({"ok": True, "message": "设置已保存并已重新排程"})

    @app.post("/api/admin-password")
    @write_required
    def api_admin_password():
        new_password = (request.form.get("new_password") or "").strip()
        if len(new_password) < 8:
            return jsonify({"ok": False, "message": "新口令至少 8 位"}), 400
        if store.admin_set() and not store.check_admin_password(request.form.get("current_password") or ""):
            return jsonify({"ok": False, "message": "当前口令不正确"}), 400
        store.set_admin_password(new_password)
        return jsonify({"ok": True, "message": "面板口令已更新"})

    @app.get("/healthz")
    def healthz():
        """无鉴权健康检查：只暴露服务自身可用性，不含账号信息与凭据。

        `scheduler` 字段让监控能区分「进程活着」与「排程真的加载了」：
        调度器未启动或没有注册任何任务时返回 not-ready。
        """
        try:
            inner = getattr(sched, "sched", None)
            running = bool(inner is not None and inner.running)
            jobs = len(inner.get_jobs()) if running else 0
        except Exception:
            running, jobs = False, 0
        # 私信桥：bridge 为 up/down/off，Kuma 用关键字 "bridge":"up" 单独监控；detail 只给原因码。
        bridge, bridge_detail = bridge_mod.health()
        return jsonify(
            {
                "ok": True,
                "ts": int(time.time()),
                "scheduler": "ready" if (running and jobs) else "not-ready",
                "bridge": bridge,
                "bridge_detail": bridge_detail,
            }
        )

    return app
