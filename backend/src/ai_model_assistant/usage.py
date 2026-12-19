"""API 调用日志与用量统计查询（MySQL / PyMySQL）。"""

from __future__ import annotations

import json
import time
from typing import Any

import pymysql

from .db import db_to_epoch, epoch_to_db
from .model_router import count_failovers
from .providers.registry import PROVIDER_NAMES


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _parse_attempts(raw: object) -> list[dict]:
    """把 attempts_json 解析为明细列表；空值或损坏数据返回空列表。"""
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def analyze_attempts(rows: list[dict]) -> dict:
    """从调用日志的尝试明细重算统计口径，兼容历史错误数据。

    返回：
    - failover_by_id / failover_by_provider / failover_by_key / failover_by_user：
      按各维度重算的切换次数（仅真实失败且后续还有候选）；
    - total_failover：重算后的总切换次数；
    - by_attempt：按厂商 / 模型汇总的逐次尝试统计（含 skipped / error / success 与耗时）；
    - attempts_by_id：日志 ID -> 逐次尝试明细（供最近调用记录展示）。
    明细缺失或损坏时回退到存储的 failover_count，不丢历史统计。
    """
    failover_by_id: dict[object, int] = {}
    failover_by_provider: dict[tuple[str, str], int] = {}
    failover_by_key: dict[str, int] = {}
    failover_by_user: dict[object, int] = {}
    attempts_by_id: dict[object, list[dict]] = {}
    attempt_buckets: dict[tuple[str, str], dict] = {}

    total_failover = 0
    for row in rows:
        attempts = _parse_attempts(row.get("attempts_json"))
        log_id = row.get("id")
        attempts_by_id[log_id] = attempts

        if attempts:
            failover = count_failovers(attempts)
        else:
            failover = max(0, int(row.get("failover_count") or 0))
        failover_by_id[log_id] = failover
        total_failover += failover

        provider = str(row.get("provider") or "")
        provider_key = (provider, str(row.get("model") or ""))
        failover_by_provider[provider_key] = failover_by_provider.get(provider_key, 0) + failover
        key_id = str(row.get("api_key_id") or "")
        failover_by_key[key_id] = failover_by_key.get(key_id, 0) + failover
        user_id = row.get("user_id")
        failover_by_user[user_id] = failover_by_user.get(user_id, 0) + failover

        for item in attempts:
            if not isinstance(item, dict):
                continue
            bucket_key = (str(item.get("provider") or ""), str(item.get("model") or ""))
            bucket = attempt_buckets.setdefault(
                bucket_key,
                {
                    "provider": bucket_key[0],
                    "provider_name": str(item.get("provider_name") or ""),
                    "model": bucket_key[1],
                    "attempts": 0,
                    "success": 0,
                    "error": 0,
                    "skipped": 0,
                    "total_duration_ms": 0,
                },
            )
            if not bucket["provider_name"] and item.get("provider_name"):
                bucket["provider_name"] = str(item["provider_name"])
            bucket["attempts"] += 1
            status = str(item.get("status") or "")
            if status in ("success", "error", "skipped"):
                bucket[status] += 1
            bucket["total_duration_ms"] += max(0, int(item.get("duration_ms") or 0))

    by_attempt = []
    for bucket in attempt_buckets.values():
        provider = bucket["provider"]
        bucket["provider_name"] = (
            bucket["provider_name"] or PROVIDER_NAMES.get(provider, provider)
        )
        attempts_count = bucket["attempts"]
        bucket["avg_duration_ms"] = (
            round(bucket["total_duration_ms"] / attempts_count) if attempts_count else 0
        )
        by_attempt.append(bucket)
    by_attempt.sort(key=lambda item: (-item["attempts"], item["provider"], item["model"]))

    return {
        "failover_by_id": failover_by_id,
        "failover_by_provider": failover_by_provider,
        "failover_by_key": failover_by_key,
        "failover_by_user": failover_by_user,
        "total_failover": total_failover,
        "by_attempt": by_attempt,
        "attempts_by_id": attempts_by_id,
    }


def log_request(
    conn: pymysql.connections.Connection,
    *,
    user_id: int,
    api_key_id: str,
    provider: str,
    provider_name: str,
    model: str,
    status: str,
    duration_ms: int,
    failover_count: int,
    attempts: list[dict],
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    error: str = "",
) -> int:
    """记录一次统一接口调用（无论成功失败），返回日志 ID。"""
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO usage_logs (
                user_id, api_key_id, provider, provider_name, model, status,
                duration_ms, failover_count, attempts_json,
                prompt_tokens, completion_tokens, total_tokens, error, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user_id,
                api_key_id,
                provider[:32],
                provider_name[:64],
                model[:128],
                status,
                max(0, int(duration_ms)),
                max(0, int(failover_count)),
                json.dumps(attempts, ensure_ascii=False),
                max(0, int(prompt_tokens)),
                max(0, int(completion_tokens)),
                max(0, int(total_tokens)),
                _truncate(error or "", 500),
                epoch_to_db(time.time()),
            ),
        )
        log_id = cursor.lastrowid
    conn.commit()
    return log_id


def _build_filters(user_id: int | None, api_key_id: str | None) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("__ALIAS__.user_id = %s")
        params.append(user_id)
    if api_key_id:
        clauses.append("__ALIAS__.api_key_id = %s")
        params.append(api_key_id)
    return (" AND ".join(clauses) if clauses else "1 = 1"), params


def get_stats(
    conn: pymysql.connections.Connection,
    *,
    user_id: int | None = None,
    api_key_id: str | None = None,
    recent_limit: int = 50,
) -> dict:
    """返回用量总览、按厂商/模型、按 API Key、按用户汇总及最近调用记录。"""

    def where(alias: str) -> tuple[str, list[Any]]:
        condition, params = _build_filters(user_id, api_key_id)
        return condition.replace("__ALIAS__.", f"{alias}."), params

    with conn.cursor() as cursor:
        condition, params = where("l")

        # 先取回筛选范围内所有日志的明细，用于重算切换次数与逐次尝试统计（兼容历史错误数据）
        cursor.execute(
            f"""
            SELECT l.id, l.provider, l.model, l.api_key_id, l.user_id,
                   l.failover_count, l.attempts_json
            FROM usage_logs l
            WHERE {condition}
            ORDER BY l.id DESC
            """,
            params,
        )
        analysis = analyze_attempts(cursor.fetchall() or [])

        cursor.execute(
            f"""
            SELECT
                COUNT(*) AS requests,
                COALESCE(SUM(CASE WHEN l.status = 'success' THEN 1 ELSE 0 END), 0) AS success,
                COALESCE(SUM(CASE WHEN l.status = 'success' THEN 0 ELSE 1 END), 0) AS failed,
                COALESCE(SUM(l.duration_ms), 0) AS total_duration_ms,
                COALESCE(SUM(l.failover_count), 0) AS failover_count,
                COALESCE(SUM(l.prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(l.completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(l.total_tokens), 0) AS total_tokens
            FROM usage_logs l
            WHERE {condition}
            """,
            params,
        )
        totals_row = cursor.fetchone() or {}
        totals = {
            "requests": int(totals_row.get("requests") or 0),
            "success": int(totals_row.get("success") or 0),
            "failed": int(totals_row.get("failed") or 0),
            "total_duration_ms": int(totals_row.get("total_duration_ms") or 0),
            "failover_count": int(totals_row.get("failover_count") or 0),
            "prompt_tokens": int(totals_row.get("prompt_tokens") or 0),
            "completion_tokens": int(totals_row.get("completion_tokens") or 0),
            "total_tokens": int(totals_row.get("total_tokens") or 0),
        }
        totals["failover_count"] = analysis["total_failover"]
        totals["avg_duration_ms"] = (
            round(totals["total_duration_ms"] / totals["requests"]) if totals["requests"] else 0
        )

        cursor.execute(
            f"""
            SELECT
                l.provider, l.provider_name, l.model,
                COUNT(*) AS requests,
                COALESCE(SUM(l.duration_ms), 0) AS total_duration_ms,
                COALESCE(SUM(l.failover_count), 0) AS failover_count,
                COALESCE(SUM(l.prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(l.completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(l.total_tokens), 0) AS total_tokens
            FROM usage_logs l
            WHERE {condition} AND l.provider <> ''
            GROUP BY l.provider, l.provider_name, l.model
            ORDER BY requests DESC, l.provider, l.model
            """,
            params,
        )
        by_provider = []
        for row in cursor.fetchall():
            requests = int(row["requests"] or 0)
            total_ms = int(row["total_duration_ms"] or 0)
            provider_id = row["provider"]
            by_provider.append(
                {
                    "provider": provider_id,
                    "provider_name": row["provider_name"] or PROVIDER_NAMES.get(provider_id, provider_id),
                    "model": row["model"],
                    "requests": requests,
                    "total_duration_ms": total_ms,
                    "avg_duration_ms": round(total_ms / requests) if requests else 0,
                    "failover_count": analysis["failover_by_provider"].get(
                        (provider_id, str(row["model"] or "")), 0
                    ),
                    "prompt_tokens": int(row["prompt_tokens"] or 0),
                    "completion_tokens": int(row["completion_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                }
            )

        cursor.execute(
            f"""
            SELECT
                l.api_key_id,
                COALESCE(k.name, '(已删除)') AS name,
                COALESCE(u.username, '未知') AS owner,
                COUNT(*) AS requests,
                COALESCE(SUM(l.duration_ms), 0) AS total_duration_ms,
                COALESCE(SUM(l.failover_count), 0) AS failover_count,
                COALESCE(SUM(l.total_tokens), 0) AS total_tokens,
                MAX(l.created_at) AS last_used_at
            FROM usage_logs l
            LEFT JOIN api_keys k ON k.id = l.api_key_id
            LEFT JOIN users u ON u.id = l.user_id
            WHERE {condition}
            GROUP BY l.api_key_id, k.name, u.username
            ORDER BY requests DESC, l.api_key_id
            """,
            params,
        )
        by_key = [
            {
                "api_key_id": row["api_key_id"],
                "name": row["name"],
                "owner": row["owner"],
                "requests": int(row["requests"] or 0),
                "total_duration_ms": int(row["total_duration_ms"] or 0),
                "failover_count": analysis["failover_by_key"].get(
                    str(row["api_key_id"] or ""), 0
                ),
                "total_tokens": int(row["total_tokens"] or 0),
                "last_used_at": db_to_epoch(row["last_used_at"]),
            }
            for row in cursor.fetchall()
        ]

        cursor.execute(
            f"""
            SELECT
                l.user_id,
                COALESCE(u.username, '未知') AS username,
                COUNT(*) AS requests,
                COALESCE(SUM(l.duration_ms), 0) AS total_duration_ms,
                COALESCE(SUM(l.failover_count), 0) AS failover_count,
                COALESCE(SUM(l.total_tokens), 0) AS total_tokens
            FROM usage_logs l
            LEFT JOIN users u ON u.id = l.user_id
            WHERE {condition}
            GROUP BY l.user_id, u.username
            ORDER BY requests DESC, l.user_id
            """,
            params,
        )
        by_user = [
            {
                "user_id": row["user_id"],
                "username": row["username"],
                "requests": int(row["requests"] or 0),
                "total_duration_ms": int(row["total_duration_ms"] or 0),
                "failover_count": analysis["failover_by_user"].get(row["user_id"], 0),
                "total_tokens": int(row["total_tokens"] or 0),
            }
            for row in cursor.fetchall()
        ]

        cursor.execute(
            f"""
            SELECT
                l.id, l.user_id, u.username, l.api_key_id, k.name AS key_name,
                l.provider, l.provider_name, l.model, l.status, l.duration_ms,
                l.failover_count, l.prompt_tokens, l.completion_tokens, l.total_tokens,
                l.error, l.created_at
            FROM usage_logs l
            LEFT JOIN users u ON u.id = l.user_id
            LEFT JOIN api_keys k ON k.id = l.api_key_id
            WHERE {condition}
            ORDER BY l.id DESC
            LIMIT %s
            """,
            params + [max(1, min(int(recent_limit), 200))],
        )
        recent = [
            {
                "id": row["id"],
                "user_id": row["user_id"],
                "username": row["username"] or "未知",
                "api_key_id": row["api_key_id"],
                "key_name": row["key_name"] or "(已删除)",
                "provider": row["provider"],
                "provider_name": row["provider_name"]
                or PROVIDER_NAMES.get(row["provider"], row["provider"]),
                "model": row["model"],
                "status": row["status"],
                "duration_ms": int(row["duration_ms"] or 0),
                "failover_count": analysis["failover_by_id"].get(row["id"], 0),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "error": row["error"],
                "created_at": db_to_epoch(row["created_at"]),
                "attempts": analysis["attempts_by_id"].get(row["id"], []),
            }
            for row in cursor.fetchall()
        ]

    return {
        "totals": totals,
        "by_provider": by_provider,
        "by_key": by_key,
        "by_user": by_user,
        "by_attempt": analysis["by_attempt"],
        "recent": recent,
    }
