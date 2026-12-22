import json

import pytest

from ai_model_assistant import api_keys, auth, usage
from ai_model_assistant.api_keys import ApiKeyError
from ai_model_assistant.auth import AuthError


# ---------- 用量明细重算（纯函数，不依赖 MySQL） ----------


def test_analyze_attempts_recomputes_failover_and_attempt_stats() -> None:
    """从 attempts 明细重算切换次数（修正历史错误口径），并按厂商汇总逐次尝试。"""
    rows = [
        {
            "id": 1,
            "provider": "groq",
            "model": "llama-free",
            "api_key_id": "k1",
            "user_id": 1,
            # 历史错误值：9 个 skipped + success 被记成 9 次切换
            "failover_count": 9,
            "attempts_json": json.dumps(
                [
                    {
                        "provider": "zhipu",
                        "provider_name": "智谱 BigModel",
                        "model": "glm-4-flash",
                        "status": "skipped",
                        "error_kind": "cooldown",
                        "duration_ms": 0,
                    }
                ]
                * 9
                + [
                    {
                        "provider": "groq",
                        "provider_name": "Groq",
                        "model": "llama-free",
                        "status": "success",
                        "duration_ms": 3400,
                    }
                ]
            ),
        },
        {
            "id": 2,
            "provider": "groq",
            "model": "llama-free",
            "api_key_id": "k1",
            "user_id": 1,
            "failover_count": 1,
            "attempts_json": json.dumps(
                [
                    {
                        "provider": "zhipu",
                        "provider_name": "智谱 BigModel",
                        "model": "glm-4-flash",
                        "status": "error",
                        "error_kind": "quota",
                        "duration_ms": 120,
                    },
                    {
                        "provider": "groq",
                        "provider_name": "Groq",
                        "model": "llama-free",
                        "status": "success",
                        "duration_ms": 6800,
                    },
                ]
            ),
        },
    ]

    result = usage.analyze_attempts(rows)

    # 历史 9 次切换被修正为 0（全是跳过），真实失败 1 次保留
    assert result["failover_by_id"] == {1: 0, 2: 1}
    assert result["total_failover"] == 1
    assert result["failover_by_provider"][("groq", "llama-free")] == 1
    assert result["failover_by_key"]["k1"] == 1
    assert result["failover_by_user"][1] == 1

    by_attempt = {(x["provider"], x["model"]): x for x in result["by_attempt"]}
    zhipu = by_attempt[("zhipu", "glm-4-flash")]
    assert zhipu["attempts"] == 10
    assert zhipu["skipped"] == 9
    assert zhipu["error"] == 1
    assert zhipu["provider_name"] == "智谱 BigModel"
    groq = by_attempt[("groq", "llama-free")]
    assert groq["success"] == 2
    assert groq["avg_duration_ms"] == (3400 + 6800) // 2
    assert len(result["attempts_by_id"][1]) == 10


def test_analyze_attempts_handles_missing_or_broken_json() -> None:
    """缺失/损坏明细时回退到存储的 failover_count，不丢历史统计。"""
    rows = [
        {"id": 1, "provider": "zhipu", "api_key_id": "k1", "user_id": 1, "failover_count": 3, "attempts_json": None},
        {"id": 2, "provider": "groq", "api_key_id": "k1", "user_id": 1, "failover_count": 1, "attempts_json": "{bad"},
    ]
    result = usage.analyze_attempts(rows)
    assert result["failover_by_id"] == {1: 3, 2: 1}
    assert result["total_failover"] == 4
    assert result["by_attempt"] == []


# ---------- 用户与登录 ----------


def test_first_user_becomes_admin_and_duplicate_username_rejected(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    assert admin["is_admin"] is True
    assert admin["username"] == "alice"

    second = auth.register_user(mysql_conn, "bob", "secret456")
    assert second["is_admin"] is False

    with pytest.raises(AuthError) as exc_info:
        auth.register_user(mysql_conn, "ALICE", "another123")
    assert exc_info.value.status == 409


@pytest.mark.parametrize(
    "username,password,fragment",
    [
        ("ab", "secret123", "用户名"),
        ("bad name!", "secret123", "用户名"),
        ("alice", "123", "密码"),
        ("alice", "x" * 200, "密码"),
    ],
)
def test_register_validates_input(mysql_conn, username, password, fragment) -> None:
    with pytest.raises(AuthError) as exc_info:
        auth.register_user(mysql_conn, username, password)
    assert exc_info.value.status == 400
    assert fragment in exc_info.value.message


def test_authenticate_and_sessions(mysql_conn) -> None:
    user = auth.register_user(mysql_conn, "alice", "secret123")

    assert auth.authenticate_user(mysql_conn, "alice", "secret123")["id"] == user["id"]
    with pytest.raises(AuthError) as exc_info:
        auth.authenticate_user(mysql_conn, "alice", "wrong-password")
    assert exc_info.value.status == 401

    token = auth.create_session(mysql_conn, user["id"], days=7)
    assert auth.get_user_by_session(mysql_conn, token)["username"] == "alice"
    assert auth.get_user_by_session(mysql_conn, "invalid-token") is None
    assert auth.get_user_by_session(mysql_conn, token, now=4_000_000_000) is None

    auth.delete_session(mysql_conn, token)
    assert auth.get_user_by_session(mysql_conn, token) is None


def test_disable_user_blocks_login_and_existing_sessions(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    bob = auth.register_user(mysql_conn, "bob", "secret456")
    token = auth.create_session(mysql_conn, bob["id"], days=7)
    assert auth.get_user_by_session(mysql_conn, token)["username"] == "bob"

    # 管理员不能禁用自己
    with pytest.raises(AuthError) as exc_info:
        auth.set_user_disabled(mysql_conn, admin["id"], True, actor_id=admin["id"])
    assert exc_info.value.status == 400

    disabled = auth.set_user_disabled(mysql_conn, bob["id"], True, actor_id=admin["id"])
    assert disabled["disabled"] is True
    # 禁用后已有会话立即失效、不能重新登录
    assert auth.get_user_by_session(mysql_conn, token) is None
    with pytest.raises(AuthError) as exc_info:
        auth.authenticate_user(mysql_conn, "bob", "secret456")
    assert exc_info.value.status == 403
    assert "禁用" in exc_info.value.message

    # 恢复登录后可以重新登录
    enabled = auth.set_user_disabled(mysql_conn, bob["id"], False, actor_id=admin["id"])
    assert enabled["disabled"] is False
    assert auth.authenticate_user(mysql_conn, "bob", "secret456")["username"] == "bob"

    with pytest.raises(AuthError) as exc_info:
        auth.set_user_disabled(mysql_conn, 999999, True, actor_id=admin["id"])
    assert exc_info.value.status == 404


# ---------- API Key ----------


def test_api_key_lifecycle_and_permissions(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    bob = auth.register_user(mysql_conn, "bob", "secret456")

    item, raw_key = api_keys.create_key(mysql_conn, admin["id"], "客服机器人")
    assert item["name"] == "客服机器人"
    assert item["owner"] == "alice"
    assert raw_key.startswith("sk-aima-")
    assert raw_key not in item["key"]
    assert item["key"].startswith(raw_key[: len("sk-aima-") + 4])
    assert item["key"].endswith(raw_key[-4:])

    # 明文两次生成不应相同
    bob_item, raw_key2 = api_keys.create_key(mysql_conn, bob["id"], "bob-key")
    assert raw_key2 != raw_key

    assert api_keys.verify_key(mysql_conn, raw_key)["user_id"] == admin["id"]
    assert api_keys.verify_key(mysql_conn, "sk-aima-not-exists") is None

    admin_keys = api_keys.list_keys(mysql_conn, admin["id"])
    all_keys = api_keys.list_keys(mysql_conn)
    assert [k["name"] for k in admin_keys] == ["客服机器人"]
    assert len(all_keys) == 2

    # 普通用户不能删除他人的 Key
    with pytest.raises(ApiKeyError) as exc_info:
        api_keys.revoke_key(mysql_conn, item["id"], bob)
    assert exc_info.value.status == 403

    # 管理员同样不能删除他人的 Key（所有账户按用户隔离）
    with pytest.raises(ApiKeyError) as exc_info:
        api_keys.revoke_key(mysql_conn, bob_item["id"], admin)
    assert exc_info.value.status == 403

    # 管理员只能删除自己的 Key
    api_keys.revoke_key(mysql_conn, item["id"], admin)
    assert api_keys.verify_key(mysql_conn, raw_key) is None
    assert api_keys.verify_key(mysql_conn, raw_key2)["user_id"] == bob["id"]
    assert [k["name"] for k in api_keys.list_keys(mysql_conn)] == ["bob-key"]

    with pytest.raises(ApiKeyError) as exc_info:
        api_keys.revoke_key(mysql_conn, item["id"], admin)
    assert exc_info.value.status == 404


def test_api_key_name_validation(mysql_conn) -> None:
    user = auth.register_user(mysql_conn, "alice", "secret123")
    with pytest.raises(ApiKeyError):
        api_keys.create_key(mysql_conn, user["id"], "   ")
    with pytest.raises(ApiKeyError):
        api_keys.create_key(mysql_conn, user["id"], "x" * 60)


def test_touch_last_used(mysql_conn) -> None:
    user = auth.register_user(mysql_conn, "alice", "secret123")
    item, _ = api_keys.create_key(mysql_conn, user["id"], "k1")
    assert item["last_used_at"] is None

    api_keys.touch_last_used(mysql_conn, item["id"])
    refreshed = api_keys.list_keys(mysql_conn, user["id"])[0]
    assert refreshed["last_used_at"] is not None


# ---------- 用量统计 ----------


def test_log_request_and_stats_queries(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    bob = auth.register_user(mysql_conn, "bob", "secret456")
    key_a, _ = api_keys.create_key(mysql_conn, admin["id"], "alice-key")
    key_b, _ = api_keys.create_key(mysql_conn, bob["id"], "bob-key")

    usage.log_request(
        mysql_conn,
        user_id=admin["id"],
        api_key_id=key_a["id"],
        provider="zhipu",
        provider_name="智谱 BigModel",
        model="glm-4-flash",
        status="success",
        duration_ms=1200,
        failover_count=0,
        attempts=[{"provider": "zhipu", "model": "glm-4-flash", "status": "success"}],
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
    )
    usage.log_request(
        mysql_conn,
        user_id=admin["id"],
        api_key_id=key_a["id"],
        provider="groq",
        provider_name="Groq",
        model="llama-free",
        status="success",
        duration_ms=800,
        failover_count=1,
        attempts=[
            {"provider": "zhipu", "model": "glm-4-flash", "status": "error"},
            {"provider": "groq", "model": "llama-free", "status": "success"},
        ],
        prompt_tokens=20,
        completion_tokens=10,
        total_tokens=30,
    )
    usage.log_request(
        mysql_conn,
        user_id=bob["id"],
        api_key_id=key_b["id"],
        provider="",
        provider_name="",
        model="",
        status="failed",
        duration_ms=300,
        failover_count=1,
        attempts=[{"status": "error"}],
        error="所有已接入的免费模型当前均不可用或免费额度已耗尽",
    )

    stats = usage.get_stats(mysql_conn)
    assert stats["totals"]["requests"] == 3
    assert stats["totals"]["success"] == 2
    assert stats["totals"]["failed"] == 1
    assert stats["totals"]["total_duration_ms"] == 2300
    assert stats["totals"]["avg_duration_ms"] == 767
    # 明细重算：首条 success=0；第二条 [error,success]=1；第三条仅 1 次 error 无后续候选=0
    assert stats["totals"]["failover_count"] == 1
    assert stats["totals"]["total_tokens"] == 180

    providers = {(p["provider"], p["model"]): p for p in stats["by_provider"]}
    assert set(providers) == {("zhipu", "glm-4-flash"), ("groq", "llama-free")}
    assert providers[("groq", "llama-free")]["provider_name"] == "Groq"
    assert providers[("zhipu", "glm-4-flash")]["requests"] == 1
    assert providers[("zhipu", "glm-4-flash")]["avg_duration_ms"] == 1200

    keys = {k["api_key_id"]: k for k in stats["by_key"]}
    assert keys[key_a["id"]]["name"] == "alice-key"
    assert keys[key_a["id"]]["requests"] == 2
    assert keys[key_a["id"]]["total_duration_ms"] == 2000
    assert keys[key_a["id"]]["last_used_at"] is not None
    assert keys[key_b["id"]]["owner"] == "bob"

    users = {u["username"]: u for u in stats["by_user"]}
    assert users["alice"]["requests"] == 2
    assert users["alice"]["total_tokens"] == 180
    assert users["bob"]["requests"] == 1

    recent = stats["recent"]
    assert len(recent) == 3
    assert recent[0]["username"] == "bob"
    assert recent[0]["status"] == "failed"
    assert recent[1]["key_name"] == "alice-key"
    assert recent[1]["provider_name"] == "Groq"

    # 仅查看 alice 的数据
    alice_stats = usage.get_stats(mysql_conn, user_id=admin["id"])
    assert alice_stats["totals"]["requests"] == 2
    assert [u["username"] for u in alice_stats["by_user"]] == ["alice"]
    assert {k["name"] for k in alice_stats["by_key"]} == {"alice-key"}

    # 按 API Key 过滤
    bob_stats = usage.get_stats(mysql_conn, api_key_id=key_b["id"])
    assert bob_stats["totals"]["requests"] == 1
    assert bob_stats["totals"]["failed"] == 1
    assert bob_stats["by_provider"] == []
    assert [k["name"] for k in bob_stats["by_key"]] == ["bob-key"]


def test_attempt_details_are_stored_in_realtime_with_cache_hit(mysql_conn) -> None:
    """每次厂商调用 / 跳过都单独写入明细，调用中实时可见并标记是否命中成功缓存。"""
    user = auth.register_user(mysql_conn, "alice", "secret123")
    key, _ = api_keys.create_key(mysql_conn, user["id"], "ai-work-flow")

    request_id = usage.start_request(mysql_conn, user_id=user["id"], api_key_id=key["id"])
    usage.log_attempt_event(
        mysql_conn,
        request_id=request_id,
        provider="zhipu",
        provider_name="智谱 BigModel",
        model="glm-4-flash",
        status="skipped",
        error_kind="cooldown",
        error="模型冷却中",
    )
    attempt_id = usage.start_attempt(
        mysql_conn,
        request_id=request_id,
        provider="groq",
        provider_name="Groq",
        model="llama-free",
        cache_hit=True,
    )

    # 模型尚未返回时，最近调用记录就能看到进行中的请求与「调用中」的厂商明细
    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["recent"][0]["status"] == "pending"
    attempts = stats["recent"][0]["attempts"]
    assert [a["status"] for a in attempts] == ["skipped", "calling"]
    assert attempts[0]["error_kind"] == "cooldown"
    assert attempts[1]["provider"] == "groq"
    assert attempts[1]["cache_hit"] is True
    assert attempts[1]["finished_at"] is None

    usage.finish_attempt(
        mysql_conn,
        attempt_id,
        status="success",
        duration_ms=1234,
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
    )
    usage.finish_request(
        mysql_conn,
        request_id,
        provider="groq",
        provider_name="Groq",
        model="llama-free",
        status="success",
        duration_ms=1234,
        failover_count=0,
        attempts=[
            {
                "provider": "groq",
                "provider_name": "Groq",
                "model": "llama-free",
                "status": "success",
                "duration_ms": 1234,
                "cache_hit": True,
            }
        ],
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
    )

    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["recent"][0]["status"] == "success"
    attempts = stats["recent"][0]["attempts"]
    assert [a["status"] for a in attempts] == ["skipped", "success"]
    assert attempts[1]["provider"] == "groq"
    assert attempts[1]["model"] == "llama-free"
    assert attempts[1]["duration_ms"] == 1234
    assert attempts[1]["total_tokens"] == 30
    assert attempts[1]["cache_hit"] is True
    assert attempts[1]["finished_at"] is not None


def test_p0_usage_fields_and_health_persistence_roundtrip(mysql_config, mysql_conn) -> None:
    from ai_model_assistant.candidate_health import HealthStore
    from ai_model_assistant.error_policy import policy_for_kind

    user = auth.register_user(mysql_conn, "alice", "secret123")
    key, _ = api_keys.create_key(mysql_conn, user["id"], "p0")
    request_id = usage.start_request(
        mysql_conn, user_id=user["id"], api_key_id=key["id"], stream=True
    )
    attempt_id = usage.start_attempt(
        mysql_conn, request_id=request_id, provider="zhipu", provider_name="Z", model="m"
    )
    usage.finish_attempt(
        mysql_conn,
        attempt_id,
        status="error",
        error_kind="quota",
        error="quota exceeded",
        duration_ms=100,
        first_token_ms=0,
        committed=False,
        rest_until=1_700_000_000,
    )
    usage.log_attempt_event(
        mysql_conn,
        request_id=request_id,
        provider="groq",
        provider_name="G",
        model="m2",
        status="success",
        duration_ms=50,
        first_token_ms=20,
        committed=True,
        prompt_tokens=1,
        completion_tokens=2,
        total_tokens=3,
    )
    usage.finish_request(
        mysql_conn,
        request_id,
        provider="groq",
        provider_name="G",
        model="m2",
        status="success",
        duration_ms=150,
        failover_count=1,
        attempts=[],
        prompt_tokens=1,
        completion_tokens=2,
        total_tokens=3,
        stream=True,
        first_token_ms=20,
    )
    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    recent = stats["recent"][0]
    assert recent["stream"] is True
    assert recent["first_token_ms"] == 20
    first, second = recent["attempts"]
    assert first["rest_until"] == pytest.approx(1_700_000_000, abs=0.01)
    assert first["committed"] is False
    assert first["first_token_ms"] == 0
    assert second["committed"] is True
    assert second["first_token_ms"] == 20
    assert second["rest_until"] is None

    store = HealthStore(mysql_config)
    quota = policy_for_kind("quota")
    store.record_failure(
        mysql_conn, user_id=user["id"], key="zhipu:m", policy=quota, error="quota exceeded", now=1000.0
    )
    assert store.describe(user["id"], "zhipu:m").rest_until == 2800.0
    fresh = HealthStore(mysql_config)
    fresh.load(mysql_conn, user["id"])
    restored = fresh.describe(user["id"], "zhipu:m")
    assert restored.rest_until == pytest.approx(2800.0, abs=0.01)
    assert restored.rest_reason == "quota"
    assert restored.failure_streak == 1

    store.record_success(mysql_conn, user_id=user["id"], key="zhipu:m", now=1500.0)
    fresh2 = HealthStore(mysql_config)
    fresh2.load(mysql_conn, user["id"])
    cleared = fresh2.describe(user["id"], "zhipu:m")
    assert cleared.rest_until is None
    assert cleared.failure_streak == 0
    assert cleared.fail_count == 0
    assert cleared.last_success_at == pytest.approx(1500.0, abs=0.01)


def test_get_stats_recent_pagination_and_failed_attempt_target(mysql_conn) -> None:
    """最近调用记录默认每页 5 条；失败日志 provider/model 缺失时从逐次明细回填。"""
    user = auth.register_user(mysql_conn, "alice", "secret123")
    key, _ = api_keys.create_key(mysql_conn, user["id"], "pager")
    for _ in range(7):
        usage.log_request(
            mysql_conn,
            user_id=user["id"],
            api_key_id=key["id"],
            provider="zhipu",
            provider_name="智谱 BigModel",
            model="glm-4-flash",
            status="success",
            duration_ms=100,
            failover_count=0,
            attempts=[],
        )
    usage.log_request(
        mysql_conn,
        user_id=user["id"],
        api_key_id=key["id"],
        provider="",
        provider_name="",
        model="",
        status="failed",
        duration_ms=10,
        failover_count=1,
        attempts=[
            {
                "provider": "zhipu",
                "provider_name": "智谱 BigModel",
                "model": "glm-4-flash",
                "status": "error",
                "error_kind": "quota",
            },
            {
                "provider": "groq",
                "provider_name": "Groq",
                "model": "llama-free",
                "status": "error",
                "error_kind": "server",
            },
            {
                "provider": "siliconflow",
                "provider_name": "硅基流动",
                "model": "skipped-model",
                "status": "skipped",
                "error_kind": "cooldown",
            },
        ],
        error="all failed",
    )

    default = usage.get_stats(mysql_conn, user_id=user["id"])
    assert default["recent_total"] == 8
    assert default["recent_page"] == 1
    assert default["recent_page_size"] == 5
    assert default["recent_total_pages"] == 2
    assert len(default["recent"]) == 5
    latest = default["recent"][0]
    # 优先取最后一次实际调用（非 skipped）的模型
    assert latest["provider"] == "groq"
    assert latest["provider_name"] == "Groq"
    assert latest["model"] == "llama-free"

    second = usage.get_stats(mysql_conn, user_id=user["id"], recent_page=2)
    assert [item["model"] for item in second["recent"]] == ["glm-4-flash"] * 3
    assert second["recent_page"] == 2

    clamped = usage.get_stats(
        mysql_conn, user_id=user["id"], recent_page=99, recent_page_size=3
    )
    assert clamped["recent_page"] == 3
    assert clamped["recent_total_pages"] == 3
    assert len(clamped["recent"]) == 2
