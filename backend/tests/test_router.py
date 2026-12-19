import pytest

from ai_model_assistant.model_router import AllModelsExhaustedError, ModelRouter, count_failovers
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
    """按预设脚本返回结果或抛出异常的假 Provider。"""

    def __init__(self, candidate: ModelCandidate, script: list, recorder: list) -> None:
        super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
        self.candidate = candidate
        self.script = script
        self.recorder = recorder

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        self.recorder.append((self.candidate.key, [dict(m) for m in messages]))
        action = self.script.pop(0) if self.script else "ok"
        if isinstance(action, Exception):
            raise action
        if action == "ok":
            return ChatResult(
                content=f"reply from {self.candidate.key}",
                model=self.candidate.model,
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            )
        raise ProviderError(str(action), kind="server")


def make_candidate(provider: str = "zhipu", model: str = "m1", free_until=None) -> ModelCandidate:
    return ModelCandidate(
        provider=provider,
        provider_name=provider.upper(),
        model=model,
        base_url="http://example.test/v1",
        api_key="test",
        free_until=free_until,
    )


MESSAGES: list[ChatMessage] = [
    {"role": "system", "content": "你是助手"},
    {"role": "user", "content": "你好"},
]


def test_count_failovers_only_counts_real_errors() -> None:
    """切换次数只统计真实发起过请求且失败的尝试；skipped（冷却/免费过期）不算切换。"""
    # 跳过不算切换：这正是截图里 2 次成功请求却累计 18 次的原因
    assert count_failovers([{"status": "skipped", "error_kind": "cooldown"}, {"status": "success"}]) == 0
    assert count_failovers([{"status": "skipped", "error_kind": "free_expired"}, {"status": "success"}]) == 0
    # 真实失败才算切换
    assert count_failovers([{"status": "error", "error_kind": "quota"}, {"status": "success"}]) == 1
    assert count_failovers(
        [
            {"status": "error", "error_kind": "auth"},
            {"status": "error", "error_kind": "quota"},
            {"status": "success"},
        ]
    ) == 2
    # 跳过 + 失败 + 成功混合：只计 1 次
    assert count_failovers(
        [
            {"status": "skipped", "error_kind": "cooldown"},
            {"status": "error", "error_kind": "quota"},
            {"status": "success"},
        ]
    ) == 1
    # 全失败：最后一次失败后没有下一个模型可切，故 [error, error] 只算 1 次切换
    assert count_failovers([{"status": "error"}, {"status": "error"}]) == 1
    assert count_failovers([{"status": "error"}, {"status": "error"}, {"status": "error"}]) == 2
    assert count_failovers([]) == 0


def test_route_switches_on_quota_error_and_keeps_context() -> None:
    clock = FakeClock()
    recorder: list = []
    c1 = make_candidate("zhipu", "glm-free")
    c2 = make_candidate("groq", "llama-free")
    scripts = {
        c1.key: [ProviderError("额度已用完", status=429, kind="quota", retry_after=1.0)],
        c2.key: ["ok", "ok"],
    }
    router = ModelRouter(
        [c1, c2],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
        exhausted_cooldown=1800,
    )

    result = router.route(MESSAGES)

    assert result.provider == "groq"
    assert result.model == "llama-free"
    assert result.content == "reply from groq:llama-free"
    assert result.total_tokens == 15
    assert result.failover_count == 1
    assert [a["status"] for a in result.attempts] == ["error", "success"]
    assert result.attempts[0]["error_kind"] == "quota"
    # 两个渠道收到的上下文完全一致
    assert recorder[0][1] == MESSAGES and recorder[1][1] == MESSAGES

    # 第二次请求：额度耗尽的 zhipu 处于冷却中，直接跳过，不再调用
    clock.advance(10)
    second = router.route(MESSAGES)
    assert second.provider == "groq"
    assert [a["status"] for a in second.attempts] == ["skipped", "success"]
    assert second.attempts[0]["error_kind"] == "cooldown"
    assert len(recorder) == 3

    snapshot = router.snapshot()
    assert snapshot["available"] == 1
    statuses = {m["provider"]: m["status"] for m in snapshot["models"]}
    assert statuses == {"zhipu": "cooldown", "groq": "available"}


def test_route_skips_expired_free_model() -> None:
    clock = FakeClock(now=2_000_000.0)
    recorder: list = []
    expired = make_candidate("zhipu", "glm-expired", free_until=clock.now - 1)
    active = make_candidate("groq", "llama-free", free_until=clock.now + 3600)
    scripts = {expired.key: ["ok"], active.key: ["ok"]}
    router = ModelRouter(
        [expired, active],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )

    result = router.route(MESSAGES)

    assert result.provider == "groq"
    # 免费期过期是跳过（未发起请求），不算切换
    assert result.failover_count == 0
    assert result.attempts[0]["status"] == "skipped"
    assert result.attempts[0]["error_kind"] == "free_expired"
    assert [key for key, _ in recorder] == [active.key]

    statuses = {m["model"]: m["status"] for m in router.snapshot()["models"]}
    assert statuses == {"glm-expired": "free_expired", "llama-free": "available"}

    # 免费期到达后 active 也变为过期，所有渠道耗尽
    clock.advance(3601)
    with pytest.raises(AllModelsExhaustedError) as exc_info:
        router.route(MESSAGES)
    assert len(exc_info.value.attempts) == 2
    # 两次都是免费期过期跳过，无真实调用失败
    assert exc_info.value.failover_count == 0


def test_route_rate_limit_uses_retry_after_and_recovers_after_cooldown() -> None:
    clock = FakeClock()
    recorder: list = []
    c1 = make_candidate("zhipu", "m1")
    c2 = make_candidate("groq", "m2")
    scripts = {
        c1.key: [ProviderError("too many requests", status=429, kind="rate_limit", retry_after=30.0), "ok"],
        c2.key: ["ok", "ok"],
    }
    router = ModelRouter(
        [c1, c2],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
        exhausted_cooldown=1800,
    )

    assert router.route(MESSAGES).provider == "groq"
    state = router.snapshot()["models"][0]
    assert state["status"] == "cooldown"
    assert state["cooldown_until"] == pytest.approx(clock.now + 30.0)

    clock.advance(29)
    assert router.route(MESSAGES).provider == "groq"
    clock.advance(2)
    # 冷却结束后 zhipu 恢复，优先被使用
    result = router.route(MESSAGES)
    assert result.provider == "zhipu"
    assert result.failover_count == 0


def test_route_switches_on_unexpected_exception_and_all_failed() -> None:
    clock = FakeClock()
    recorder: list = []
    c1 = make_candidate("zhipu", "m1")
    c2 = make_candidate("groq", "m2")
    scripts = {
        c1.key: [RuntimeError("boom"), RuntimeError("boom"), RuntimeError("boom")],
        c2.key: ["ok", "ok", "ok"],
    }
    router = ModelRouter(
        [c1, c2],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )

    result = router.route(MESSAGES)
    assert result.provider == "groq"
    assert result.attempts[0]["error_kind"] == "unexpected"


def test_route_all_failed_raises_and_logs_attempts() -> None:
    clock = FakeClock()
    recorder: list = []
    c1 = make_candidate("zhipu", "m1")
    c2 = make_candidate("groq", "m2")
    scripts = {
        c1.key: [ProviderError("auth", status=401, kind="auth")],
        c2.key: [ProviderError("down", status=500, kind="server")],
    }
    router = ModelRouter(
        [c1, c2],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )

    with pytest.raises(AllModelsExhaustedError) as exc_info:
        router.route(MESSAGES)

    error = exc_info.value
    assert error.failover_count == 1
    assert [a["status"] for a in error.attempts] == ["error", "error"]
    assert [a["error_kind"] for a in error.attempts] == ["auth", "server"]
    assert router.snapshot()["available"] == 0


def test_route_with_no_candidates() -> None:
    router = ModelRouter([])
    with pytest.raises(AllModelsExhaustedError) as exc_info:
        router.route(MESSAGES)
    assert exc_info.value.attempts == []
    assert router.snapshot() == {"models": [], "total": 0, "available": 0}
    assert router.list_models() == []
