"""长对话档位上限：请求 token 超过阈值时，只保留指定计费档位以内的候选。

默认关闭（threshold=0），不改变任何现有行为。
"""

from ai_model_assistant.model_router import apply_long_context_limit
from ai_model_assistant.providers.registry import (
    BILLING_CREDIT,
    BILLING_FREE,
    BILLING_PAID,
    ModelCandidate,
)


def _candidate(provider: str, tier: str) -> ModelCandidate:
    return ModelCandidate(
        provider=provider,
        provider_name=provider,
        model="m",
        base_url="https://example.test/v1",
        api_key="k",
        billing_type=tier,
    )


def _ids(candidates):
    return [c.provider for c in candidates]


def test_disabled_by_default():
    candidates = [_candidate("free", BILLING_FREE), _candidate("paid", BILLING_PAID)]
    # threshold=0 → 不限制
    assert _ids(apply_long_context_limit(candidates, 999999, 0, BILLING_FREE)) == ["free", "paid"]


def test_below_threshold_no_limit():
    candidates = [_candidate("free", BILLING_FREE), _candidate("paid", BILLING_PAID)]
    assert _ids(apply_long_context_limit(candidates, 100, 1000, BILLING_FREE)) == ["free", "paid"]


def test_above_threshold_limits_to_free_tier():
    candidates = [
        _candidate("free", BILLING_FREE),
        _candidate("credit", BILLING_CREDIT),
        _candidate("paid", BILLING_PAID),
    ]
    result = apply_long_context_limit(candidates, 2000, 1000, BILLING_FREE)
    assert _ids(result) == ["free"]


def test_above_threshold_credit_cap_keeps_free_and_credit():
    candidates = [
        _candidate("free", BILLING_FREE),
        _candidate("credit", BILLING_CREDIT),
        _candidate("paid", BILLING_PAID),
    ]
    result = apply_long_context_limit(candidates, 2000, 1000, BILLING_CREDIT)
    assert _ids(result) == ["free", "credit"]


def test_unknown_tier_is_noop():
    candidates = [_candidate("free", BILLING_FREE), _candidate("paid", BILLING_PAID)]
    assert _ids(apply_long_context_limit(candidates, 2000, 1000, "bogus")) == ["free", "paid"]


def test_never_returns_empty_when_candidates_exist():
    """若上限档位下没有任何候选，保留原列表，避免请求必然 503。"""
    candidates = [_candidate("paid", BILLING_PAID), _candidate("credit", BILLING_CREDIT)]
    result = apply_long_context_limit(candidates, 2000, 1000, BILLING_FREE)
    assert _ids(result) == ["paid", "credit"]


def test_router_applies_long_context_limit_end_to_end():
    """长对话（超阈值）实际路由时跳过付费档，只调用免费档。"""
    from ai_model_assistant.model_router import ModelRouter
    from ai_model_assistant.providers.base import ChatResult, Provider

    candidates = [
        ModelCandidate(
            provider=p,
            provider_name=p,
            model="m",
            base_url="https://example.test/v1",
            api_key="k",
            billing_type=tier,
        )
        for p, tier in (("free", BILLING_FREE), ("paid", BILLING_PAID))
    ]
    called = []

    class Recorder(Provider):
        def __init__(self, candidate):
            super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
            self.candidate = candidate

        def complete(self, messages):
            called.append(self.candidate.provider)
            return ChatResult(content="ok", model=self.candidate.model)

    router = ModelRouter(
        candidates,
        provider_factory=Recorder,
        long_context_tokens=100,
        long_context_max_tier=BILLING_FREE,
    )
    # 短对话：走免费档（默认第一）
    router.route([{"role": "user", "content": "hi"}])
    assert called == ["free"]

    called.clear()
    # 长对话（超 100 token 估算）：付费档被上限过滤，仍只走免费档
    router.route([{"role": "user", "content": "很长的内容 " * 200}])
    assert called == ["free"]


def test_router_long_context_disabled_by_default_calls_paid_when_free_fails():
    """默认未启用上限时，免费失败会照常切到付费（行为不变）。"""
    from ai_model_assistant.model_router import ModelRouter
    from ai_model_assistant.providers.base import ChatResult, Provider, ProviderError

    candidates = [
        ModelCandidate(
            provider=p,
            provider_name=p,
            model="m",
            base_url="https://example.test/v1",
            api_key="k",
            billing_type=tier,
        )
        for p, tier in (("free", BILLING_FREE), ("paid", BILLING_PAID))
    ]
    called = []

    class Recorder(Provider):
        def __init__(self, candidate):
            super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
            self.candidate = candidate

        def complete(self, messages):
            called.append(self.candidate.provider)
            if self.candidate.provider == "free":
                raise ProviderError("额度用完", status=429, kind="quota")
            return ChatResult(content="ok", model=self.candidate.model)

    router = ModelRouter(candidates, provider_factory=Recorder)
    router.route([{"role": "user", "content": "很长的内容 " * 200}])
    assert called == ["free", "paid"]
