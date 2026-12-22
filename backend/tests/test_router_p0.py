import pytest

from ai_model_assistant.candidate_health import HealthStore
from ai_model_assistant.context_window import ModelCatalog
from ai_model_assistant.lanes import LanePool
from ai_model_assistant.model_router import (
    AllModelsExhaustedError,
    ModelRouter,
    RequestRejectedError,
)
from ai_model_assistant.providers.base import ChatMessage, ChatResult, Provider, ProviderError
from ai_model_assistant.providers.registry import ModelCandidate


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ScriptedProvider(Provider):
    def __init__(self, candidate: ModelCandidate, script: list, recorder: list) -> None:
        super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
        self.candidate = candidate
        self.script = script
        self.recorder = recorder

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        self.recorder.append(self.candidate.key)
        action = self.script.pop(0) if self.script else "ok"
        if isinstance(action, Exception):
            raise action
        if action == "ok":
            return ChatResult(
                content=f"reply from {self.candidate.key}",
                model=self.candidate.model,
                finish_reason="stop",
                prompt_tokens=5,
                completion_tokens=7,
                total_tokens=12,
            )
        raise ProviderError(str(action), kind="server")


def make_candidate(provider: str = "zhipu", model: str = "custom-a", free_until=None) -> ModelCandidate:
    return ModelCandidate(
        provider=provider,
        provider_name=provider.upper(),
        model=model,
        base_url=f"http://{provider}.test/v1",
        api_key="test",
        free_until=free_until,
    )


MESSAGES: list[ChatMessage] = [{"role": "user", "content": "hello"}]


def make_runtime(
    candidates: list[ModelCandidate],
    scripts: dict[str, list],
    *,
    clock: FakeClock | None = None,
    lanes: LanePool | None = None,
    catalog: ModelCatalog | None = None,
    health: HealthStore | None = None,
):
    clock = clock or FakeClock()
    health = health if health is not None else HealthStore(db_config=None, clock=clock)
    lanes = lanes if lanes is not None else LanePool(max_concurrency=2, wait_seconds=0.05)
    catalog = catalog if catalog is not None else ModelCatalog(db_config=None)
    recorder: list[str] = []
    router = ModelRouter(
        candidates,
        provider_factory=lambda candidate: ScriptedProvider(
            candidate, scripts.setdefault(candidate.key, []), recorder
        ),
        clock=clock,
    )
    router.attach_runtime(
        user_id=42, health=health, lanes=lanes, catalog=catalog, stream_total_timeout=60.0
    )
    return router, health, lanes, catalog, recorder, clock


def test_runtime_quota_failure_sets_cooldown_and_snapshot_resting() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    scripts = {
        c1.key: [ProviderError("额度已用完", status=429, kind="quota"), "ok"],
        c2.key: ["ok", "ok"],
    }
    router, health, _, _, recorder, _ = make_runtime([c1, c2], scripts, clock=clock)

    result = router.route(MESSAGES)
    assert result.provider == "groq" and result.content == "reply from groq:custom-b"
    assert result.failover_count == 1
    assert recorder == [c1.key, c2.key]
    first_attempt = result.attempts[0]
    assert first_attempt["status"] == "error"
    assert first_attempt["error_kind"] == "quota"
    assert first_attempt["rest_until"] == clock.now + 1800.0
    assert result.attempts[1]["status"] == "success"

    snapshot = {item["provider"]: item for item in router.snapshot()["models"]}
    assert snapshot["zhipu"]["status"] == "resting"
    assert snapshot["zhipu"]["rest_until"] == clock.now + 1800.0
    assert snapshot["zhipu"]["rest_reason"] == "quota"
    assert snapshot["zhipu"]["last_error_kind"] == "quota"
    assert snapshot["groq"]["status"] == "available"
    assert router.snapshot()["available"] == 1

    # 缓存的成功候选（groq）优先；冷却中的 zhipu 不会被尝试
    recorder.clear()
    second = router.route(MESSAGES)
    assert second.provider == "groq"
    assert recorder == [c2.key]
    assert [a["status"] for a in second.attempts] == ["success"]

    # 冷却到期后恢复可用
    clock.advance(1801)
    snapshot = {item["provider"]: item for item in router.snapshot()["models"]}
    assert snapshot["zhipu"]["status"] == "available"
    assert snapshot["zhipu"]["rest_until"] is None
    assert router.snapshot()["available"] == 2

    router.set_preferred_key(None)
    recorder.clear()
    recovered = router.route(MESSAGES)
    assert recovered.provider == "zhipu"
    assert recorder == [c1.key]
    assert health.describe(42, c1.key).rest_until is None


def test_probe_earliest_resting_candidate_and_skip_other_cooldowns() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    c3 = make_candidate("deepseek", "custom-c")
    health = HealthStore(db_config=None, clock=clock)
    server = ProviderError("boom", kind="server")
    health.record_failure(None, user_id=42, key=c1.key, policy=_policy(server), error="boom", now=clock.now)
    clock.advance(5)
    health.record_failure(None, user_id=42, key=c2.key, policy=_policy(server), error="boom", now=clock.now)
    # c1 恢复更早（t+15），c2 恢复较晚（t+20）；c3 可用优先尝试
    assert health.rest_until(42, c1.key) < health.rest_until(42, c2.key)
    scripts = {
        c1.key: [ProviderError("probe failed", kind="server"), "ok"],
        c2.key: ["ok"],
        c3.key: [ProviderError("ready failed", kind="server")],
    }
    router, _, _, _, recorder, _ = make_runtime([c1, c2, c3], scripts, clock=clock, health=health)

    # 第一轮：c3(ready) 失败 → 探测最早恢复的 c1(probe) 失败 → c2 记 skipped/cooldown
    with pytest.raises(AllModelsExhaustedError) as excinfo:
        router.route(MESSAGES)
    attempts = excinfo.value.attempts
    assert [a["provider"] for a in attempts] == ["deepseek", "zhipu", "groq"]
    assert [a["status"] for a in attempts] == ["error", "error", "skipped"]
    assert [a["error_kind"] for a in attempts] == ["server", "server", "cooldown"]
    assert attempts[2]["rest_until"] == health.describe(42, c2.key).rest_until
    assert "冷却中" in attempts[2]["error"]
    assert recorder == [c3.key, c1.key]

    # 第二轮：此时全部冷却，最早恢复的是 c2（原先的 skipped），探测成功并清除冷却
    recorder.clear()
    c2_before = health.describe(42, c2.key).rest_until
    result = router.route(MESSAGES)
    assert result.provider == "groq"
    assert recorder == [c2.key]
    assert [a["status"] for a in result.attempts] == ["success"]
    assert health.describe(42, c2.key).rest_until is None
    assert c2_before is not None


def _policy(exc: ProviderError):
    from ai_model_assistant.error_policy import classify_exception

    return classify_exception(exc)


@pytest.mark.parametrize(
    "kind,expected_code",
    [("invalid_request", "invalid_request"), ("content_filter", "content_filter")],
)
def test_non_failover_request_errors_raise_rejected_without_cooldown(kind: str, expected_code: str) -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    scripts = {
        c1.key: [ProviderError("bad request", status=400, kind=kind)],
        c2.key: ["ok"],
    }
    router, health, _, _, recorder, _ = make_runtime([c1, c2], scripts, clock=clock)

    with pytest.raises(RequestRejectedError) as excinfo:
        router.route(MESSAGES)
    exc = excinfo.value
    assert exc.policy.kind == kind
    assert exc.policy.code == expected_code
    assert exc.policy.client_http_status == 400
    assert recorder == [c1.key]
    assert len(exc.attempts) == 1
    assert exc.attempts[0]["error_kind"] == kind
    assert exc.attempts[0]["rest_until"] is None
    state = health.describe(42, c1.key)
    assert state.rest_until is None
    assert state.fail_count == 1
    assert router.snapshot()["available"] == 2


def test_context_overflow_failovers_without_cooldown_and_rejects_when_all_overflow() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    overflow = ProviderError("maximum context length exceeded", status=400, kind="context_overflow")
    scripts = {c1.key: [overflow, overflow], c2.key: [overflow]}
    router, health, _, _, recorder, _ = make_runtime([c1, c2], scripts, clock=clock)

    with pytest.raises(RequestRejectedError) as excinfo:
        router.route(MESSAGES)
    exc = excinfo.value
    assert exc.policy.kind == "context_overflow"
    assert exc.policy.code == "context_length_exceeded"
    assert exc.policy.client_http_status == 400
    assert recorder == [c1.key, c2.key]
    assert [a["error_kind"] for a in exc.attempts] == ["context_overflow", "context_overflow"]
    assert all(a["rest_until"] is None for a in exc.attempts)
    assert health.describe(42, c1.key).rest_until is None
    assert health.describe(42, c2.key).rest_until is None


def test_context_overflow_with_substantive_failure_still_reports_exhausted() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    scripts = {
        c1.key: [ProviderError("too many tokens", status=400, kind="context_overflow")],
        c2.key: [ProviderError("server down", kind="server")],
    }
    router, health, _, _, _, _ = make_runtime([c1, c2], scripts, clock=clock)

    with pytest.raises(AllModelsExhaustedError) as excinfo:
        router.route(MESSAGES)
    attempts = excinfo.value.attempts
    assert [a["error_kind"] for a in attempts] == ["context_overflow", "server"]
    assert attempts[0]["rest_until"] is None
    assert attempts[1]["rest_until"] == clock.now + 15.0
    assert health.rest_until(42, c1.key) is None
    assert health.rest_until(42, c2.key) == clock.now + 15.0


def test_context_precheck_skips_small_window_before_calling_provider() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "small-model")
    c2 = make_candidate("groq", "large-model")
    catalog = ModelCatalog(db_config=None)
    catalog.update_from_rows(
        [
            {"provider": "zhipu", "model": "small-model", "context_window": 50},
            {"provider": "groq", "model": "large-model", "context_window": 10_000},
        ]
    )
    scripts = {c1.key: ["ok"], c2.key: ["ok"]}
    router, _, _, _, recorder, _ = make_runtime([c1, c2], scripts, clock=clock, catalog=catalog)
    messages: list[ChatMessage] = [{"role": "user", "content": "x" * 200}]

    result = router.route(messages)
    assert result.provider == "groq"
    assert recorder == [c2.key]
    assert result.attempts[0]["status"] == "skipped"
    assert result.attempts[0]["error_kind"] == "context_overflow"
    assert result.attempts[0]["duration_ms"] == 0
    assert "50" in result.attempts[0]["error"]
    snapshot = {item["provider"]: item for item in router.snapshot()["models"]}
    assert snapshot["zhipu"]["context_window"] == 50
    assert snapshot["groq"]["context_window"] == 10_000

    # 只剩小窗口候选时：预检直接 400，且不调用厂商
    recorder.clear()
    only_small, _, _, _, only_recorder, _ = make_runtime(
        [c1], {c1.key: ["ok"]}, clock=clock, catalog=catalog
    )
    with pytest.raises(RequestRejectedError) as excinfo:
        only_small.route(messages)
    assert only_recorder == []
    assert excinfo.value.policy.code == "context_length_exceeded"
    assert excinfo.value.attempts[0]["error_kind"] == "context_overflow"


def test_lane_busy_skips_candidate_without_cooldown_and_tries_next() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    c2 = make_candidate("groq", "custom-b")
    lanes = LanePool(max_concurrency=1, wait_seconds=0.02)
    health = HealthStore(db_config=None, clock=clock)
    scripts = {c1.key: ["ok"], c2.key: ["ok"]}
    router, health, _, _, recorder, _ = make_runtime(
        [c1, c2], scripts, clock=clock, lanes=lanes, health=health
    )

    with lanes.acquire(42, c1.key) as held:
        assert held is True
        result = router.route(MESSAGES)
    assert result.provider == "groq"
    assert recorder == [c2.key]
    assert result.attempts[0]["status"] == "skipped"
    assert result.attempts[0]["error_kind"] == "busy"
    assert result.attempts[0]["rest_until"] is None
    assert "并发已满" in result.attempts[0]["error"]
    assert health.describe(42, c1.key).rest_until is None
    assert health.describe(42, c1.key).fail_count == 0

    # 清除成功缓存后名额已释放的 c1 可正常调用
    recorder.clear()
    router.set_preferred_key(None)
    retry = router.route(MESSAGES)
    assert retry.provider == "zhipu"
    assert recorder == [c1.key]


def test_retry_after_controls_rate_limit_cooldown_and_success_clears_streak() -> None:
    clock = FakeClock()
    c1 = make_candidate("zhipu", "custom-a")
    scripts = {
        c1.key: [
            ProviderError("too many requests", status=429, kind="rate_limit", retry_after=120.0),
            ProviderError("still overloaded", kind="server"),
            "ok",
        ]
    }
    router, health, _, _, recorder, _ = make_runtime([c1], scripts, clock=clock)
    with pytest.raises(AllModelsExhaustedError):
        router.route(MESSAGES)
    state = health.describe(42, c1.key)
    assert state.rest_until == clock.now + 120.0
    assert state.rest_reason == "rate_limit"
    assert state.failure_streak == 1
    assert state.last_error_kind == "rate_limit"

    # 冷却中单候选仍会被探测；连续失败按 streak 指数退避
    clock.advance(121)
    with pytest.raises(AllModelsExhaustedError):
        router.route(MESSAGES)
    state = health.describe(42, c1.key)
    assert state.failure_streak == 2
    assert state.rest_until == clock.now + 30.0
    assert state.rest_reason == "server"

    clock.advance(31)
    result = router.route(MESSAGES)
    assert result.provider == "zhipu"
    assert recorder == [c1.key, c1.key, c1.key]
    state = health.describe(42, c1.key)
    assert state.rest_until is None
    assert state.failure_streak == 0
    assert state.fail_count == 0
    assert router.preferred_key == c1.key


def test_snapshot_reports_free_expired_and_available_counts() -> None:
    clock = FakeClock()
    expired = make_candidate("zhipu", "custom-a", free_until=clock.now - 1)
    available = make_candidate("groq", "custom-b")
    scripts = {expired.key: ["ok"], available.key: ["ok"]}
    router, _, _, _, recorder, _ = make_runtime([expired, available], scripts, clock=clock)

    snapshot = router.snapshot()
    assert snapshot["total"] == 2
    assert snapshot["available"] == 1
    items = {item["provider"]: item for item in snapshot["models"]}
    assert items["zhipu"]["status"] == "free_expired"
    assert items["groq"]["status"] == "available"

    result = router.route(MESSAGES)
    assert result.provider == "groq"
    assert recorder == [available.key]
    assert result.attempts[0]["status"] == "skipped"
    assert result.attempts[0]["error_kind"] == "free_expired"
