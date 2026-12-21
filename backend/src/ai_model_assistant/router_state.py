"""路由器状态的持久化（MySQL）。

持久化最近一次成功的厂商:模型（preferred_key），让它跨进程、跨服务重启复用：
下次请求优先命中该候选；候选失败或厂商停用时删除缓存，回退配置顺序。

设计原则：读写失败一律降级（返回 None / False），绝不阻断实际的模型调用。
"""

from __future__ import annotations

import pymysql

from . import db
from .config import DatabaseConfig


def load_preferred(
    conn: pymysql.connections.Connection,
    user_id: int,
) -> str | None:
    """读取用户上次成功的候选 key；无记录、表不存在或读取失败时返回 None。

    读取失败降级为 None：路由器会退回配置顺序，行为与未引入持久化前一致。
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT preferred_key FROM router_state WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
        if not row:
            return None
        key = str(row.get("preferred_key") or "").strip()
        return key or None
    except Exception:
        # 表尚未初始化 / 连接失效 / 数据异常：静默降级，不影响主链路
        return None


def save_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
    preferred_key: str,
) -> bool:
    """写入用户成功缓存；原连接失效时换新连接重试，仍失败返回 False。

    写入失败只影响缓存命中率，不影响已经成功的模型回复，因此失败不抛异常。
    """
    key = str(preferred_key or "").strip()
    if not key:
        return False

    sql = (
        "INSERT INTO router_state (user_id, preferred_key) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE preferred_key = VALUES(preferred_key), updated_at = CURRENT_TIMESTAMP"
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, (user_id, key))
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
                cursor.execute(sql, (user_id, key))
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


def clear_preferred(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
) -> bool:
    """删除用户的成功缓存（厂商停用/模型删除导致缓存失效时调用）。

    失败换新连接重试；删除失败只影响缓存命中率，不影响主链路。
    """
    sql = "DELETE FROM router_state WHERE user_id = %s"
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, (user_id,))
        conn.commit()
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    for _ in range(2):
        retry_conn = None
        try:
            retry_conn = db.connect(db_config)
            with retry_conn.cursor() as cursor:
                cursor.execute(sql, (user_id,))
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
