"""路由器状态的持久化（MySQL）。

分别持久化「聊天」与「生图」最近一次成功的厂商:模型（preferred_key / image_preferred_key），
让两种请求各自缓存、互不干扰，并跨进程、跨服务重启复用：
下次请求优先命中对应缓存；候选失败或厂商停用时只清除对应缓存，回退配置顺序。

设计原则：读写失败一律降级（返回 None / False），绝不阻断实际的模型调用。
"""

from __future__ import annotations

import pymysql

from . import db
from .config import DatabaseConfig


def _read_key(conn: pymysql.connections.Connection, user_id: int, column: str) -> str | None:
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT {column} FROM router_state WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
        if not row:
            return None
        key = str(row.get(column) or "").strip()
        return key or None
    except Exception:
        # 表尚未初始化 / 连接失效 / 数据异常：静默降级，不影响主链路
        return None


def _write_key(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    sql: str,
    params: tuple,
) -> bool:
    """执行写入；原连接失效时换新连接重试，仍失败返回 False。"""
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
        conn.commit()
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    # 原连接可能已因长耗时模型调用失效，换新连接重试
    for _ in range(2):
        retry_conn = None
        try:
            retry_conn = db.connect(db_config)
            with retry_conn.cursor() as cursor:
                cursor.execute(sql, params)
            retry_conn.commit()
            return True
        except Exception:
            pass
        finally:
            if retry_conn is not None:
                try:
                    retry_conn.close()
                except Exception:
                    pass
    return False


def load_preferred(
    conn: pymysql.connections.Connection,
    user_id: int,
) -> str | None:
    """读取用户上次聊天成功的候选 key；无记录、表不存在或读取失败时返回 None。

    读取失败降级为 None：路由器会退回配置顺序，行为与未引入持久化前一致。
    """
    return _read_key(conn, user_id, "preferred_key")


def load_image_preferred(
    conn: pymysql.connections.Connection,
    user_id: int,
) -> str | None:
    """读取用户上次生图成功的候选 key（与聊天缓存分开）；失败降级返回 None。"""
    return _read_key(conn, user_id, "image_preferred_key")


def save_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
    preferred_key: str,
) -> bool:
    """写入用户聊天成功缓存；原连接失效时换新连接重试，仍失败返回 False。

    写入失败只影响缓存命中率，不影响已经成功的模型回复，因此失败不抛异常。
    """
    key = str(preferred_key or "").strip()
    if not key:
        return False

    sql = (
        "INSERT INTO router_state (user_id, preferred_key) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE preferred_key = VALUES(preferred_key), updated_at = CURRENT_TIMESTAMP"
    )
    return _write_key(conn, db_config, sql, (user_id, key))


def save_image_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
    preferred_key: str,
) -> bool:
    """写入用户生图成功缓存（只更新生图列，不影响聊天缓存）。"""
    key = str(preferred_key or "").strip()
    if not key:
        return False

    sql = (
        "INSERT INTO router_state (user_id, image_preferred_key) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE image_preferred_key = VALUES(image_preferred_key), "
        "updated_at = CURRENT_TIMESTAMP"
    )
    return _write_key(conn, db_config, sql, (user_id, key))


def clear_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
) -> bool:
    """清空用户聊天成功缓存（只清聊天列，保留生图缓存）。"""
    sql = "UPDATE router_state SET preferred_key = '' WHERE user_id = %s"
    return _write_key(conn, db_config, sql, (user_id,))


def clear_image_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
) -> bool:
    """清空用户生图成功缓存（只清生图列，保留聊天缓存）。"""
    sql = "UPDATE router_state SET image_preferred_key = '' WHERE user_id = %s"
    return _write_key(conn, db_config, sql, (user_id,))
