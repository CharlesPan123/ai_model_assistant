from datetime import datetime, timezone

from ai_model_assistant.candidate_health import HealthStore
from ai_model_assistant.config import DatabaseConfig
from ai_model_assistant.error_policy import policy_for_kind


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeCursor:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.executed: list[tuple[str, tuple]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return list(self.rows)


class FakeConn:
    def __init__(self, rows: list[dict]) -> None:
        self.cursor_obj = FakeCursor(rows)

    def cursor(self):
        return self.cursor_obj


def test_failure_sets_cooldown_with_exponential_backoff_and_success_clears() -> None:
    clock = FakeClock()
    store = HealthStore(db_config=None, clock=clock)
    quota = policy_for_kind("quota")

    first = store.record_failure(
        None, user_id=7, key="zhipu:glm-4-flash", policy=quota, error="quota exceeded", now=clock.now
    )
    assert first == clock.now + 1800
    state = store.describe(7, "zhipu:glm-4-flash")
    assert state.rest_reason == "quota"
    assert state.failure_streak == 1
    assert state.fail_count == 1
    assert state.last_error_kind == "quota"
    assert state.last_error == "quota exceeded"
    assert store.rest_until(7, "zhipu:glm-4-flash") == first

    second = store.record_failure(
        None, user_id=7, key="zhipu:glm-4-flash", policy=quota, error="still quota", now=clock.now + 5
    )
    assert second == clock.now + 5 + 3600
    assert store.describe(7, "zhipu:glm-4-flash").failure_streak == 2
    assert store.describe(7, "zhipu:glm-4-flash").fail_count == 2

    # 冷却到期后不再视为生效
    assert store.rest_until(7, "zhipu:glm-4-flash", now=second) is None
    assert store.rest_until(7, "zhipu:glm-4-flash", now=second - 0.1) == second

    store.record_success(None, user_id=7, key="zhipu:glm-4-flash", now=clock.now + 10)
    state = store.describe(7, "zhipu:glm-4-flash")
    assert state.rest_until is None
    assert state.rest_reason == ""
    assert state.failure_streak == 0
    assert state.fail_count == 0
    assert state.last_error == ""
    assert state.last_success_at == clock.now + 10
    assert store.rest_until(7, "zhipu:glm-4-flash", now=clock.now + 10) is None


def test_rate_limit_respects_retry_after_and_non_cooldown_errors_only_record() -> None:
    clock = FakeClock()
    store = HealthStore(db_config=None, clock=clock)
    limited = policy_for_kind("rate_limit", retry_after=90.0)
    until = store.record_failure(
        None, user_id=1, key="groq:llama", policy=limited, error="429", now=clock.now
    )
    assert until == clock.now + 90.0

    invalid = policy_for_kind("invalid_request")
    result = store.record_failure(
        None, user_id=1, key="other:model", policy=invalid, error="bad input", now=clock.now
    )
    assert result is None
    state = store.describe(1, "other:model")
    assert state.rest_until is None
    assert state.failure_streak == 0
    assert state.fail_count == 1
    assert state.last_error_kind == "invalid_request"

    overflow = policy_for_kind("context_overflow")
    assert (
        store.record_failure(
            None, user_id=1, key="other:model", policy=overflow, error="too long", now=clock.now
        )
        is None
    )
    assert store.describe(1, "other:model").rest_until is None


def test_failure_text_is_sanitized_and_user_states_are_isolated() -> None:
    store = HealthStore(db_config=None)
    policy = policy_for_kind("server")
    store.record_failure(
        None,
        user_id=1,
        key="a:m",
        policy=policy,
        error="api_key=sk-secret123456789 authorization: Bearer tok.abc",
        now=1000.0,
    )
    state = store.describe(1, "a:m")
    assert "sk-secret123456789" not in state.last_error
    assert "tok.abc" not in state.last_error
    assert store.describe(2, "a:m").fail_count == 0
    store.forget_user(1)
    assert store.describe(1, "a:m").fail_count == 0


def test_load_restores_rows_once_and_keeps_newer_memory_state() -> None:
    rows = [
        {
            "candidate_key": "zhipu:glm-4-flash",
            "rest_until": datetime.fromtimestamp(2000.0, tz=timezone.utc),
            "rest_reason": "quota",
            "failure_streak": 3,
            "fail_count": 4,
            "last_error_kind": "quota",
            "last_error": "quota exceeded",
            "last_attempt_at": datetime.fromtimestamp(1990.0, tz=timezone.utc),
            "last_success_at": None,
        }
    ]
    conn = FakeConn(rows)
    cfg = DatabaseConfig(host="127.0.0.1", port=3306, user="u", password="p", database="d")
    store = HealthStore(db_config=cfg, clock=lambda: 1500.0)
    store.load(conn, 9)
    state = store.describe(9, "zhipu:glm-4-flash")
    assert state.rest_until == 2000.0
    assert state.rest_reason == "quota"
    assert state.failure_streak == 3
    assert state.fail_count == 4
    assert len(conn.cursor_obj.executed) == 1
    # 默认每个用户只加载一次
    store.load(conn, 9)
    assert len(conn.cursor_obj.executed) == 1
