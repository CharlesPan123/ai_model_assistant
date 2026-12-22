"""档位内路由策略：默认 order 逐字节不变；pace 让快到期的免费额度优先用掉。"""

from ai_model_assistant.model_router import ModelRouter, apply_routing_strategy
from ai_model_assistant.providers.registry import (
    BILLING_CREDIT,
    BILLING_FREE,
    BILLING_PAID,
    ModelCandidate,
)


def _candidate(provider: str, model: str, *, tier: str, free_until=None, priority=100):
    return ModelCandidate(
        provider=provider,
        provider_name=provider,
        model=model,
        base_url="https://example.test/v1",
        api_key="k",
        free_until=free_until,
        priority=priority,
        billing_type=tier,
    )


def _ids(candidates):
    return [c.key for c in candidates]


def test_order_strategy_is_identity():
    """默认 order：保持传入顺序（registry 已按 billing/priority 排好）。"""
    candidates = [
        _candidate("zhipu", "a", tier=BILLING_FREE, priority=10),
        _candidate("groq", "b", tier=BILLING_FREE, priority=20),
        _candidate("deepseek", "c", tier=BILLING_PAID, priority=30),
    ]
    assert _ids(apply_routing_strategy(candidates, "order")) == _ids(candidates)


def test_pace_prefers_soonest_expiry_within_tier():
    """pace：同档位内，快过期的优先；无期限的排后面；不越档。"""
    candidates = [
        _candidate("a", "no-expiry", tier=BILLING_FREE, free_until=None, priority=1),
        _candidate("b", "late", tier=BILLING_FREE, free_until=2000.0, priority=2),
        _candidate("c", "soon", tier=BILLING_FREE, free_until=1500.0, priority=3),
        # 付费档（free_until 更小）绝不能排到免费档前面
        _candidate("d", "paid", tier=BILLING_PAID, free_until=1000.0, priority=4),
    ]
    result = apply_routing_strategy(candidates, "pace")
    assert _ids(result) == [
        "c:soon",  # 免费档内 free_until 最早
        "b:late",
        "a:no-expiry",  # 无期限排最后
        "d:paid",  # 仍在整个免费档之后
    ]


def test_pace_keeps_priority_as_tiebreaker():
    """pace：同档位且 free_until 相同时，按原 priority 顺序（稳定）。"""
    candidates = [
        _candidate("a", "x", tier=BILLING_FREE, free_until=1500.0, priority=20),
        _candidate("b", "y", tier=BILLING_FREE, free_until=1500.0, priority=10),
    ]
    # registry 传入顺序已按 priority 排好 (b, a)，pace 应稳定保持
    ordered = [candidates[1], candidates[0]]
    assert _ids(apply_routing_strategy(ordered, "pace")) == ["b:y", "a:x"]


def test_pace_does_not_cross_billing_tiers():
    """pace：积分档的快过期模型也不能排到免费档前面。"""
    candidates = [
        _candidate("credit", "c", tier=BILLING_CREDIT, free_until=1000.0),
        _candidate("free", "f", tier=BILLING_FREE, free_until=9000.0),
    ]
    assert _ids(apply_routing_strategy(candidates, "pace")) == ["free:f", "credit:c"]


def test_unknown_strategy_falls_back_to_order():
    candidates = [_candidate("a", "x", tier=BILLING_FREE)]
    assert _ids(apply_routing_strategy(candidates, "bogus")) == _ids(candidates)


def test_router_accepts_strategy_and_defaults_to_order():
    """ModelRouter 注入策略；默认构造行为不变。"""
    candidates = [
        _candidate("a", "no-expiry", tier=BILLING_FREE, free_until=None),
        _candidate("b", "soon", tier=BILLING_FREE, free_until=1500.0),
    ]
    default_router = ModelRouter(candidates)
    assert _ids(default_router._candidates) == _ids(candidates)
    pace_router = ModelRouter(candidates, strategy="pace")
    assert _ids(pace_router._candidates) == ["b:soon", "a:no-expiry"]


def test_build_router_default_env_is_order():
    """未设置 AI_ROUTING_STRATEGY 时 build_router 保持 order（默认行为不变）。"""
    from ai_model_assistant.model_router import build_router

    candidates = [
        _candidate("a", "no-expiry", tier=BILLING_FREE, free_until=None),
        _candidate("b", "soon", tier=BILLING_FREE, free_until=1500.0),
    ]
    router = build_router(candidates, env={})
    assert router.strategy == "order"
    assert _ids(router._candidates) == ["a:no-expiry", "b:soon"]

    paced = build_router(candidates, env={"AI_ROUTING_STRATEGY": "pace"})
    assert paced.strategy == "pace"
    assert _ids(paced._candidates) == ["b:soon", "a:no-expiry"]


def test_session_sticky_off_ignores_preferred_cache():
    """会话保持 off：不复用上次成功缓存，每次按档位策略从头路由。"""
    candidates = [
        _candidate("a", "first", tier=BILLING_FREE, priority=1),
        _candidate("b", "second", tier=BILLING_FREE, priority=2),
    ]
    sticky = ModelRouter(candidates)
    sticky.set_preferred_key("b:second")
    assert _ids(sticky._ordered_candidates()) == ["b:second", "a:first"]  # 复用缓存

    nonsticky = ModelRouter(candidates, session_sticky=False)
    nonsticky.set_preferred_key("b:second")
    assert _ids(nonsticky._ordered_candidates()) == ["a:first", "b:second"]  # 忽略缓存


def test_session_sticky_default_on():
    """默认开启会话保持，行为与现状一致。"""
    router = ModelRouter([])
    assert router.session_sticky is True
