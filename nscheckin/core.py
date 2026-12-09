"""NodeSeek 签到内核：有界 curl_cffi 客户端 + 流水确认的幂等签到。

设计约束（来自本项目既有经验，勿随意放宽）：
1. 只做 Cookie 请求、浏览器指纹、有界超时、Challenge 识别、严格 JSON 解析；
   不引入验证码外的第三方行为。
2. 幂等以"积分流水"为准：POST 前先查今日是否已有「签到收益·鸡腿」记录。
3. POST 返回超时/403/5xx/非 JSON 属**歧义结果**，绝不盲目重试，
   一律回查流水：流水里有 → 确认成功；没有 → 才是真失败。
4. 所有时间比较前统一换算到 Asia/Shanghai。
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

try:  # 允许在未安装 curl_cffi 的环境里跑离线测试
    from curl_cffi import requests as cffi
except Exception:  # pragma: no cover
    cffi = None  # type: ignore[assignment]

SHANGHAI = ZoneInfo("Asia/Shanghai")

SIGNIN_PAGE = "https://www.nodeseek.com/signIn.html"
BOARD_PAGE = "https://www.nodeseek.com/board"
SIGNIN_API = "https://www.nodeseek.com/api/account/signIn"
EMAIL_API = "https://www.nodeseek.com/api/email"
EMAIL_SIGNIN_API = "https://www.nodeseek.com/api/account/emailSignIn"
SMS_CHALLENGE_API = "https://www.nodeseek.com/api/sms-challenge/phone/{phone}"
SMS_SIGNIN_API = "https://www.nodeseek.com/api/account/smsSignIn"
SITEKEY = "0x4AAAAAAAaNy7leGjewpVyR"

# 短信动态验证是「反向」的（2026-10-15 实测老版前端 /static/js/smsSignIn.*.js）：
# 不是服务器发码给你，而是**你用该手机号发短信到对方号码**，正文 nodeseek<4位挑战码>，
# 上游收到后该手机的挑战才通过。挑战码由客户端随机生成（原前端即 Math.random 4 位）。
SMS_RECEIVER = "+1 6027538623"
SMS_TEXT_PREFIX = "nodeseek"
SMS_POLL_TIMES = 12        # 上游前端原逻辑：最多轮询 12 次
SMS_POLL_INTERVAL = 5      # 每次间隔 5 秒（合计约 60 秒）

ATTENDANCE_URL = "https://www.nodeseek.com/api/attendance?random={random}"
LEDGER_URL = "https://www.nodeseek.com/api/account/credit/page-{page}"

REQUEST_TIMEOUT = 25

# 结果语义（严格，勿把 HTTP 200 当成功）
OK = "success"       # 本次新签到成功
ALREADY = "already"  # 今日已签到
FORBIDDEN = "forbidden"  # Cloudflare 挑战/403，Cookie 可能失效
INVALID = "invalid"  # Cookie 失效 / 账号未登录
FAIL = "fail"        # 业务失败
ERROR = "error"      # 网络或解析异常
BLOCKED = "blocked"  # 服务器 IP 被 NodeSeek 的 Cloudflare 风控（与 Cookie 无关，稍后自动重试）

HOME_PAGE = "https://www.nodeseek.com/"
BLOCKED_MSG = "服务器 IP 被 NodeSeek 风控拦截（不带 Cookie 访问首页也是 403，与登录无关）"

SUCCESS_RESULTS = (OK, ALREADY)

# 指纹候选：按顺序尝试，命中第一个可用即缓存，避免每次跑满整张表。
IMPERSONATE_CANDIDATES = (
    "chrome",
    "chrome131",
    "chrome124",
    "safari18_0",
    "firefox",
)

_IMPERSONATE_CACHE: str | None = None


class Resp:
    """对响应做最小封装，便于测试替换。"""

    __slots__ = ("status", "text")

    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.text = text

    def json(self) -> Any:
        import json as _json

        return _json.loads(self.text)


class CffiClient:
    """真实客户端。测试用 FakeClient 替换 core.CLIENT 即可离线跑。"""

    def __init__(self) -> None:
        self._sessions: dict[str, Any] = {}

    def _session(self, impersonate: str):
        if impersonate not in self._sessions:
            self._sessions[impersonate] = cffi.Session(impersonate=impersonate)
        return self._sessions[impersonate]

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_data: Any = None,
        timeout: int = REQUEST_TIMEOUT,
        impersonate: str = "chrome",
    ) -> Resp:
        sess = self._session(impersonate)
        r = sess.request(
            method,
            url,
            headers=headers,
            json=json_data,
            timeout=timeout,
            allow_redirects=True,
        )
        return Resp(r.status_code, r.text)

    def login_request(
        self,
        url: str,
        *,
        data: dict[str, Any],
        headers: dict[str, str],
        timeout: int = REQUEST_TIMEOUT,
        impersonate: str = "chrome",
    ) -> tuple[Resp, str]:
        """登录需要保持会话 Cookie，返回 (响应, 会话 Cookie 串)。"""
        sess = self._session(impersonate)
        sess.get(SIGNIN_PAGE, timeout=timeout)
        r = sess.post(url, json=data, headers=headers, timeout=timeout)
        cookie = _cookies_to_string(sess)
        return Resp(r.status_code, r.text), cookie


CLIENT = CffiClient()


def _cookies_to_string(sess: Any) -> str:
    """curl_cffi 不同版本取 Cookie 的接口略有差异，做兼容。"""
    jar = getattr(sess, "cookies", None)
    if jar is None:
        return ""
    for attr in ("get_dict", "get_dict_all"):
        fn = getattr(jar, attr, None)
        if callable(fn):
            try:
                d = fn()
                if isinstance(d, dict) and d:
                    return "; ".join(f"{k}={v}" for k, v in d.items())
            except Exception:
                pass
    try:
        return "; ".join(f"{c.name}={c.value}" for c in jar.jar)  # type: ignore[attr-defined]
    except Exception:
        return ""


def _is_cf_challenge(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    return ("just a moment" in t) or ("cf-chl" in t) or ("challenge" in t and "cloudflare" in t)


# ---- 浏览器代发 --------------------------------------------------------------
# 发往 www.nodeseek.com 的请求统一交给常驻真浏览器（ns-solver /fetch）在页面里用 fetch 发出：
# TLS/HTTP2 指纹、cf_clearance 都是浏览器自己的，Cloudflare 的验证由浏览器自己过。
# （2026-12-04 复盘：curl_cffi 的 JA4 与真 Chrome 对不上，转交给它的 cf_clearance 6/6 不被认。）
# 区分两种被拦：
#   · 匿名都过不了验证 → 服务器 IP 被风控（ip_blocked() 为真，结果记 BLOCKED，稍后重试）
#   · 匿名能过、带账号被验证 → 账号 Cookie 失效（返回 403 验证页，按 Cookie 失效处理）
_BROWSER_FETCH = None               # callable(method, url, headers, body, cookie) -> dict | None
IP_BLOCK_TTL = 600                  # 最近一次「匿名都过不了」的结论保留 10 分钟
_IP_BLOCKED_AT = 0.0


class BrowserBlocked(RuntimeError):
    """浏览器匿名也过不了 Cloudflare 验证：服务器 IP 被风控。"""


def set_browser_fetch(fn) -> None:
    global _BROWSER_FETCH
    _BROWSER_FETCH = fn


def ip_blocked() -> bool:
    return bool(_IP_BLOCKED_AT) and time.time() - _IP_BLOCKED_AT < IP_BLOCK_TTL


def _via_browser(method: str, url: str, headers: dict[str, str], json_data: Any,
                 timeout: int) -> tuple[Resp | None, str | None] | None:
    """返回 None 表示浏览器代发不可用（未配置），调用方走 curl_cffi。"""
    global _IP_BLOCKED_AT
    if _BROWSER_FETCH is None or (urllib.parse.urlparse(url).hostname or "").lower() != "www.nodeseek.com":
        return None
    cookie = next((v for k, v in headers.items() if k.lower() == "cookie"), "")
    hdrs = {k: v for k, v in headers.items() if k.lower() != "cookie"}
    body = None if json_data is None else json.dumps(json_data, ensure_ascii=False)
    try:
        out = _BROWSER_FETCH(method, url, hdrs, body, cookie)
    except BrowserBlocked as exc:
        _IP_BLOCKED_AT = time.time()
        return None, f"服务器 IP 被风控：{str(exc)[:200]}"
    except Exception as exc:  # noqa: BLE001
        return None, f"浏览器代发失败：{type(exc).__name__}: {str(exc)[:200]}"
    if out is None:
        return None
    _IP_BLOCKED_AT = 0.0
    return Resp(int(out.get("status") or 0), str(out.get("text") or "")), None


def browser_get_bytes(url: str, cookie: str = "") -> bytes:
    """经常驻浏览器取主站二进制资源（如表情图片）。失败抛异常，调用方自行降级。"""
    global _IP_BLOCKED_AT
    if _BROWSER_FETCH is None:
        raise RuntimeError("浏览器代发未配置")
    if (urllib.parse.urlparse(url).hostname or "").lower() != "www.nodeseek.com":
        raise ValueError("只代取 www.nodeseek.com 的资源")
    try:
        out = _BROWSER_FETCH("GET", url, {"Accept": "image/avif,image/webp,image/png,image/*;q=0.8"},
                             None, cookie, binary=True)
    except BrowserBlocked:
        _IP_BLOCKED_AT = time.time()
        raise
    if not out:
        raise RuntimeError("浏览器代发不可用")
    if int(out.get("status") or 0) != 200 or not out.get("b64"):
        raise RuntimeError(f"取资源失败 HTTP {out.get('status')} {str(out.get('content_type') or '')[:40]}")
    return base64.b64decode(out.get("text") or "")


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_data: Any = None,
    timeout: int = REQUEST_TIMEOUT,
    allow_fingerprint_retry: bool = True,
) -> tuple[Resp | None, str, str | None]:
    """按指纹候选重试；仅在 403 且确为 CF 挑战页时才换指纹。

    重要：变更类请求（签到 POST）必须传 allow_fingerprint_retry=False —— 服务端可能
    已经入账而客户端只收到 403，跨指纹重发等于盲目重复提交。歧义结果一律回查流水定论。
    """
    global _IMPERSONATE_CACHE

    via = _via_browser(method, url, headers, json_data, timeout)
    if via is not None:
        resp, err = via
        return resp, "browser", err

    order = list(IMPERSONATE_CANDIDATES)
    if _IMPERSONATE_CACHE and _IMPERSONATE_CACHE in order:
        order.remove(_IMPERSONATE_CACHE)
        order.insert(0, _IMPERSONATE_CACHE)
    if not allow_fingerprint_retry:
        order = order[:1]

    last_resp: Resp | None = None
    last_err: str | None = None
    used = order[0]

    for ver in order:
        used = ver
        try:
            resp = CLIENT.request(method, url, headers=headers, json_data=json_data,
                                  timeout=timeout, impersonate=ver)
        except AssertionError:
            raise
        except Exception as exc:  # 指纹不被支持 / 网络异常
            last_err = f"{type(exc).__name__}: {exc}"
            continue
        _IMPERSONATE_CACHE = ver
        last_resp = resp
        if resp.status != 403:
            return resp, ver, None
        if not _is_cf_challenge(resp.text):
            return resp, ver, None
        last_err = f"403 Cloudflare challenge (impersonate={ver})"

    return last_resp, used, last_err


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------

def parse_attendance(status: int, text: str) -> tuple[str, str]:
    """把签到响应转成 (结果, 人话说明)。"""
    if status == 403:
        if _is_cf_challenge(text):
            return FORBIDDEN, "403 Cloudflare 挑战（Cookie/指纹被拦）"
        return FORBIDDEN, "403 Forbidden"
    if status in (401,):
        return INVALID, "401 未登录（Cookie 已失效）"

    try:
        payload = Resp(status, text).json()
    except Exception:
        return ERROR, f"HTTP {status} 非 JSON 响应"

    if not isinstance(payload, dict):
        return ERROR, f"HTTP {status} 响应结构异常"

    msg = str(payload.get("message") or payload.get("msg") or "").strip()

    if payload.get("success") is True or "鸡腿" in msg:
        if "已完成签到" in msg or "已签到" in msg:
            return ALREADY, msg or "今日已签到"
        return OK, msg or "签到成功"
    if "已完成签到" in msg or "已签到" in msg:
        return ALREADY, msg
    if payload.get("status") == 404:
        return INVALID, msg or "账号未登录或 Cookie 失效"
    if status >= 500:
        return ERROR, f"HTTP {status} 服务端异常"
    return FAIL, msg or f"业务失败（HTTP {status}）"


def parse_ledger(payload: Any) -> list[dict[str, Any]]:
    """兼容 list 与 dict 两种流水记录形式。"""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for rec in rows:
        item: dict[str, Any] | None = None
        if isinstance(rec, dict):
            item = {
                "amount": rec.get("amount", rec.get("value", 0)) or 0,
                "description": str(rec.get("description") or rec.get("desc") or ""),
                "timestamp": str(
                    rec.get("timestamp")
                    or rec.get("created_at")
                    or rec.get("createdAt")
                    or rec.get("time")
                    or ""
                ),
            }
        elif isinstance(rec, (list, tuple)) and len(rec) >= 4:
            item = {
                "amount": rec[0] or 0,
                "description": str(rec[2] or ""),
                "timestamp": str(rec[3] or ""),
            }
        if item:
            out.append(item)
    return out


def to_shanghai(ts: str) -> datetime | None:
    if not ts:
        return None
    raw = ts.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(SHANGHAI)


def _is_signin_reward(rec: dict[str, Any]) -> bool:
    desc = rec["description"]
    return "签到收益" in desc and "鸡腿" in desc


# --------------------------------------------------------------------------
# 流水查询（只读，用作权威状态）
# --------------------------------------------------------------------------

def fetch_ledger(cookie: str, *, pages: int = 1) -> tuple[list[dict[str, Any]] | None, str, str | None]:
    """返回 (记录, 状态, 错误)。状态 ∈ ok/invalid/forbidden/error。"""
    headers = {
        "origin": "https://www.nodeseek.com",
        "referer": BOARD_PAGE,
        "accept": "application/json, text/plain, */*",
        "cookie": cookie,
    }
    all_rows: list[dict[str, Any]] = []
    for page in range(1, pages + 1):
        resp, _ver, err = _request("GET", LEDGER_URL.format(page=page), headers=headers)
        if resp is None:
            return None, ERROR, err or "无响应"
        if resp.status == 403:
            if _is_cf_challenge(resp.text):
                return None, FORBIDDEN, "403 Cloudflare 挑战"
            return None, FORBIDDEN, "403 Forbidden"
        if resp.status in (401,):
            return None, INVALID, "401 未登录"
        try:
            payload = resp.json()
        except Exception:
            return None, ERROR, f"HTTP {resp.status} 非 JSON 响应"
        if not isinstance(payload, dict) or payload.get("success") is not True:
            msg = ""
            if isinstance(payload, dict):
                msg = str(payload.get("message") or "")
            if resp.status == 404 or "未登录" in msg or "登录" in msg:
                return None, INVALID, msg or "Cookie 失效"
            return None, ERROR, msg or f"流水接口返回异常（HTTP {resp.status}）"
        rows = parse_ledger(payload)
        all_rows.extend(rows)
        if len(rows) < 20:
            break
        time.sleep(0.3)
    return all_rows, "ok", None


def signed_today(cookie: str) -> tuple[bool | None, str, str | None]:
    """今日是否已有签到收益流水。True=已签；False=未签；None=查不到（含错误）。"""
    rows, state, err = fetch_ledger(cookie, pages=1)
    if rows is None:
        return None, state, err
    today = datetime.now(SHANGHAI).date()
    for rec in rows:
        if not _is_signin_reward(rec):
            continue
        dt = to_shanghai(rec["timestamp"])
        if dt and dt.date() == today:
            return True, f"流水确认：{dt:%H:%M} 已得 {rec['amount']} 鸡腿", None
    return False, "今日尚无签到收益流水", None


# --------------------------------------------------------------------------
# 签到
# --------------------------------------------------------------------------

@dataclass
class Outcome:
    result: str
    message: str
    lucky: bool
    confirmed: bool = False       # 是否由流水二次确认
    cookie_valid: bool | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.result in SUCCESS_RESULTS


def attendance_once(cookie: str, lucky: bool, *, timeout: int = REQUEST_TIMEOUT) -> tuple[str, str]:
    """单次 POST，不做任何形式的重复提交。"""
    headers = {
        "origin": "https://www.nodeseek.com",
        "referer": BOARD_PAGE,
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "cookie": cookie,
    }
    url = ATTENDANCE_URL.format(random="true" if lucky else "false")
    resp, _ver, err = _request(
        "POST", url, headers=headers, json_data={}, timeout=timeout, allow_fingerprint_retry=False
    )
    if resp is None:
        return ERROR, err or "无响应"
    return parse_attendance(resp.status, resp.text)


def checkin(cookie: str, lucky: bool) -> Outcome:
    """幂等签到：流水先行 → 未签才 POST → 歧义结果回查流水。"""
    if not cookie or not cookie.strip():
        return Outcome(INVALID, "未配置 Cookie", lucky, cookie_valid=False)

    pre, state, err = signed_today(cookie)
    if pre is True:
        return Outcome(ALREADY, state, lucky, confirmed=True, cookie_valid=True)
    if pre is None:
        if ip_blocked():
            return Outcome(BLOCKED, BLOCKED_MSG, lucky, cookie_valid=None)
        if state in (INVALID, FORBIDDEN):
            return Outcome(INVALID, err or "Cookie 失效", lucky, cookie_valid=False)
        # 只读接口都不通：不做盲目 POST
        return Outcome(ERROR, f"流水预检失败，已放弃签到：{err}", lucky, cookie_valid=None)

    result, msg = attendance_once(cookie, lucky)

    if result in SUCCESS_RESULTS:
        return Outcome(result, msg, lucky, cookie_valid=True)

    # 歧义结果（超时/403/5xx/非 JSON/业务失败）→ 回查流水定论
    if result in (ERROR, FORBIDDEN, FAIL):
        time.sleep(2)
        post, _state2, _err2 = signed_today(cookie)
        if post is True:
            return Outcome(OK, f"签到已由流水确认：{msg or '响应异常但已入账'}", lucky,
                           confirmed=True, cookie_valid=True)
        if post is None and ip_blocked():
            # POST 被拦在 Cloudflare 前面、流水也查不了：交给重试，重试会先查流水，不会重复签
            return Outcome(BLOCKED, f"{BLOCKED_MSG}；签到请求结果待重试时以流水确认", lucky, cookie_valid=None)
        if result == FORBIDDEN and post is False:
            return Outcome(INVALID, f"Cookie 失效或触发 Cloudflare：{msg}", lucky, cookie_valid=False)
        if post is False:
            return Outcome(ERROR if result == ERROR else FAIL, msg, lucky, cookie_valid=True)
        return Outcome(ERROR, f"{msg}；且流水二次确认不可用", lucky, cookie_valid=None)

    if result == INVALID:
        return Outcome(INVALID, msg, lucky, cookie_valid=False)

    return Outcome(result, msg, lucky, cookie_valid=None)


# --------------------------------------------------------------------------
# 登录（三种通道，契约均为 2026-10-15 实测；chunk: index-Ch-FrRLP.js=密码 / index-BKp36xgc.js=邮箱）
#   ① 密码登录      POST /api/account/signIn      body {username,password} + 头 x-captcha-token
#      · 若账号开了二次验证：响应 success=true + need2FA=true + otpSession，
#        再从**同一会话** POST /api/account/signIn body {otp_code,otp_session}（不需打码）
#      · ⚠️ 第二因子的码**可能是验证器(TOTP)，也可能是邮箱验证码**：上游这步不会自己发邮件，
#        邮箱码必须由面板调 /api/email(mode=totp) 触发发送，且必须用 email_signin 验（发/验配对）
#      · 上游另可能回 redirectEmail（「忘记 2FA → 邮箱登录」的 href，常带 ?email=）→ 走邮箱码
#   ② 邮箱验证码    POST /api/email               body {email,mode:"totp",token,source,version}
#                  POST /api/account/emailSignIn body {email,code}
#   ③ 短信动态验证  GET /api/sms-challenge/phone/<手机号>?code=<4位> → POST /api/account/smsSignIn
# --------------------------------------------------------------------------

CODE_SOURCE = "turnstile"
CODE_VERSION = "v3"


@dataclass
class LoginStep:
    """密码登录第一步的结果。status: ok / need2fa / need_email / error。

    - otp_session  ：need2fa 时回填，第二步提交动态码要用（同会话）
    - redirect_email：上游给的「邮箱验证」入口地址（前端 index-Ch-FrRLP.js 里它是个 href，
      用在「如果忘记 2FA，可以使用 邮箱登录 快捷登录」），常带 ?email= 参数
    - need_email   ：⚠️ 上游把这一步转成**邮箱验证**（实测形态：HTTP 200
      `{"success":true,"redirect":"/emailSignIn.html?email=xxx"}`，**不发任何 Cookie**）。
      这条路径既不是 need2fa、也不是失败，必须当成「需要邮箱验证码补验」来处理：
      面板要主动发码（/api/email mode=totp）再用 email_signin 验，redirect_email 里带邮箱。
    """

    status: str
    cookie: str = ""
    otp_session: str = ""
    message: str = ""
    redirect_email: str = ""


def _json_headers() -> dict[str, str]:
    """发码 / 交码 / OTP 共用的基础头（实测这几个接口都不需要 x-captcha-*）。"""
    return {
        "origin": "https://www.nodeseek.com",
        "referer": SIGNIN_PAGE,
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


def _parse_payload(payload: Any) -> tuple[bool, str, str]:
    """从登录类响应里取 (成功, 消息, otpSession)。"""
    if not isinstance(payload, dict):
        return False, "", ""
    msg = str(payload.get("message") or payload.get("msg") or "")
    session = str(payload.get("otpSession") or payload.get("otp_session") or "")
    return bool(payload.get("success")), msg, session


def _needs_2fa(payload: Any) -> bool:
    """是否需要两步验证。

    以服务端**显式字段**为准（前端：`if(a.success){if(a.need2FA){显示OTP框}}`）。
    绝不能靠 otpSession 是否存在来推断，否则普通成功若带该字段会平白弹窗。

    ⚠️ 该第二步的验证码**不一定来自验证器**：NodeSeek 的二次验证既可能是 2FA（TOTP），
    也可能是邮箱验证码。上游在密码登录这一步**不会自己发邮件**（前端 chunk 里没有 /api/email
    调用），所以若账号的二次验证是邮箱码，必须由面板主动调 /api/email(mode=totp) 触发发送，
    再把用户填回的码交给 email_signin（发码通道与验码通道必须配对）。
    """
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("need2FA") or payload.get("need2fa"))


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _email_in(value: str) -> str:
    """从裸邮箱或带 ?email= 的地址里取出邮箱；取不到返回空串。"""
    v = (value or "").strip()
    if not v:
        return ""
    if "@" in v and "?" not in v and "/" not in v:
        return v
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(v).query)
    except Exception:  # noqa: BLE001 — 上游字段不可信
        query = {}
    for key in ("email", "mail"):
        for item in query.get(key, []):
            if "@" in item:
                return item.strip()
    found = _EMAIL_RE.search(v)
    return found.group(0) if found else ""


def _redirect_email(payload: Any) -> str:
    """取上游「要求邮箱验证」的入口地址（原前端里它直接当 href 用）。取不到信号返回空串。

    实测它有三种出现位置（2026-10-16 补第 ③ 种，真实账号踩到）：
      ① 第二步响应里的 `redirectEmail`（「如果忘记 2FA，可用邮箱登录」兜底提示）；
      ② 失败响应里的 `redirectEmail`；
      ③ **成功但一个 Cookie 都不发** 时的 `redirect` —— NodeSeek 对「账号密码 + 附加邮箱验证」
         的账号就是这么标的：`{"success":true,"redirect":"/emailSignIn.html?email=xxx%40yyy"}`。
    判定尺度按字段名区分：
      · `redirectEmail` / `redirect_email` 是**专用字段**，出现即信号（值里不一定带邮箱）；
      · `redirect` 是通用字段，**必须能从中取出邮箱**才算信号 —— 否则正常登录的
        `redirect:"/"` 会被误判成「要邮箱验证」，平白弹窗。
    """
    if not isinstance(payload, dict):
        return ""
    explicit = str(payload.get("redirectEmail") or payload.get("redirect_email") or "").strip()
    if explicit:
        return explicit
    raw = str(payload.get("redirect") or "").strip()
    return raw if raw and _email_in(raw) else ""


def _email_of(payload: Any) -> str:
    """响应里能直接拿到的邮箱（`email` 字段或 redirect 类字段）。"""
    if not isinstance(payload, dict):
        return ""
    return _email_in(str(payload.get("email") or "")) or _email_in(_redirect_email(payload))


def _login_step_failed(ver: str, exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}（指纹 {ver}）"


def login_step(username: str, password: str, solver, *, timeout: int = REQUEST_TIMEOUT) -> LoginStep:
    """账号密码 + 打码登录（第一步）。需要 2FA 时返回 status='need2fa' 并带 otp_session。"""
    try:
        token = solver.solve(url=SIGNIN_PAGE, sitekey=SITEKEY)
    except Exception as exc:
        return LoginStep("error", message=f"打码失败：{type(exc).__name__}: {exc}")
    if not token:
        return LoginStep("error", message="打码失败：未取得 Turnstile token")

    # 契约：body 只有 username/password（多传 token/source 会 422 `"token" is not allowed`）；
    # token 走请求头 x-captcha-token / x-captcha-source。
    data = {"username": username, "password": password}
    headers = _json_headers()
    headers["x-captcha-token"] = token
    headers["x-captcha-source"] = CODE_SOURCE

    last_err = "登录请求失败"
    # 最多换 2 个指纹：够绕开偶发指纹问题，又不至于高频重试触发风控。
    for ver in list(IMPERSONATE_CANDIDATES)[:2]:
        try:
            resp, cookie = CLIENT.login_request(
                SIGNIN_API, data=data, headers=headers, timeout=timeout, impersonate=ver
            )
        except Exception as exc:
            last_err = _login_step_failed(ver, exc)
            continue
        try:
            payload = resp.json()
        except Exception:
            last_err = f"登录响应非 JSON（HTTP {resp.status}）"
            continue
        ok, msg, session = _parse_payload(payload)
        # 2FA 必须先判：该分支同样 success=true，但没有可用会话。
        # 判定只认服务端显式 need2FA，不能靠 otpSession 是否存在推断（避免误弹窗）。
        if _needs_2fa(payload):
            redirect = _redirect_email(payload)
            if redirect:
                msg = (
                    "该账号需要二次验证；上游同时提示可用邮箱验证码登录："
                    "验证器动态码直接填入，或点「发送邮箱验证码」收码后填入"
                )
            else:
                msg = (
                    "该账号需要二次验证：验证器动态码直接填入；"
                    "若第二因子是邮箱验证码，点「发送邮箱验证码」收码后填入"
                )
            return LoginStep("need2fa", otp_session=session, redirect_email=redirect, message=msg)
        if ok:
            if not cookie:
                # ⚠️ 实测：账号密码 + 附加邮箱验证的账号，上游会返回
                # {"success":true,"redirect":"/emailSignIn.html?email=xxx"} 且**不发任何 Cookie**。
                # 这不是失败，是「请改用邮箱验证码」的标记，必须当场交回前端（不换指纹重试）。
                redirect = _redirect_email(payload)
                if redirect:
                    email = _email_of(payload) or "本账号注册邮箱"
                    return LoginStep(
                        "need_email",
                        redirect_email=redirect,
                        message=(
                            f"密码这一步上游已受理，但要求继续做邮箱验证："
                            f"点「发送邮箱验证码」把码发到 {email}，收到后填入提交"
                        ),
                    )
                last_err = "上游返回成功但未设置会话 Cookie（可能还有一步未完成的验证）"
                continue
            return LoginStep("ok", cookie=cookie)
        last_err = msg or f"登录失败（HTTP {resp.status}）"
        redirect = _redirect_email(payload)
        if redirect:
            # 上游在失败响应里直接给了邮箱验证入口：不再换指纹重试，把信号交给前端
            return LoginStep("error", message=last_err, redirect_email=redirect)
        if resp.status == 403 or "验证" in last_err:
            # 打码 token 被拒，换指纹再试一次即可，不无限循环
            continue
        return LoginStep("error", message=last_err)
    return LoginStep("error", message=last_err)


def login(username: str, password: str, solver, *, timeout: int = REQUEST_TIMEOUT) -> tuple[str | None, str | None]:
    """兼容包装：无人值守的自动续期用。需要二次验证时按失败处理（只能人工完成）。"""
    step = login_step(username, password, solver, timeout=timeout)
    if step.status == "ok":
        return step.cookie, None
    if step.status in ("need2fa", "need_email"):
        return None, (
            "该账号需要二次验证（验证器动态码，或邮箱验证码），"
            "请在面板点「账号密码登录」后按提示补验证码"
        )
    return None, step.message


def email_send_code(email: str, solver, *, timeout: int = REQUEST_TIMEOUT) -> tuple[bool, str]:
    """请求发送邮箱登录验证码（需要打码）。返回 (ok, message)。"""
    email = (email or "").strip()
    if "@" not in email:
        return False, "该账号的「用户名」需填写注册邮箱"
    try:
        token = solver.solve(url=SIGNIN_PAGE, sitekey=SITEKEY)
    except Exception as exc:
        return False, f"打码失败：{type(exc).__name__}: {exc}"
    if not token:
        return False, "打码失败：未取得 Turnstile token"
    body = {
        "email": email,
        "mode": "totp",
        "token": token,
        "source": CODE_SOURCE,
        "version": CODE_VERSION,
    }
    try:
        resp = CLIENT.request("POST", EMAIL_API, headers=_json_headers(), json_data=body, timeout=timeout)
    except Exception as exc:
        return False, f"发送验证码失败：{type(exc).__name__}: {exc}"
    try:
        payload = resp.json()
    except Exception:
        return False, f"发送验证码失败：响应非 JSON（HTTP {resp.status}）"
    ok, msg, _session = _parse_payload(payload)
    if ok:
        return True, "验证码已发送，请查收邮箱（含垃圾邮件箱）"
    return False, msg or f"发送验证码失败（HTTP {resp.status}）"


@dataclass
class SubmitResult:
    """交码（邮箱验证码 / OTP 动态码）的结果。

    - redirect_email：上游要求转邮箱验证时回填（前端用它跳邮箱验证页）
    - error_code    ：上游错误码，如 OTP_EXPIRED_OR_NOT_EXIST（动态码过期/会话失效）
    """

    cookie: str = ""
    message: str = ""
    redirect_email: str = ""
    error_code: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.cookie)


def _submit_code(url: str, data: dict[str, str], *, timeout: int, err_prefix: str) -> SubmitResult:
    """交码类请求的公共重试壳（只对挑战类问题换指纹，不无限重试）。"""
    last = SubmitResult(message=err_prefix)
    for ver in list(IMPERSONATE_CANDIDATES)[:2]:
        try:
            resp, cookie = CLIENT.login_request(
                url, data=data, headers=_json_headers(), timeout=timeout, impersonate=ver
            )
        except Exception as exc:
            last = SubmitResult(message=_login_step_failed(ver, exc))
            continue
        try:
            payload = resp.json()
        except Exception:
            last = SubmitResult(message=f"响应非 JSON（HTTP {resp.status}）")
            continue
        ok, msg, _session = _parse_payload(payload)
        code = str(payload.get("error") or "") if isinstance(payload, dict) else ""
        redirect_email = _redirect_email(payload)
        if ok:
            if not cookie:
                last = SubmitResult(message="登录成功但未取到 Cookie")
                continue
            return SubmitResult(cookie=cookie)
        last = SubmitResult(
            message=msg or f"{err_prefix}（HTTP {resp.status}）",
            redirect_email=redirect_email,
            error_code=code,
        )
        if resp.status == 403 or "验证" in last.message:
            continue
        return last
    return last


def email_signin(email: str, code: str, *, timeout: int = REQUEST_TIMEOUT) -> SubmitResult:
    """提交邮箱验证码换 Cookie。"""
    email = (email or "").strip()
    # 邮箱验证码是长串（2026-10-18 实测 >12 位），从邮件复制常夹换行/空格：
    # 这里清掉所有空白，**且绝不截断/限长**，否则上游永远验不过。
    code = "".join((code or "").split())
    if "@" not in email or not code:
        return SubmitResult(message="需要注册邮箱与验证码")
    return _submit_code(
        EMAIL_SIGNIN_API, {"email": email, "code": code}, timeout=timeout, err_prefix="提交验证码失败"
    )


def otp_signin(otp_code: str, otp_session: str, *, timeout: int = REQUEST_TIMEOUT) -> SubmitResult:
    """二次验证第二步：提交动态码换 Cookie（不需要打码）。

    必须与第一步同一会话：CLIENT 按 impersonate 缓存 Session，两步都用候选表首个指纹，
    天然同会话（上游可能把 otp_session 与该会话绑定）。

    ⚠️ 只提交**验证器（TOTP）**动态码。若账号的第二因子是**邮箱验证码**，
    码由 /api/email(mode=totp) 发出，必须交给 email_signin（{email,code}）验证——
    发码通道与验码通道配对，别拿邮箱码来打这个接口。

    上游两条非成功分支（来源：登录页前端 index-Ch-FrRLP.js）：
      · redirectEmail 有值      → 上游提示可用邮箱验证码登录（忘记 2FA 的兜底），改走邮箱通道
      · error=OTP_EXPIRED_OR_NOT_EXIST → 动态码过期/会话失效，需重新走密码登录
    """
    otp_code = (otp_code or "").strip()
    otp_session = (otp_session or "").strip()
    if not otp_code or not otp_session:
        return SubmitResult(message="缺少动态码或会话标识（请先点「账号密码登录」）")
    return _submit_code(
        SIGNIN_API,
        {"otp_code": otp_code, "otp_session": otp_session},
        timeout=timeout,
        err_prefix="提交动态码失败",
    )


def sms_new_code() -> str:
    """生成 4 位短信挑战码（原前端就是客户端随机生成 4 位数字）。"""
    return "".join(secrets.choice("0123456789") for _ in range(4))


def sms_text(code: str) -> str:
    """用户需要用手机发送出去的短信正文。"""
    return f"{SMS_TEXT_PREFIX}{code}"


def sms_check(phone: str, code: str, *, timeout: int = REQUEST_TIMEOUT) -> tuple[bool, str, int]:
    """查询上游是否已收到该手机号发来的挑战短信。

    返回 (是否通过, 消息, 上游给出的剩余有效期秒)。GET，不需要打码。
    """
    phone = (phone or "").strip()
    if not phone:
        return False, "未配置手机号", 0
    url = SMS_CHALLENGE_API.format(phone=phone)
    if code:
        url += "?code=" + code
    try:
        resp = CLIENT.request("GET", url, headers=_json_headers(), timeout=timeout)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}", 0
    try:
        payload = resp.json()
    except Exception:
        return False, f"响应非 JSON（HTTP {resp.status}）", 0
    ok, msg, _session = _parse_payload(payload)
    ttl = 0
    if isinstance(payload, dict):
        try:
            ttl = int(payload.get("timeout") or 0)
        except (TypeError, ValueError):
            ttl = 0
    return ok, msg, ttl


def sms_signin(phone: str, code: str, *, timeout: int = REQUEST_TIMEOUT) -> SubmitResult:
    """短信挑战通过后换 Cookie（不需要打码）。"""
    phone = (phone or "").strip()
    code = (code or "").strip()
    if not phone or not code:
        return SubmitResult(message="需要手机号与挑战码")
    return _submit_code(
        SMS_SIGNIN_API, {"phone": phone, "code": code}, timeout=timeout, err_prefix="短信登录失败"
    )
