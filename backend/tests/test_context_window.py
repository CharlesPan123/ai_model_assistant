from ai_model_assistant.context_window import (
    BUILTIN_META,
    ModelCatalog,
    ModelMeta,
    estimate_content_tokens,
    estimate_messages_tokens,
    estimate_required_tokens,
    estimate_text_tokens,
    fit_window,
    normalize_model_name,
)
from ai_model_assistant.config import DatabaseConfig


def test_token_estimates_are_conservative_and_support_multimodal_parts() -> None:
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("abcd") == 2  # ceil(4 / 3.5)
    assert estimate_text_tokens("你好") == 2
    assert estimate_text_tokens("a你b") == 2  # 中文 1 + 两个英文 ceil(2/3.5)=1
    assert estimate_text_tokens("你" * 10) == 10

    assert estimate_content_tokens("hello") == 2
    assert estimate_content_tokens(
        [
            {"type": "text", "text": "你好"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,xxx"}},
            {"type": "text", "text": "abcd"},
        ]
    ) == 2 + 1000 + 2
    assert estimate_content_tokens(None) == 0
    assert estimate_content_tokens(12345) == estimate_text_tokens("12345")

    messages = [{"role": "system", "content": "a"}, {"role": "user", "content": "b"}]
    assert estimate_messages_tokens(messages) == 3 + 4 + 1 + 4 + 1


def test_required_tokens_applies_safety_factor_and_output_reserve() -> None:
    messages = [{"role": "user", "content": "hi"}]
    # 估算 3 + 4 + 1 = 8；int(8 * 1.15) = 9；9 + 200 = 209
    assert estimate_required_tokens(messages, {"max_tokens": 200}, 1000) == 209
    # 默认输出预留 1024 但不超过窗口 1/4 的下限 256（window=1000 时 250 被抬到 256）
    assert estimate_required_tokens(messages, {}, 1000) == 9 + 256
    assert estimate_required_tokens(messages, {"max_tokens": 999999}, 10000) == 9 + 2500
    assert estimate_required_tokens(messages, {"max_tokens": 512}, 100000) == 9 + 512


def test_fit_window_returns_ok_unknown_or_overflow() -> None:
    messages = [{"role": "user", "content": "hello"}]
    assert fit_window(messages, {"max_tokens": 100}, None) == "unknown"
    assert fit_window(messages, {"max_tokens": 100}, ModelMeta(None, None)) == "unknown"
    assert fit_window(messages, {"max_tokens": 100}, ModelMeta(1000, 100)) == "ok"
    assert fit_window(messages, {"max_tokens": 100}, ModelMeta(100, 100)) == "overflow"
    # 安全系数可把临界请求判为 overflow
    borderline = estimate_messages_tokens(messages)
    window = borderline + 100
    assert fit_window(messages, {"max_tokens": 100}, ModelMeta(window, 100), safety_factor=1.0) == "ok"
    assert (
        fit_window(messages, {"max_tokens": 100}, ModelMeta(window, 100), safety_factor=1.2)
        == "overflow"
    )


def test_normalize_model_name_and_builtin_catalog_lookup() -> None:
    assert normalize_model_name("openai/gpt-4o-mini") == "gpt-4o-mini"
    assert normalize_model_name("Qwen/Qwen3-8B:free") == "qwen3-8b"
    assert normalize_model_name("  ") == ""
    assert "glm-4-flash" in BUILTIN_META

    catalog = ModelCatalog(db_config=None)
    assert catalog.meta("zhipu", "glm-4-flash") == ModelMeta(128_000, 16_384, "builtin")
    assert catalog.meta("openrouter", "meta-llama/llama-3.3-70b-instruct:free").context_window == 131_072
    assert catalog.meta("nobody", "unknown-model") is None


def test_catalog_rows_override_by_exact_and_wildcard_then_builtin() -> None:
    catalog = ModelCatalog(db_config=None)
    catalog.update_from_rows(
        [
            {"provider": "zhipu", "model": "glm-4-flash", "context_window": 4096, "max_output_tokens": 512, "source": "manual"},
            {"provider": "*", "model": "Acme/New-Model:free", "context_window": 32000, "source": "models.dev"},
            {"provider": "bad", "model": "zero", "context_window": 0, "source": "manual"},
            {"provider": "", "model": "ignored", "context_window": 1000},
        ]
    )
    exact = catalog.meta("zhipu", "glm-4-flash")
    assert exact is not None and exact.context_window == 4096 and exact.source == "manual"
    wildcard = catalog.meta("anything", "acme/new-model:free")
    assert wildcard is not None and wildcard.context_window == 32000
    assert catalog.meta("anything", "NEW-MODEL") == wildcard
    # 其他 provider 的精确行不影响内置回退
    assert catalog.meta("other", "glm-4-flash").context_window == 128_000
    assert catalog.meta("bad", "zero") is None


class FakeCursor:
    def __init__(self, rows: list[dict], log: list[str]) -> None:
        self.rows = rows
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)

    def fetchall(self):
        return list(self.rows)


class FakeConn:
    def __init__(self, rows: list[dict], log: list[str]) -> None:
        self.rows = rows
        self.log = log

    def cursor(self):
        return FakeCursor(self.rows, self.log)


def test_catalog_ensure_loaded_respects_ttl_and_failure_degrades() -> None:
    now = [1000.0]
    log: list[str] = []
    cfg = DatabaseConfig(host="127.0.0.1", port=3306, user="u", password="p", database="d")
    catalog = ModelCatalog(cfg, clock=lambda: now[0], ttl_seconds=100.0)
    conn = FakeConn(
        [{"provider": "acme", "model": "m1", "context_window": 8192, "max_output_tokens": 1024, "source": "manual"}],
        log,
    )
    catalog.ensure_loaded(conn)
    assert catalog.meta("acme", "m1").context_window == 8192
    assert len(log) == 1
    catalog.ensure_loaded(conn)
    assert len(log) == 1
    now[0] += 101
    catalog.ensure_loaded(conn)
    assert len(log) == 2

    class BrokenConn:
        def cursor(self):
            raise RuntimeError("db down")

    now[0] += 101
    catalog.ensure_loaded(BrokenConn())  # type: ignore[arg-type]
    # 失败保留旧值，并在 60 秒内不重复查库
    assert catalog.meta("acme", "m1").context_window == 8192
    catalog.ensure_loaded(BrokenConn())  # type: ignore[arg-type]
    assert len(log) == 2
