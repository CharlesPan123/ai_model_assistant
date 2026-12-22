from ai_model_assistant.lanes import LanePool


def test_lane_pool_limits_per_user_and_candidate_and_releases() -> None:
    pool = LanePool(max_concurrency=1, wait_seconds=0.05)
    with pool.acquire(1, "zhipu:glm-4-flash") as first:
        assert first is True
        with pool.acquire(1, "zhipu:glm-4-flash") as busy:
            assert busy is False
        # 同用户的其他候选、其他用户的同名候选互不影响
        with pool.acquire(1, "groq:llama") as other_candidate:
            assert other_candidate is True
        with pool.acquire(2, "zhipu:glm-4-flash") as other_user:
            assert other_user is True
    with pool.acquire(1, "zhipu:glm-4-flash") as again:
        assert again is True
    assert pool.snapshot()["lanes"] == 3
    assert pool.max_concurrency == 1
    assert LanePool(max_concurrency=0).max_concurrency == 1
    assert LanePool(wait_seconds=-5).wait_seconds == 0.0
