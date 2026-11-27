"""落盘存储：SQLite + Fernet 字段级加密。

安全边界（勿放宽）：
- NodeSeek 密码、Cookie、TG Bot Token 一律加密后入库；库文件与主密钥均 0600。
- 任何日志、任何页面回读都不输出明文密码 / Cookie / Bot Token。
- 主密钥只在首次启动时生成，不写入代码仓库。
"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken

SHANGHAI = ZoneInfo("Asia/Shanghai")

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  label           TEXT    NOT NULL DEFAULT '',
  username        TEXT    NOT NULL DEFAULT '',
  login_mode      TEXT    NOT NULL DEFAULT 'password',
  phone           TEXT    NOT NULL DEFAULT '',
  password_enc    BLOB,
  cookie_enc      BLOB,
  cookie_updated_at TEXT,
  cookie_ok       INTEGER NOT NULL DEFAULT 0,
  mode            TEXT    NOT NULL DEFAULT 'fixed',
  enabled         INTEGER NOT NULL DEFAULT 1,
  tg_enabled      INTEGER NOT NULL DEFAULT 0,
  tg_only_fail    INTEGER NOT NULL DEFAULT 0,
  tg_bot_token_enc BLOB,
  tg_chat_id      TEXT    NOT NULL DEFAULT '',
  last_run_at     TEXT,
  last_run_date   TEXT,
  last_result     TEXT,
  last_message    TEXT,
  note            TEXT    NOT NULL DEFAULT '',
  created_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id    INTEGER NOT NULL,
  ts            TEXT    NOT NULL,
  run_date      TEXT    NOT NULL,
  mode          TEXT,
  result        TEXT,
  message       TEXT,
  tg_message_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_account_date ON runs (account_id, run_date);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "schedule_mode": "fixed",        # fixed | window
    "fixed_time": "09:30",           # HH:MM
    "window_start": "09:00",
    "window_end": "21:00",
    "catch_up": "1",                 # 当天错过是否补跑
    "solver_type": "none",           # none | yescaptcha | cloudfreed | browser | selfhosted
    "solver_base": "",
    "solver_advanced": "0",          # YesCaptcha 是否用 M1 类型
}


LOGIN_MODES = ("password", "email", "sms")


def normalize_login_mode(value: str | None) -> str:
    """登录方式归一：只允许 password / email / sms，非法值回落到 password。

    对应 NodeSeek 的三种登录通道：
      password 账号密码（可能触发 2FA）
      email    邮箱动态验证码
      sms      短信动态验证（用手机发短信到指定号码完成挑战）
    """
    v = (value or "").strip().lower()
    return v if v in LOGIN_MODES else "password"


def now_str() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d")


class Store:
    def __init__(self, db_path: str | os.PathLike[str], key_path: str | os.PathLike[str]) -> None:
        self.db_path = Path(db_path)
        self.key_path = Path(key_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.fernet = Fernet(self._load_or_create_key())
        self._init_db()

    # ---------------- 主密钥 ----------------
    def _load_or_create_key(self) -> bytes:
        if self.key_path.exists():
            raw = self.key_path.read_bytes().strip()
            if raw:
                return raw
        if self._db_has_ciphertext():
            raise RuntimeError(
                f"主密钥文件 {self.key_path} 不存在或为空，但数据库 {self.db_path} 中已有密文；"
                "拒绝生成新密钥（否则所有密码/Cookie/Token 将无法解密）。请恢复原密钥文件。"
            )
        key = Fernet.generate_key()
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
        return key

    def _db_has_ciphertext(self) -> bool:
        """库文件存在且 accounts 中任一密文列非空则返回 True；库不存在/查表失败视为没有。"""
        if not self.db_path.exists():
            return False
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            row = conn.execute(
                "SELECT 1 FROM accounts WHERE "
                "(password_enc IS NOT NULL AND length(password_enc) > 0) OR "
                "(cookie_enc IS NOT NULL AND length(cookie_enc) > 0) OR "
                "(tg_bot_token_enc IS NOT NULL AND length(tg_bot_token_enc) > 0) LIMIT 1"
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False
        finally:
            conn.close()

    # ---------------- 基础 ----------------
    @contextmanager
    def _db(self):
        """每次操作自建连接并在退出时**关闭**。

        注意：sqlite3 的 `with conn:` 只提交事务、不关闭连接，
        面板长期轮询会持续堆积文件描述符，所以这里必须自己 close。
        """
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._db() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)
        os.chmod(self.db_path, 0o600)
        for k, v in DEFAULT_SETTINGS.items():
            if self.get(k) is None:
                self.set(k, v)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """轻量迁移：CREATE TABLE IF NOT EXISTS 不会给老库补列，这里显式补齐。

        幂等——已存在的列会被跳过，可在每次启动安全执行。
        """
        wanted = {
            "accounts": {
                "login_mode": "TEXT NOT NULL DEFAULT 'password'",
                "phone": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, cols in wanted.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, decl in cols.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    # ---------------- 加解密 ----------------
    def enc(self, plain: str | None) -> bytes | None:
        if plain is None or plain == "":
            return None
        return self.fernet.encrypt(plain.encode("utf-8"))

    def dec(self, blob: bytes | None) -> str:
        if not blob:
            return ""
        try:
            if isinstance(blob, str):
                blob = blob.encode("latin-1")
            return self.fernet.decrypt(bytes(blob)).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            log.warning("解密失败：%s", type(exc).__name__)
            return ""

    # ---------------- 设置 ----------------
    def get(self, key: str, default: str | None = None) -> str | None:
        with self._db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        with self._db() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def all_settings(self) -> dict[str, str]:
        with self._db() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def get_secret(self, key: str) -> str:
        return self.dec(self.get(key))

    def set_secret(self, key: str, value: str) -> None:
        if value:
            self.set(key, self.fernet.encrypt(value.encode()).decode())
        else:
            with self._db() as conn:
                conn.execute("DELETE FROM settings WHERE key=?", (key,))

    # ---------------- 账号 ----------------
    def add_account(
        self,
        *,
        label: str,
        username: str = "",
        login_mode: str = "password",
        phone: str = "",
        password: str = "",
        cookie: str = "",
        mode: str = "fixed",
        enabled: bool = True,
        tg_bot_token: str = "",
        tg_chat_id: str = "",
        tg_enabled: bool = False,
        tg_only_fail: bool = False,
        note: str = "",
    ) -> int:
        with self._db() as conn:
            cur = conn.execute(
                """INSERT INTO accounts
                   (label, username, login_mode, phone, password_enc, cookie_enc, cookie_updated_at,
                    cookie_ok, mode, enabled, tg_enabled, tg_only_fail, tg_bot_token_enc, tg_chat_id,
                    note, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    label or username or phone or f"账号{secrets.token_hex(2)}",
                    username,
                    normalize_login_mode(login_mode),
                    phone,
                    self.enc(password),
                    self.enc(cookie),
                    now_str() if cookie else None,
                    1 if cookie else 0,
                    "lucky" if mode == "lucky" else "fixed",
                    1 if enabled else 0,
                    1 if tg_enabled else 0,
                    1 if tg_only_fail else 0,
                    self.enc(tg_bot_token),
                    tg_chat_id,
                    note,
                    now_str(),
                ),
            )
            return int(cur.lastrowid)

    def update_account(self, account_id: int, fields: dict[str, Any]) -> None:
        """只更新显式传入的字段；空字符串表示清空该密文字段。"""
        col_map = {
            "label": "label",
            "username": "username",
            "login_mode": "login_mode",
            "phone": "phone",
            "mode": "mode",
            "tg_chat_id": "tg_chat_id",
            "note": "note",
            "enabled": "enabled",
            "tg_enabled": "tg_enabled",
            "tg_only_fail": "tg_only_fail",
            "cookie_ok": "cookie_ok",
        }
        secret_map = {
            "password": "password_enc",
            "cookie": "cookie_enc",
            "tg_bot_token": "tg_bot_token_enc",
        }
        sets: list[str] = []
        vals: list[Any] = []
        for key, col in col_map.items():
            if key in fields:
                sets.append(f"{col}=?")
                vals.append(fields[key])
        for key, col in secret_map.items():
            if key in fields:
                value = fields[key]
                if key == "cookie" and value:
                    sets.append("cookie_updated_at=?")
                    vals.append(now_str())
                sets.append(f"{col}=?")
                vals.append(self.enc(value))
        if not sets:
            return
        vals.append(account_id)
        with self._db() as conn:
            conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id=?", vals)

    def delete_account(self, account_id: int) -> None:
        with self._db() as conn:
            conn.execute("DELETE FROM runs WHERE account_id=?", (account_id,))
            conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(row) if row else None

    def list_accounts(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM accounts"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id"
        with self._db() as conn:
            rows = conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def account_secrets(self, account_id: int) -> dict[str, str]:
        acc = self.get_account(account_id) or {}
        return {
            "password": self.dec(acc.get("password_enc")),
            "cookie": self.dec(acc.get("cookie_enc")),
            "tg_bot_token": self.dec(acc.get("tg_bot_token_enc")),
        }

    def mark_result(
        self,
        account_id: int,
        *,
        result: str,
        message: str,
        mode: str | None = None,
        tg_message_id: str | None = None,
        cookie_ok: bool | None = None,
    ) -> None:
        with self._db() as conn:
            conn.execute(
                """UPDATE accounts
                   SET last_run_at=?, last_run_date=?, last_result=?, last_message=?,
                       cookie_ok=COALESCE(?, cookie_ok)
                   WHERE id=?""",
                (now_str(), today_str(), result, message, None if cookie_ok is None else (1 if cookie_ok else 0), account_id),
            )
            conn.execute(
                "INSERT INTO runs(account_id, ts, run_date, mode, result, message, tg_message_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (account_id, now_str(), today_str(), mode, result, message, tg_message_id),
            )

    def runs_on(self, account_id: int, date: str) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE account_id=? AND run_date=? ORDER BY id", (account_id, date)
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_runs(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT r.*, a.label AS label, a.username AS username FROM runs r "
                "LEFT JOIN accounts a ON a.id = r.account_id ORDER BY r.id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 面板口令 ----------------
    def admin_set(self) -> bool:
        return bool(self.get("admin_pw_hash"))

    def set_admin_password(self, password: str) -> None:
        salt = secrets.token_hex(16)
        digest = _hash_pw(password, salt)
        self.set("admin_pw_salt", salt)
        self.set("admin_pw_hash", digest)

    def check_admin_password(self, password: str) -> bool:
        salt = self.get("admin_pw_salt") or ""
        expected = self.get("admin_pw_hash") or ""
        if not salt or not expected:
            return False
        return secrets.compare_digest(_hash_pw(password, salt), expected)

    def session_secret(self) -> str:
        key = "session_secret"
        value = self.get(key)
        if not value:
            value = secrets.token_hex(32)
            self.set(key, value)
        return value


def _hash_pw(password: str, salt: str) -> str:
    import hashlib

    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=2**14, r=8, p=1, dklen=32)
    return dk.hex()
