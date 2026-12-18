"""项目 API Key 管理：创建、列表、校验、吊销（MySQL / PyMySQL）。

API Key 明文只在创建时返回一次，数据库仅保存 SHA-256 哈希与前缀/末四位用于展示。
"""

from __future__ import annotations

import secrets
import time

import pymysql

from .db import db_to_epoch, epoch_to_db
from .security import sha256_hex

KEY_PREFIX = "sk-aima-"
KEY_ID_PREFIX = "key_"
NAME_MAX_LENGTH = 50


class ApiKeyError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def mask_key(key_prefix: str, key_last4: str) -> str:
    return f"{key_prefix}****{key_last4}"


def _row_to_item(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "key": mask_key(row["key_prefix"], row["key_last4"]),
        "created_at": db_to_epoch(row["created_at"]),
        "last_used_at": db_to_epoch(row["last_used_at"]),
        "user_id": row["user_id"],
        "owner": row.get("owner", ""),
    }


def create_key(conn: pymysql.connections.Connection, user_id: int, name: str) -> tuple[dict, str]:
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        raise ApiKeyError("请输入 API Key 名称")
    if len(name) > NAME_MAX_LENGTH:
        raise ApiKeyError(f"名称不能超过 {NAME_MAX_LENGTH} 个字符")

    key_id = KEY_ID_PREFIX + secrets.token_hex(8)
    raw_key = KEY_PREFIX + secrets.token_hex(24)
    prefix_len = len(KEY_PREFIX) + 4
    key_prefix = raw_key[:prefix_len]
    key_last4 = raw_key[-4:]
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO api_keys (id, user_id, name, key_hash, key_prefix, key_last4, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (key_id, user_id, name, sha256_hex(raw_key), key_prefix, key_last4, epoch_to_db(time.time())),
        )
        cursor.execute(
            """
            SELECT k.*, u.username AS owner FROM api_keys k
            JOIN users u ON u.id = k.user_id WHERE k.id = %s
            """,
            (key_id,),
        )
        row = cursor.fetchone()
    conn.commit()
    return _row_to_item(row), raw_key


def list_keys(conn: pymysql.connections.Connection, user_id: int | None = None) -> list[dict]:
    sql = """
        SELECT k.*, u.username AS owner FROM api_keys k
        JOIN users u ON u.id = k.user_id
        WHERE k.revoked = 0
    """
    params: list = []
    if user_id is not None:
        sql += " AND k.user_id = %s"
        params.append(user_id)
    sql += " ORDER BY k.created_at DESC, k.id"
    with conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    return [_row_to_item(row) for row in rows]


def revoke_key(conn: pymysql.connections.Connection, key_id: str, actor: dict) -> None:
    with conn.cursor() as cursor:
        cursor.execute("SELECT * FROM api_keys WHERE id = %s AND revoked = 0", (key_id,))
        row = cursor.fetchone()
        if row is None:
            raise ApiKeyError("API Key 不存在或已删除", status=404)
        if not actor.get("is_admin") and row["user_id"] != actor["id"]:
            raise ApiKeyError("无权删除他人的 API Key", status=403)
        cursor.execute(
            "UPDATE api_keys SET revoked = 1, revoked_at = %s WHERE id = %s",
            (epoch_to_db(time.time()), key_id),
        )
    conn.commit()


def verify_key(conn: pymysql.connections.Connection, raw_key: str | None) -> dict | None:
    if not raw_key or not raw_key.startswith(KEY_PREFIX):
        return None
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT k.*, u.username AS owner, u.is_admin AS owner_is_admin
            FROM api_keys k JOIN users u ON u.id = k.user_id
            WHERE k.key_hash = %s AND k.revoked = 0
            """,
            (sha256_hex(raw_key),),
        )
        row = cursor.fetchone()
    return row


def touch_last_used(conn: pymysql.connections.Connection, key_id: str) -> None:
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE api_keys SET last_used_at = %s WHERE id = %s",
            (epoch_to_db(time.time()), key_id),
        )
    conn.commit()
