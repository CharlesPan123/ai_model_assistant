"""候选冷却/健康状态：内存为准 + MySQL 写穿（失败静默降级，绝不阻断模型调用）。

- ``rest_until`` 为未来时间表示该候选正在冷却；冷却中的候选排到最后，且每轮只探测最早恢复的一个。
- 连续失败（streak）按指数退避增长，成功后清零；冷却记录持久化到 ``candidate_health`` 表，重启/多进程可恢复。
- 未提供 ``db_config`` 时退化为纯内存实现，便于单元测试与无数据库场景。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

import pymysql

from . import db
from .config import DatabaseConfig
from .db import db_to_epoch, epoch_to_db
from .error_policy import MESSAGE_LIMIT, ErrorPolicy, backoff_seconds, sanitize_error_text

_UPSERT_SQL = (
    "INSERT INTO candidate_health ("
    "user_id, candidate_key, provider, model, rest_until, rest_reason, failure_streak, "
    "fail_count, last_error_kind, last_error, last_attempt_at, last_success_at"
    ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON DUPLICATE KEY UPDATE "
    "provider = VALUES(provider), model = VALUES(model), rest_until = VALUES(rest_until), "
    "rest_reason = VALUES(rest_reason), failure_streak = VALUES(failure_streak), "
    "fail_count = VALUES(fail_count), last_error_kind = VALUES(last_error_kind), "
    "last_error = VALUES(last_error), last_attempt_at = VALUES(last_attempt_at), "
    "last_success_at = VALUES(last_success_at)"
)

_SELECT_SQL = (
    "SELECT candidate_key, rest_until, rest_reason, failure_streak, fail_count, "
    "last_error_kind, last_error, last_attempt_at, last_success_at "
    "FROM candidate_health WHERE user_id = %s"
)


@dataclass
class HealthState:
    rest_until: float | None = None
    rest_reason: str = ""
    failure_streak: int = 0
    last_error_kind: str = ""
    last_error: str = ""
    last_attempt_at: float | None = None
    last_success_at: float | None = None
    fail_count: int = 0


class HealthStore:
    def __init__(
        self,
        db_config: DatabaseConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_config = db_config
        self._clock = clock
        self._lock = threading.RLock()
        self._states: dict[tuple[int, str], HealthState] = {}
        self._loaded_users: set[int] = set()

    # ---------- 查询 ----------

    @staticmethod
    def _copy(state: HealthState) -> HealthState:
        return HealthState(
            rest_until=state.rest_until,
            rest_reason=state.rest_reason,
            failure_streak=state.failure_streak,
            last_error_kind=state.last_error_kind,
            last_error=state.last_error,
            last_attempt_at=state.last_attempt_at,
            last_success_at=state.last_success_at,
            fail_count=state.fail_count,
        )

    def describe(self, user_id: int, key: str) -> HealthState:
        """返回候选健康状态快照；未知候选返回全空状态。"""
        with self._lock:
            state = self._states.get((int(user_id), str(key)))
            return self._copy(state) if state is not None else HealthState()

    # 兼容旧命名
    def state_for(self, user_id: int, key: str) -> HealthState | None:
        with self._lock:
            state = self._states.get((int(user_id), str(key)))
            return self._copy(state) if state is not None else None

    def rest_until(self, user_id: int, key: str, *, now: float | None = None) -> float | None:
        """返回仍在生效的冷却截止时间；未冷却或已到期返回 None。"""
        current = self._clock() if now is None else float(now)
        with self._lock:
            state = self._states.get((int(user_id), str(key)))
            if state is None or state.rest_until is None or state.rest_until <= current:
                return None
            return state.rest_until

    # 兼容旧命名
    active_rest_until = rest_until

    # ---------- 写入 ----------

    def record_failure(
        self,
        conn: pymysql.connections.Connection | None = None,
        *,
        user_id: int,
        key: str,
        policy: ErrorPolicy,
        error: str = "",
        now: float | None = None,
    ) -> float | None:
        """记录一次失败；有冷却策略时设置/延长冷却，返回本次生效的 ``rest_until``（不冷却则 None）。"""
        current = self._clock() if now is None else float(now)
        clean_error = sanitize_error_text(error or policy.message, MESSAGE_LIMIT)
        with self._lock:
            state = self._states.setdefault((int(user_id), str(key)), HealthState())
            state.last_error_kind = policy.kind[:32]
            state.last_error = clean_error[:500]
            state.last_attempt_at = current
            state.fail_count = int(state.fail_count) + 1
            # 只有允许切换且配置了冷却策略的错误才进入/延长冷却（stream_interrupted 例外，仍记短冷却）；
            # invalid_request / content_filter / context_overflow 仅留痕。
            if policy.rest_base is not None and (
                policy.failover or policy.kind == "stream_interrupted"
            ):
                state.failure_streak = int(state.failure_streak) + 1
                seconds = backoff_seconds(policy, state.failure_streak)
                if seconds is not None and seconds > 0:
                    state.rest_until = current + float(seconds)
                    state.rest_reason = policy.kind[:32]
            snapshot = self._copy(state)
            rest_until = (
                state.rest_until
                if state.rest_until is not None and state.rest_until > current
                else None
            )
        self._persist(snapshot, int(user_id), str(key), conn=conn)
        return rest_until

    def record_success(
        self,
        conn: pymysql.connections.Connection | None = None,
        *,
        user_id: int,
        key: str,
        now: float | None = None,
    ) -> None:
        """记录一次成功：清空冷却与连续失败计数；首次成功或此前有失败痕迹时写穿数据库。"""
        current = self._clock() if now is None else float(now)
        with self._lock:
            state = self._states.get((int(user_id), str(key)))
            if state is None:
                state = HealthState()
                self._states[(int(user_id), str(key))] = state
            dirty = bool(
                state.rest_until
                or state.rest_reason
                or state.failure_streak
                or state.fail_count
                or state.last_error_kind
                or state.last_error
                or state.last_success_at is None
            )
            state.rest_until = None
            state.rest_reason = ""
            state.failure_streak = 0
            state.last_error_kind = ""
            state.last_error = ""
            state.fail_count = 0
            state.last_attempt_at = current
            state.last_success_at = current
            snapshot = self._copy(state)
        if dirty:
            self._persist(snapshot, int(user_id), str(key), conn=conn)

    def forget_user(self, user_id: int) -> None:
        with self._lock:
            uid = int(user_id)
            for state_key in [pair for pair in self._states if pair[0] == uid]:
                self._states.pop(state_key, None)
            self._loaded_users.discard(uid)

    # ---------- 持久化 ----------

    def load(
        self,
        conn: pymysql.connections.Connection | None,
        user_id: int,
        *,
        force: bool = False,
    ) -> None:
        """从 MySQL 恢复该用户的冷却状态；每个用户默认只加载一次，失败时保留内存值。"""
        uid = int(user_id)
        with self._lock:
            if not force and uid in self._loaded_users:
                return
            self._loaded_users.add(uid)  # 避免表缺失/连接失败时每个请求都重试
        if conn is None:
            return
        try:
            with conn.cursor() as cursor:
                cursor.execute(_SELECT_SQL, (uid,))
                rows = cursor.fetchall() or []
        except Exception:
            return
        with self._lock:
            for row in rows:
                key = str(row.get("candidate_key") or "")
                if not key:
                    continue
                incoming = HealthState(
                    rest_until=db_to_epoch(row.get("rest_until")),
                    rest_reason=str(row.get("rest_reason") or ""),
                    failure_streak=int(row.get("failure_streak") or 0),
                    fail_count=int(row.get("fail_count") or 0),
                    last_error_kind=str(row.get("last_error_kind") or ""),
                    last_error=str(row.get("last_error") or ""),
                    last_attempt_at=db_to_epoch(row.get("last_attempt_at")),
                    last_success_at=db_to_epoch(row.get("last_success_at")),
                )
                existing = self._states.get((uid, key))
                if existing is None or (existing.last_attempt_at or 0) <= (
                    incoming.last_attempt_at or 0
                ):
                    self._states[(uid, key)] = incoming

    def _persist(
        self,
        snapshot: HealthState,
        user_id: int,
        key: str,
        *,
        conn: pymysql.connections.Connection | None = None,
    ) -> None:
        """写穿到 MySQL：先试调用方连接，失败后换新连接重试 2 次；全部失败静默降级。"""
        if self._db_config is None:
            return
        provider, _, model = key.partition(":")
        params = (
            int(user_id),
            key[:200],
            provider[:32],
            model[:128],
            epoch_to_db(snapshot.rest_until),
            snapshot.rest_reason[:32],
            max(0, int(snapshot.failure_streak)),
            max(0, int(snapshot.fail_count)),
            snapshot.last_error_kind[:32],
            snapshot.last_error[:500],
            epoch_to_db(snapshot.last_attempt_at),
            epoch_to_db(snapshot.last_success_at),
        )
        if conn is not None:
            try:
                with conn.cursor() as cursor:
                    cursor.execute(_UPSERT_SQL, params)
                conn.commit()
                return
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        for _ in range(2):
            retry_conn = None
            try:
                retry_conn = db.connect(self._db_config)
                with retry_conn.cursor() as cursor:
                    cursor.execute(_UPSERT_SQL, params)
                retry_conn.commit()
                return
            except Exception:
                continue
            finally:
                if retry_conn is not None:
                    try:
                        retry_conn.close()
                    except Exception:
                        pass
