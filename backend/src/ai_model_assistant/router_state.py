"""路由器状态的持久化（MySQL）。

持久化两类轻量状态，让它们跨进程、跨服务重启复用：
1. 最近一次成功的厂商:模型（preferred_key）——下次请求优先命中；
2. 候选冷却状态（cooldowns_json）——失败/熔断的模型在冷却期内被跳过，避免反复试错拖慢响应。

设计原则：读写失败一律降级（返回 None / False / 空字典），绝不阻断实际的模型调用。
"""

from __future__ import annotations

import json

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


def load_state(
    conn: pymysql.connections.Connection,
    user_id: int,
) -> tuple[str | None, dict[str, dict]]:
    """一次查询读出 (成功缓存, 冷却状态)；读取失败降级为 (None, {})。

    冷却状态只保留尚可解析的条目，损坏的 JSON 直接忽略，不影响主链路。
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT preferred_key, cooldowns_json FROM router_state WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
        if not row:
            return None, {}
        preferred = str(row.get("preferred_key") or "").strip() or None
        raw = row.get("cooldowns_json")
        cooldowns: dict[str, dict] = {}
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, dict):
                    for key, value in parsed.items():
                        if isinstance(value, dict) and str(key).strip():
                            cooldowns[str(key)] = value
            except (ValueError, TypeError):
                pass
        return preferred, cooldowns
    except Exception:
        return None, {}


def save_state(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
    preferred_key: str | None,
    cooldowns: dict[str, dict],
) -> bool:
    """一次 UPSERT 写入成功缓存与冷却状态；失败换新连接重试，仍失败返回 False。"""
    key = str(preferred_key or "").strip()
    try:
        payload = json.dumps(cooldowns, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, TypeError):
        payload = "{}"
    sql = (
        "INSERT INTO router_state (user_id, preferred_key, cooldowns_json) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE preferred_key = VALUES(preferred_key), "
        "cooldowns_json = VALUES(cooldowns_json), updated_at = CURRENT_TIMESTAMP"
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, (user_id, key, payload))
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
                cursor.execute(sql, (user_id, key, payload))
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
