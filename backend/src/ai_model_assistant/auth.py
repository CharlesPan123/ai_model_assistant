"""用户注册、登录与会话管理（MySQL / PyMySQL）。"""

from __future__ import annotations

import re
import time

import pymysql
from pymysql.cursors import DictCursor

from .db import db_to_epoch, epoch_to_db
from .security import generate_token, hash_password, sha256_hex, verify_password

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff]{3,32}$")
PASSWORD_MIN_LENGTH = 6
PASSWORD_MAX_LENGTH = 128


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _user_dict(row: dict) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "is_admin": bool(row["is_admin"]),
        "disabled": bool(row.get("disabled", 0)),
        "created_at": db_to_epoch(row["created_at"]),
    }


def _validate_credentials(username: str, password: str) -> None:
    if not isinstance(username, str) or not USERNAME_PATTERN.match(username):
        raise AuthError("用户名需为 3-32 位的字母、数字、下划线或中文")
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LENGTH:
        raise AuthError(f"密码长度至少 {PASSWORD_MIN_LENGTH} 位")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise AuthError(f"密码长度不能超过 {PASSWORD_MAX_LENGTH} 位")


def register_user(conn: pymysql.connections.Connection, username: str, password: str) -> dict:
    username = username.strip() if isinstance(username, str) else username
    _validate_credentials(username, password)

    with conn.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS c FROM users")
        count = cursor.fetchone()["c"]
        is_admin = 1 if count == 0 else 0
        try:
            cursor.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) "
                "VALUES (%s, %s, %s, %s)",
                (username, hash_password(password), is_admin, epoch_to_db(time.time())),
            )
            user_id = cursor.lastrowid
            conn.commit()
        except pymysql.err.IntegrityError as exc:
            conn.rollback()
            raise AuthError("用户名已存在", status=409) from exc
        cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
    return _user_dict(row)


def authenticate_user(conn: pymysql.connections.Connection, username: str, password: str) -> dict:
    if not isinstance(username, str) or not isinstance(password, str):
        raise AuthError("用户名或密码错误", status=401)
    with conn.cursor() as cursor:
        cursor.execute("SELECT * FROM users WHERE username = %s", (username.strip(),))
        row = cursor.fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        raise AuthError("用户名或密码错误", status=401)
    if row.get("disabled"):
        raise AuthError("账号已被禁用，请联系管理员", status=403)
    return _user_dict(row)


def create_session(conn: pymysql.connections.Connection, user_id: int, days: int = 7) -> str:
    token = generate_token(32)
    now = time.time()
    with conn.cursor() as cursor:
        # 顺手清理过期会话
        cursor.execute("DELETE FROM sessions WHERE expires_at <= %s", (epoch_to_db(now),))
        cursor.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (%s, %s, %s, %s)",
            (sha256_hex(token), user_id, epoch_to_db(now), epoch_to_db(now + days * 86400)),
        )
    conn.commit()
    return token


def get_user_by_session(
    conn: pymysql.connections.Connection, token: str | None, now: float | None = None
) -> dict | None:
    if not token:
        return None
    current = time.time() if now is None else now
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT u.* FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > %s AND u.disabled = 0
            """,
            (sha256_hex(token), epoch_to_db(current)),
        )
        row = cursor.fetchone()
    return _user_dict(row) if row else None


def delete_session(conn: pymysql.connections.Connection, token: str | None) -> None:
    if not token:
        return
    with conn.cursor() as cursor:
        cursor.execute("DELETE FROM sessions WHERE token_hash = %s", (sha256_hex(token),))
    conn.commit()


def list_users(conn: pymysql.connections.Connection) -> list[dict]:
    with conn.cursor(DictCursor) as cursor:
        cursor.execute("SELECT * FROM users ORDER BY id")
        rows = cursor.fetchall()
    return [_user_dict(row) for row in rows]


def set_user_disabled(
    conn: pymysql.connections.Connection,
    target_user_id: int,
    disabled: bool,
    *,
    actor_id: int | None = None,
) -> dict:
    """启用 / 禁用指定用户登录；禁用时同时清理该用户的登录会话。"""
    if not isinstance(disabled, bool):
        raise AuthError("禁用状态必须是布尔值")
    if actor_id is not None and target_user_id == actor_id and disabled:
        raise AuthError("不能禁用当前登录的管理员账号")
    with conn.cursor(DictCursor) as cursor:
        cursor.execute("SELECT * FROM users WHERE id = %s", (target_user_id,))
        row = cursor.fetchone()
        if row is None:
            raise AuthError("用户不存在", status=404)
        cursor.execute(
            "UPDATE users SET disabled = %s WHERE id = %s",
            (1 if disabled else 0, target_user_id),
        )
        if disabled:
            cursor.execute("DELETE FROM sessions WHERE user_id = %s", (target_user_id,))
        conn.commit()
        cursor.execute("SELECT * FROM users WHERE id = %s", (target_user_id,))
        row = cursor.fetchone()
    return _user_dict(row)
