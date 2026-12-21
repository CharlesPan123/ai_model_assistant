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

    # 第二次请求：历史成功的 groq 已进入缓存，直接优先使用，不再遍历前面的 zhipu
    clock.advance(10)
    second = router.route(MESSAGES)
    assert second.provider == "groq"
    assert [a["status"] for a in second.attempts] == ["success"]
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
    # 历史成功的 groq 在缓存中，继续优先使用，避免重复尝试其它渠道
    result = router.route(MESSAGES)
    assert result.provider == "groq"
    assert result.failover_count == 0
    # 缓存清空后回到原有顺序：冷却结束的 zhipu 恢复优先
    router.set_preferred_key(None)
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


def test_success_cache_prefers_last_successful_candidate() -> None:
    """历史成功的厂商/模型优先使用；失败时继续按原逻辑切换；停用后缓存清空。"""
    clock = FakeClock()
    recorder: list = []
    c1 = make_candidate("zhipu", "glm-quota")
    c2 = make_candidate("groq", "llama-free")
    c3 = make_candidate("deepseek", "deepseek-chat")
    server_error = lambda: ProviderError("server down", status=500, kind="server")  # noqa: E731
    scripts = {
        c1.key: [server_error(), server_error(), server_error()],
        c2.key: ["ok", "ok", server_error()],
        c3.key: ["ok", "ok", "ok"],
    }
    router = ModelRouter(
        [c1, c2, c3],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )

    # 第一次按原有顺序：zhipu 失败 → groq 成功，缓存 groq
    first = router.route(MESSAGES)
    assert first.provider == "groq"
    assert [a["status"] for a in first.attempts] == ["error", "success"]
    assert router.preferred_key == c2.key

    # 第二次直接优先走缓存的 groq（不触碰仍可能可用的 zhipu）
    clock.advance(5)
    second = router.route(MESSAGES)
    assert second.provider == "groq"
    assert [a["status"] for a in second.attempts] == ["success"]
    assert recorder[-1][0] == c2.key

    # 缓存厂商失败后继续按原有顺序切换，并把缓存更新为新成功的厂商
    clock.advance(20)
    third = router.route(MESSAGES)
    assert third.provider == "deepseek"
    assert [a["status"] for a in third.attempts] == ["error", "error", "success"]
    assert router.preferred_key == c3.key

    # 历史缓存的厂商被停用（新候选列表不含该 key）时自动清空缓存
    assert router.set_preferred_key(c1.key) is None
    assert router.preferred_key == c1.key
    router.set_preferred_key(c2.key)
    assert router.preferred_key == c2.key
    rebuilt = ModelRouter(
        [c1, c3],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )
    rebuilt.set_preferred_key(c2.key)
    assert rebuilt.preferred_key is None


def test_route_hooks_report_each_provider_attempt_and_cache_hit() -> None:
    """路由钩子能实时上报调用开始 / 结束 / 跳过，并准确标记缓存命中。"""
    clock = FakeClock()
    recorder: list = []
    events: list = []
    c1 = make_candidate("zhipu", "glm-free")
    c2 = make_candidate("groq", "llama-free")
    scripts = {
        c1.key: [ProviderError("额度已用完", status=429, kind="quota")],
        c2.key: ["ok", "ok"],
    }
    router = ModelRouter(
        [c1, c2],
        provider_factory=lambda c: ScriptedProvider(c, scripts[c.key], recorder),
        clock=clock,
    )

    def on_start(candidate, cache_hit):
        events.append(("start", candidate.key, cache_hit))
        return f"handle-{candidate.key}"

    def on_finish(handle, candidate, attempt):
        events.append(
            ("finish", handle, candidate.key, attempt["status"], attempt["cache_hit"])
        )

    def on_skip(candidate, cache_hit, attempt):
        events.append(("skip", candidate.key, cache_hit, attempt["error_kind"]))

    router.route(
        MESSAGES,
        on_attempt_start=on_start,
        on_attempt_finish=on_finish,
        on_attempt_skip=on_skip,
    )
    assert events == [
        ("start", c1.key, False),
        ("finish", f"handle-{c1.key}", c1.key, "error", False),
        ("start", c2.key, False),
        ("finish", f"handle-{c2.key}", c2.key, "success", False),
    ]

    events.clear()
    clock.advance(10)
    router.route(
        MESSAGES,
        on_attempt_start=on_start,
        on_attempt_finish=on_finish,
        on_attempt_skip=on_skip,
    )
    assert events == [
        ("start", c2.key, True),
        ("finish", f"handle-{c2.key}", c2.key, "success", True),
    ]

    # 清空缓存后回到原顺序：冷却中的 zhipu 通过 skip 钩子上报，不再实际调用
    events.clear()
    router.set_preferred_key(None)
    router.route(
        MESSAGES,
        on_attempt_start=on_start,
        on_attempt_finish=on_finish,
        on_attempt_skip=on_skip,
    )
    assert events == [
        ("skip", c1.key, False, "quota"),
        ("start", c2.key, False),
        ("finish", f"handle-{c2.key}", c2.key, "success", False),
    ]
