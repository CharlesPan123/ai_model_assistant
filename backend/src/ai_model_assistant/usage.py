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


def _parse_context(raw: object) -> dict:
    """把 context_json 解析为构成对象；空值或损坏数据返回空字典。"""
    if not raw:
        return {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def last_attempt_target(attempts: list[dict] | None) -> tuple[str, str, str]:
    """从逐次尝试明细里取最后一次实际调用的厂商 / 模型。

    失败请求据此在「厂商 / 模型」列仍写上最后尝试的模型；优先取非 skipped 的明细，
    若全部被跳过则退回最后一个带模型的明细。
    """
    items = [item for item in (attempts or []) if isinstance(item, dict)]

    def pick(item: dict) -> tuple[str, str, str]:
        provider = str(item.get("provider") or "")
        return (
            provider,
            str(item.get("provider_name") or "") or PROVIDER_NAMES.get(provider, provider),
            str(item.get("model") or ""),
        )

    for item in reversed(items):
        if str(item.get("status") or "") == "skipped":
            continue
        provider, provider_name, model = pick(item)
        if provider or model:
            return provider, provider_name, model
    for item in reversed(items):
        provider, provider_name, model = pick(item)
        if provider or model:
            return provider, provider_name, model
    return "", "", ""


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
                    "cache_hits": 0,
                    "total_duration_ms": 0,
                },
            )
            if not bucket["provider_name"] and item.get("provider_name"):
                bucket["provider_name"] = str(item["provider_name"])
            bucket["attempts"] += 1
            status = str(item.get("status") or "")
            if status in ("success", "error", "skipped"):
                bucket[status] += 1
            if item.get("cache_hit"):
                bucket["cache_hits"] += 1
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
    stream: bool = False,
    first_token_ms: int = 0,
    context: dict | None = None,
) -> int:
    """记录一次统一接口调用（无论成功失败），返回日志 ID。"""
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO usage_logs (
                user_id, api_key_id, provider, provider_name, model, status,
                duration_ms, first_token_ms, failover_count, stream, attempts_json, context_json,
                prompt_tokens, completion_tokens, total_tokens, error, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                user_id,
                api_key_id,
                provider[:32],
                provider_name[:64],
                model[:128],
                status,
                max(0, int(duration_ms)),
                max(0, int(first_token_ms)),
                max(0, int(failover_count)),
                1 if stream else 0,
                json.dumps(attempts, ensure_ascii=False),
                json.dumps(context, ensure_ascii=False) if context is not None else None,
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


def start_request(
    conn: pymysql.connections.Connection,
    *,
    user_id: int,
    api_key_id: str,
    stream: bool = False,
) -> int:
    """请求进入统一接口时先写入一条「进行中」记录，返回日志 ID。

    这样即使模型调用耗时较长或进程异常退出，统计页也能实时看到这次请求，
    模型返回后再由 finish_request 补齐实际执行的厂商、模型、耗时与结果。
    """
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO usage_logs (
                user_id, api_key_id, provider, provider_name, model, status,
                duration_ms, first_token_ms, failover_count, stream, attempts_json,
                prompt_tokens, completion_tokens, total_tokens, error, created_at
            ) VALUES (%s, %s, '', '', '', 'pending', 0, 0, 0, %s, '[]', 0, 0, 0, '', %s)
            """,
            (user_id, api_key_id, 1 if stream else 0, epoch_to_db(time.time())),
        )
        log_id = cursor.lastrowid
    conn.commit()
    return int(log_id)


def finish_request(
    conn: pymysql.connections.Connection,
    log_id: int,
    *,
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
    stream: bool | None = None,
    first_token_ms: int = 0,
    context: dict | None = None,
) -> None:
    """补齐「进行中」记录的最终结果（记录实际执行的厂商与模型）。"""
    with conn.cursor() as cursor:
        assignments = [
            "provider = %s",
            "provider_name = %s",
            "model = %s",
            "status = %s",
            "duration_ms = %s",
            "first_token_ms = %s",
            "failover_count = %s",
            "attempts_json = %s",
            "context_json = %s",
            "prompt_tokens = %s",
            "completion_tokens = %s",
            "total_tokens = %s",
            "error = %s",
        ]
        params: list[Any] = [
            provider[:32],
            provider_name[:64],
            model[:128],
            status,
            max(0, int(duration_ms)),
            max(0, int(first_token_ms)),
            max(0, int(failover_count)),
            json.dumps(attempts, ensure_ascii=False),
            json.dumps(context, ensure_ascii=False) if context is not None else None,
            max(0, int(prompt_tokens)),
            max(0, int(completion_tokens)),
            max(0, int(total_tokens)),
            _truncate(error or "", 500),
        ]
        if stream is not None:
            assignments.append("stream = %s")
            params.append(1 if stream else 0)
        params.append(log_id)
        cursor.execute(
            "UPDATE usage_logs SET " + ", ".join(assignments) + " WHERE id = %s",
            params,
        )
    conn.commit()


def start_attempt(
    conn: pymysql.connections.Connection,
    *,
    request_id: int,
    provider: str,
    provider_name: str,
    model: str,
    cache_hit: bool = False,
) -> int:
    """真正调用某厂商模型前先写入一条「调用中」明细，返回明细 ID。"""
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO usage_attempts (
                request_id, provider, provider_name, model, cache_hit, status,
                error_kind, error, duration_ms, prompt_tokens, completion_tokens,
                total_tokens, created_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, 'calling', '', '', 0, 0, 0, 0, %s, NULL)
            """,
            (
                request_id,
                provider[:32],
                provider_name[:64],
                model[:128],
                1 if cache_hit else 0,
                epoch_to_db(time.time()),
            ),
        )
        attempt_id = cursor.lastrowid
    conn.commit()
    return int(attempt_id)


def finish_attempt(
    conn: pymysql.connections.Connection,
    attempt_id: int,
    *,
    status: str,
    error_kind: str = "",
    error: str = "",
    duration_ms: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    first_token_ms: int = 0,
    committed: bool = False,
    rest_until: float | None = None,
) -> None:
    """补齐某条厂商调用明细的最终状态、耗时、Token、首 token 与冷却信息。"""
    with conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE usage_attempts SET
                status = %s, error_kind = %s, error = %s, duration_ms = %s,
                first_token_ms = %s, committed = %s, rest_until = %s,
                prompt_tokens = %s, completion_tokens = %s, total_tokens = %s,
                finished_at = %s
            WHERE id = %s
            """,
            (
                status[:16],
                error_kind[:32],
                _truncate(error or "", 500),
                max(0, int(duration_ms)),
                max(0, int(first_token_ms)),
                1 if committed else 0,
                epoch_to_db(rest_until),
                max(0, int(prompt_tokens)),
                max(0, int(completion_tokens)),
                max(0, int(total_tokens)),
                epoch_to_db(time.time()),
                attempt_id,
            ),
        )
    conn.commit()


def log_attempt_event(
    conn: pymysql.connections.Connection,
    *,
    request_id: int,
    provider: str,
    provider_name: str,
    model: str,
    status: str,
    cache_hit: bool = False,
    error_kind: str = "",
    error: str = "",
    duration_ms: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    first_token_ms: int = 0,
    committed: bool = False,
    rest_until: float | None = None,
) -> int:
    """一次性写入已结束的厂商尝试（如未真正发起请求的 skipped 记录）。"""
    now = epoch_to_db(time.time())
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO usage_attempts (
                request_id, provider, provider_name, model, cache_hit, status,
                error_kind, error, duration_ms, first_token_ms, committed, rest_until,
                prompt_tokens, completion_tokens, total_tokens, created_at, finished_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                request_id,
                provider[:32],
                provider_name[:64],
                model[:128],
                1 if cache_hit else 0,
                status[:16],
                error_kind[:32],
                _truncate(error or "", 500),
                max(0, int(duration_ms)),
                max(0, int(first_token_ms)),
                1 if committed else 0,
                epoch_to_db(rest_until),
                max(0, int(prompt_tokens)),
                max(0, int(completion_tokens)),
                max(0, int(total_tokens)),
                now,
                now,
            ),
        )
        attempt_id = cursor.lastrowid
    conn.commit()
    return int(attempt_id)


def _format_attempt_row(row: dict) -> dict:
    provider = str(row.get("provider") or "")
    return {
        "provider": provider,
        "provider_name": str(row.get("provider_name") or "")
        or PROVIDER_NAMES.get(provider, provider),
        "model": str(row.get("model") or ""),
        "status": str(row.get("status") or ""),
        "error_kind": str(row.get("error_kind") or ""),
        "error": str(row.get("error") or ""),
        "duration_ms": max(0, int(row.get("duration_ms") or 0)),
        "cache_hit": bool(row.get("cache_hit")),
        "first_token_ms": max(0, int(row.get("first_token_ms") or 0)),
        "committed": bool(row.get("committed")),
        "rest_until": db_to_epoch(row.get("rest_until")),
        "prompt_tokens": int(row.get("prompt_tokens") or 0),
        "completion_tokens": int(row.get("completion_tokens") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "created_at": db_to_epoch(row.get("created_at")),
        "finished_at": db_to_epoch(row.get("finished_at")),
    }


def _normalize_attempt_item(item: dict) -> dict:
    """兼容历史 / 外部上报仅存于 attempts_json 的逐次明细（保留新字段）。"""
    provider = str(item.get("provider") or "")
    try:
        rest_until = float(item.get("rest_until")) if item.get("rest_until") is not None else None
    except (TypeError, ValueError):
        rest_until = None
    try:
        first_token_ms = max(0, int(item.get("first_token_ms") or 0))
    except (TypeError, ValueError):
        first_token_ms = 0
    return {
        "provider": provider,
        "provider_name": str(item.get("provider_name") or "")
        or PROVIDER_NAMES.get(provider, provider),
        "model": str(item.get("model") or ""),
        "status": str(item.get("status") or ""),
        "error_kind": str(item.get("error_kind") or ""),
        "error": str(item.get("error") or ""),
        "duration_ms": max(0, int(item.get("duration_ms") or 0)),
        "cache_hit": bool(item.get("cache_hit")),
        "first_token_ms": first_token_ms,
        "committed": bool(item.get("committed")),
        "rest_until": rest_until,
        "prompt_tokens": int(item.get("prompt_tokens") or 0),
        "completion_tokens": int(item.get("completion_tokens") or 0),
        "total_tokens": int(item.get("total_tokens") or 0),
        "created_at": None,
        "finished_at": None,
    }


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
    recent_page: int = 1,
    recent_page_size: int = 5,
    recent_limit: int | None = None,
) -> dict:
    """返回用量总览、按厂商/模型、按 API Key、按用户汇总及分页后的最近调用记录。

    ``recent_page`` / ``recent_page_size`` 控制最近调用记录分页（默认每页 5 条）；
    ``recent_limit`` 为兼容旧调用保留，传入时等价于 ``recent_page_size``。
    """

    def where(alias: str) -> tuple[str, list[Any]]:
        condition, params = _build_filters(user_id, api_key_id)
        return condition.replace("__ALIAS__.", f"{alias}."), params

    with conn.cursor() as cursor:
        # 清理异常中断遗留的「进行中」记录（超过 1 小时仍未完成，视为超时或服务重启）
        cursor.execute(
            """
            UPDATE usage_logs
            SET status = 'failed',
                error = CASE WHEN error = '' THEN %s ELSE error END
            WHERE status = 'pending' AND created_at < UTC_TIMESTAMP() - INTERVAL 1 HOUR
            """,
            ("调用未完成（服务重启或超时）",),
        )
        # 即使没有命中行也要提交：UPDATE 会开启事务并加间隙锁，
        # 不提交会让后续其它连接的 finish_request 等更新一直等待锁超时。
        conn.commit()
        # 同理清理异常中断遗留的「调用中」厂商明细
        cursor.execute(
            """
            UPDATE usage_attempts
            SET status = 'error',
                error_kind = CASE WHEN error_kind = '' THEN 'timeout' ELSE error_kind END,
                error = CASE WHEN error = '' THEN %s ELSE error END,
                finished_at = COALESCE(finished_at, UTC_TIMESTAMP())
            WHERE status = 'calling' AND created_at < UTC_TIMESTAMP() - INTERVAL 1 HOUR
            """,
            ("调用未完成（服务重启或超时）",),
        )
        conn.commit()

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
                COALESCE(SUM(CASE WHEN l.status = 'failed' THEN 1 ELSE 0 END), 0) AS failed,
                COALESCE(SUM(CASE WHEN l.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending,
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
            "pending": int(totals_row.get("pending") or 0),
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

        # 最近调用记录分页（默认每页 5 条；页码越界时夹到最后一页）
        try:
            page_size = int(recent_page_size)
        except (TypeError, ValueError):
            page_size = 5
        if recent_limit is not None:
            try:
                page_size = int(recent_limit)
            except (TypeError, ValueError):
                page_size = 5
        page_size = max(1, min(page_size, 200))
        total_recent = int(totals["requests"])
        total_pages = max(1, (total_recent + page_size - 1) // page_size)
        try:
            page = int(recent_page)
        except (TypeError, ValueError):
            page = 1
        page = max(1, min(page, total_pages))
        recent_offset = (page - 1) * page_size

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
                l.first_token_ms, l.stream,
                l.failover_count, l.prompt_tokens, l.completion_tokens, l.total_tokens,
                l.context_json, l.error, l.created_at
            FROM usage_logs l
            LEFT JOIN users u ON u.id = l.user_id
            LEFT JOIN api_keys k ON k.id = l.api_key_id
            WHERE {condition}
            ORDER BY l.id DESC
            LIMIT %s OFFSET %s
            """,
            params + [page_size, recent_offset],
        )
        recent_rows = cursor.fetchall() or []
        attempts_by_request: dict[object, list[dict]] = {}
        request_ids = [row["id"] for row in recent_rows]
        if request_ids:
            placeholders = ", ".join(["%s"] * len(request_ids))
            cursor.execute(
                f"""
                SELECT request_id, provider, provider_name, model, cache_hit, status,
                       error_kind, error, duration_ms, first_token_ms, committed, rest_until,
                       prompt_tokens, completion_tokens, total_tokens, created_at, finished_at
                FROM usage_attempts
                WHERE request_id IN ({placeholders})
                ORDER BY id ASC
                """,
                request_ids,
            )
            for attempt_row in cursor.fetchall() or []:
                attempts_by_request.setdefault(attempt_row["request_id"], []).append(
                    _format_attempt_row(attempt_row)
                )
        recent = []
        for row in recent_rows:
            attempts = attempts_by_request.get(row["id"])
            if not attempts:
                # 历史记录或外部上报只有 attempts_json，兼容展示
                attempts = [
                    _normalize_attempt_item(item)
                    for item in analysis["attempts_by_id"].get(row["id"], [])
                    if isinstance(item, dict)
                ]
            provider = str(row["provider"] or "")
            provider_name = str(row["provider_name"] or "")
            model = str(row["model"] or "")
            if row["status"] != "pending" and not (provider or model):
                # 失败/历史记录若主表未写厂商模型，则从逐次明细回填最后尝试的模型
                fallback_provider, fallback_name, fallback_model = last_attempt_target(attempts)
                if fallback_provider or fallback_model:
                    provider = provider or fallback_provider
                    provider_name = provider_name or fallback_name
                    model = model or fallback_model
            recent.append(
                {
                    "id": row["id"],
                    "user_id": row["user_id"],
                    "username": row["username"] or "未知",
                    "api_key_id": row["api_key_id"],
                    "key_name": row["key_name"] or "(已删除)",
                    "provider": provider,
                    "provider_name": provider_name
                    or PROVIDER_NAMES.get(provider, provider),
                    "model": model,
                    "status": row["status"],
                    "duration_ms": int(row["duration_ms"] or 0),
                    "first_token_ms": int(row.get("first_token_ms") or 0),
                    "stream": bool(row.get("stream")),
                    "failover_count": analysis["failover_by_id"].get(row["id"], 0),
                    "prompt_tokens": int(row["prompt_tokens"] or 0),
                    "completion_tokens": int(row["completion_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "error": row["error"],
                    "created_at": db_to_epoch(row["created_at"]),
                    "attempts": attempts,
                    "context": _parse_context(row.get("context_json")),
                }
            )

    return {
        "totals": totals,
        "by_provider": by_provider,
        "by_key": by_key,
        "by_user": by_user,
        "by_attempt": analysis["by_attempt"],
        "recent": recent,
        "recent_total": total_recent,
        "recent_page": page,
        "recent_page_size": page_size,
        "recent_total_pages": total_pages,
    }
