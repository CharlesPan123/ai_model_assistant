"""路由器成功缓存持久化的测试。

- _preferred_for 为纯逻辑，无需 MySQL，任何环境都能跑；
- router_state 的读写需要 MySQL（复用 conftest 的 mysql_conn 夹具）。
"""

from __future__ import annotations

from ai_model_assistant import router_state
from ai_model_assistant.providers.registry import ModelCandidate
from ai_model_assistant.server import _preferred_for


def _candidate(provider: str, model: str) -> ModelCandidate:
    return ModelCandidate(
        provider=provider,
        provider_name=provider,
        model=model,
        base_url="https://example.com/v1",
        api_key="k",
    )


# ---------- 纯逻辑：成功缓存选择 ----------


def test_preferred_for_stored_takes_priority() -> None:
    """持久化值有效时优先采用，使跨进程/重启的成功缓存生效。"""
    candidates = [_candidate("zhipu", "glm-5.3-flash"), _candidate("zhipu", "glm-4.5")]
    assert _preferred_for(candidates, "zhipu:glm-5.3-flash", "zhipu:glm-4.5") == "zhipu:glm-5.3-flash"


def test_preferred_for_falls_back_to_memory_when_stored_invalid() -> None:
    """持久化值已失效（厂商停用/模型删除）时回退内存缓存。"""
    candidates = [_candidate("zhipu", "glm-5.3-flash")]
    assert _preferred_for(candidates, "zhipu:glm-4.5", "zhipu:glm-5.3-flash") == "zhipu:glm-5.3-flash"


def test_preferred_for_none_when_both_invalid() -> None:
    """两者都不在当前候选里时返回 None，退回配置顺序。"""
    candidates = [_candidate("zhipu", "glm-5.3-flash")]
    assert _preferred_for(candidates, "zhipu:glm-4.5", "deepseek:deepseek-chat") is None


def test_preferred_for_none_when_no_cache() -> None:
    """无缓存时返回 None。"""
    candidates = [_candidate("zhipu", "glm-5.3-flash")]
    assert _preferred_for(candidates, None, None) is None


# ---------- 持久化读写（需要 MySQL） ----------


def test_save_and_load_preferred_roundtrip(mysql_conn, mysql_config) -> None:
    """写入后可读回，且用另一条连接也能读到，证明跨进程可见。"""
    import pymysql

    user_id = _ensure_user(mysql_conn)
    assert router_state.load_preferred(mysql_conn, user_id) is None

    assert router_state.save_preferred(
        mysql_conn, mysql_config, user_id, "zhipu:glm-5.3-flash"
    ) is True

    assert router_state.load_preferred(mysql_conn, user_id) == "zhipu:glm-5.3-flash"
    other = pymysql.connect(
        host=mysql_config.host,
        port=mysql_config.port,
        user=mysql_config.user,
        password=mysql_config.password,
        database=mysql_config.database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,  # 与项目 db.connect 约定一致，load_preferred 用 row.get()
    )
    try:
        assert router_state.load_preferred(other, user_id) == "zhipu:glm-5.3-flash"
    finally:
        other.close()


def test_save_preferred_is_idempotent(mysql_conn, mysql_config) -> None:
    """重复写入同一用户应更新而非新增，最终只保留最后一个值。"""
    user_id = _ensure_user(mysql_conn)
    assert router_state.save_preferred(mysql_conn, mysql_config, user_id, "a:m1") is True
    assert router_state.save_preferred(mysql_conn, mysql_config, user_id, "b:m2") is True
    assert router_state.load_preferred(mysql_conn, user_id) == "b:m2"

    with mysql_conn.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS n FROM router_state WHERE user_id = %s", (user_id,))
        assert cursor.fetchone()["n"] == 1


def test_load_preferred_degrades_on_missing_table() -> None:
    """读取失败（无连接/表不存在）时降级返回 None，不抛异常。"""

    class BrokenConn:
        def cursor(self):
            raise RuntimeError("db down")

    assert router_state.load_preferred(BrokenConn(), 1) is None  # type: ignore[arg-type]


def test_load_preferred_reads_and_strips() -> None:
    """用假 cursor 验证读取 SQL 与结果解析（无需 MySQL）。"""

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            assert "SELECT preferred_key FROM router_state" in sql
            assert params == (7,)

        def fetchone(self):
            return {"preferred_key": "  zhipu:glm-5.3-flash  "}

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    assert router_state.load_preferred(FakeConn(), 7) == "zhipu:glm-5.3-flash"  # type: ignore[arg-type]


def test_save_preferred_upserts_via_given_conn() -> None:
    """用假连接验证写入走 UPSERT、参数正确且提交（无需 MySQL）。"""

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            assert "INSERT INTO router_state" in sql
            assert "ON DUPLICATE KEY UPDATE" in sql
            assert params == (9, "zhipu:glm-5.3-flash")

    class FakeConn:
        def __init__(self):
            self.committed = False

        def cursor(self):
            return FakeCursor()

        def commit(self):
            self.committed = True

        def rollback(self):
            pass

    conn = FakeConn()
    assert router_state.save_preferred(conn, None, 9, "zhipu:glm-5.3-flash") is True  # type: ignore[arg-type]
    assert conn.committed is True


def test_save_preferred_empty_key_returns_false() -> None:
    """空 key 不写入，返回 False。"""
    assert router_state.save_preferred(None, None, 9, "  ") is False  # type: ignore[arg-type]


def _ensure_user(conn) -> int:
    """测试夹具已清空 users，插入一个用户供外键引用。"""
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, %s)",
            ("router_state_user", "x"),
        )
        user_id = cursor.lastrowid
    conn.commit()
    return int(user_id)


def test_clear_preferred_clears_only_chat_column() -> None:
    """清除聊天缓存只清空 preferred_key，不影响同一行的生图缓存（无需 MySQL）。"""

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            assert sql.strip().startswith("UPDATE router_state SET preferred_key = ''")
            assert "image_preferred_key" not in sql
            assert params == (5,)

    class FakeConn:
        def __init__(self) -> None:
            self.committed = False

        def cursor(self):
            return FakeCursor()

        def commit(self) -> None:
            self.committed = True

        def rollback(self) -> None:
            pass

    conn = FakeConn()
    assert router_state.clear_preferred(conn, None, 5) is True  # type: ignore[arg-type]
    assert conn.committed is True


def test_clear_preferred_roundtrip(mysql_conn, mysql_config) -> None:
    """写入缓存后清除，另一连接读不到，确认失败清缓存会跨进程生效。"""
    import pymysql

    user_id = _ensure_user(mysql_conn)
    assert router_state.save_preferred(mysql_conn, mysql_config, user_id, "zhipu:glm-5.3-flash")
    assert router_state.load_preferred(mysql_conn, user_id) == "zhipu:glm-5.3-flash"

    assert router_state.clear_preferred(mysql_conn, mysql_config, user_id) is True
    assert router_state.load_preferred(mysql_conn, user_id) is None

    other = pymysql.connect(
        host=mysql_config.host, port=mysql_config.port, user=mysql_config.user,
        password=mysql_config.password, database=mysql_config.database, charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        assert router_state.load_preferred(other, user_id) is None
    finally:
        other.close()


def test_chat_and_image_preferred_are_separate(mysql_conn, mysql_config) -> None:
    """聊天与生图成功缓存分开读写、分开清除，互不覆盖。"""
    user_id = _ensure_user(mysql_conn)
    assert router_state.save_preferred(mysql_conn, mysql_config, user_id, "zhipu:glm-4-flash")
    assert router_state.save_image_preferred(
        mysql_conn, mysql_config, user_id, "groq:llama-free"
    )
    assert router_state.load_preferred(mysql_conn, user_id) == "zhipu:glm-4-flash"
    assert router_state.load_image_preferred(mysql_conn, user_id) == "groq:llama-free"

    # 更新生图缓存不影响聊天缓存
    assert router_state.save_image_preferred(
        mysql_conn, mysql_config, user_id, "siliconflow:picture"
    )
    assert router_state.load_preferred(mysql_conn, user_id) == "zhipu:glm-4-flash"
    assert router_state.load_image_preferred(mysql_conn, user_id) == "siliconflow:picture"

    # 清除聊天缓存不影响生图缓存
    assert router_state.clear_preferred(mysql_conn, mysql_config, user_id) is True
    assert router_state.load_preferred(mysql_conn, user_id) is None
    assert router_state.load_image_preferred(mysql_conn, user_id) == "siliconflow:picture"

    # 清除生图缓存后不影响重新写入的聊天缓存
    assert router_state.save_preferred(mysql_conn, mysql_config, user_id, "zhipu:glm-4-flash")
    assert router_state.clear_image_preferred(mysql_conn, mysql_config, user_id) is True
    assert router_state.load_image_preferred(mysql_conn, user_id) is None
    assert router_state.load_preferred(mysql_conn, user_id) == "zhipu:glm-4-flash"


def test_load_image_preferred_degrades_on_error() -> None:
    class BrokenConn:
        def cursor(self):
            raise RuntimeError("db down")

    assert router_state.load_image_preferred(BrokenConn(), 1) is None  # type: ignore[arg-type]


def test_get_router_restores_chat_and_image_caches_separately(mysql_conn, mysql_config) -> None:
    """AppContext 重建路由器时分别恢复聊天 / 生图成功缓存，失效时只清对应缓存。"""
    from ai_model_assistant import auth, provider_configs
    from ai_model_assistant.server import AppContext

    user = auth.register_user(mysql_conn, "cache_user", "secret123")
    actor = {"id": user["id"]}
    provider_configs.upsert_config(
        mysql_conn, "zhipu", actor, {"api_key": "k1", "models": "glm-4-flash"}
    )
    provider_configs.upsert_config(
        mysql_conn, "groq", actor, {"api_key": "k2", "models": "llama-free"}
    )
    router_state.save_preferred(mysql_conn, mysql_config, user["id"], "zhipu:glm-4-flash")
    router_state.save_image_preferred(
        mysql_conn, mysql_config, user["id"], "groq:llama-free"
    )

    app = AppContext(db_config=mysql_config)
    router = app.get_router(mysql_conn, user["id"])
    assert router.preferred_key == "zhipu:glm-4-flash"
    assert router.image_preferred_key == "groq:llama-free"

    # 聊天缓存对应的模型失效时，只清聊天缓存，生图缓存保留
    router_state.save_preferred(mysql_conn, mysql_config, user["id"], "missing:model")
    reloaded = AppContext(db_config=mysql_config).reload_router(mysql_conn, user["id"])
    assert reloaded.preferred_key is None
    assert reloaded.image_preferred_key == "groq:llama-free"
    assert router_state.load_preferred(mysql_conn, user["id"]) is None
    assert router_state.load_image_preferred(mysql_conn, user["id"]) == "groq:llama-free"
