import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ai_model_assistant.providers.registry import (
    PROVIDER_DEFS,
    ModelFetchError,
    build_candidates_from_configs,
    fetch_models,
    get_provider_def,
    parse_free_until,
    parse_model_specs,
)


def test_provider_defs_cover_builtin_providers() -> None:
    assert [d.id for d in PROVIDER_DEFS] == [
        "zhipu",
        "deepseek",
        "siliconflow",
        "dashscope",
        "groq",
        "openrouter",
        "gemini",
        "nvidia",
        "modelscope",
        "spark",
        "qianfan",
        "cloudflare",
        "sambanova",
        "kilo",
        "cohere",
        "requesty",
        "typhoon",
        "moark",
        "gonka",
        "meganova",
        "sealion",
        "sensenova",
        "volcengine",
        "tencent_tokenhub",
    ]
    assert get_provider_def("ZHIPU").name == "智谱 BigModel"
    assert get_provider_def("NVIDIA").name == "NVIDIA NIM"
    assert get_provider_def("cloudflare").default_models == (
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    )
    assert "account_id" in get_provider_def("cloudflare").note
    assert get_provider_def("qianfan").note
    assert get_provider_def("volcengine").note
    assert "2026-12-31" in get_provider_def("tencent_tokenhub").note
    assert all(d.website.startswith("https://") for d in PROVIDER_DEFS)
    assert get_provider_def("zhipu").website == "https://open.bigmodel.cn/"
    assert get_provider_def("unknown") is None


def test_parse_free_until_handles_iso_formats() -> None:
    assert parse_free_until(None) is None
    assert parse_free_until("  ") is None

    expected = datetime(2026, 12, 31, 15, 59, 59, tzinfo=timezone.utc).timestamp()
    assert parse_free_until("2026-12-31T23:59:59+08:00") == expected
    assert parse_free_until("2026-12-31T15:59:59Z") == expected

    with pytest.raises(ValueError):
        parse_free_until("not-a-date")


def test_parse_model_specs_supports_per_model_free_until() -> None:
    provider_until = 1_800_000_000.0
    specs = parse_model_specs(
        "glm-4-flash@2026-06-01T00:00:00+08:00, glm-4-air,",
        defaults=("ignored",),
        provider_free_until=provider_until,
    )
    assert [spec[0] for spec in specs] == ["glm-4-flash", "glm-4-air"]
    assert specs[0][1] == datetime(2026, 6, 1, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert specs[1][1] == provider_until
    assert all(spec[2] is None for spec in specs)

    default_specs = parse_model_specs(None, defaults=("m1", "m2"), provider_free_until=None)
    assert default_specs == [("m1", None, None), ("m2", None, None)]

    with pytest.raises(ValueError):
        parse_model_specs("glm-4-flash@bad-date", defaults=("m1",))


def test_build_candidates_from_configs_respects_priority_and_skips_unconfigured() -> None:
    configs = {
        "zhipu": {
            "api_key": "zk",
            "models": "glm-4-flash,glm-4-air@2026-01-01T00:00:00+00:00",
            "free_until": "",
            "base_url": "",
            "enabled": True,
            "priority": 30,
        },
        "groq": {
            "api_key": "gk",
            "models": "",
            "free_until": "",
            "base_url": "https://proxy.example.com/v1/",
            "enabled": True,
            "priority": 10,
        },
        "deepseek": {"api_key": "", "models": "", "enabled": True, "priority": 1},
        "gemini": {"api_key": "google-key", "models": "", "enabled": False, "priority": 0},
    }
    candidates = build_candidates_from_configs(configs)

    assert [(c.provider, c.model) for c in candidates] == [
        ("groq", "llama-3.3-70b-versatile"),
        ("zhipu", "glm-4-flash"),
        ("zhipu", "glm-4-air"),
    ]
    assert candidates[0].provider_name == "Groq"
    assert candidates[0].base_url == "https://proxy.example.com/v1"
    assert candidates[0].api_key == "gk"
    assert candidates[0].free_until is None
    # 第二个模型单独设置了免费截止时间，第一个未设置
    assert candidates[1].free_until is None
    assert candidates[2].free_until == datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()


def test_build_candidates_same_priority_uses_default_provider_order() -> None:
    configs = {
        "gemini": {"api_key": "k", "models": "", "priority": 5},
        "zhipu": {"api_key": "k", "models": "", "priority": 5},
    }
    candidates = build_candidates_from_configs(configs)
    assert [c.provider for c in candidates] == ["zhipu", "gemini"]


def test_build_candidates_empty_when_nothing_configured() -> None:
    assert build_candidates_from_configs({}) == []


# ---------- 自动拉取模型列表（fetch_models） ----------


def _fake_fetcher(body: str, calls: list | None = None):
    """模拟 HTTP GET，返回响应体；同时记录调用参数供断言。"""

    def fetcher(url: str, api_key: str, timeout: float) -> str:
        if calls is not None:
            calls.append({"url": url, "api_key": api_key, "timeout": timeout})
        return body

    return fetcher


def test_fetch_models_parses_ids_dedups_and_marks_pending() -> None:
    """普通厂商：解析 data[].id、去重、保持顺序，计费类型标记为待确认。"""
    body = json.dumps(
        {
            "data": [
                {"id": "glm-4-flash"},
                {"id": "glm-4-air"},
                {"id": "glm-4-flash"},  # 重复，应去掉
                {"id": "  "},  # 空白，应忽略
                {"name": "no-id"},  # 无 id，应忽略
            ]
        }
    )
    items = fetch_models(
        "https://open.bigmodel.cn/api/paas/v4/",
        "zk",
        "zhipu",
        fetcher=_fake_fetcher(body),
    )
    assert [item["id"] for item in items] == ["glm-4-flash", "glm-4-air"]
    assert all(item["billing_type"] is None for item in items)
    assert all(item["auto"] is False for item in items)
    assert all("待确认" in item["billing_label"] for item in items)


def test_fetch_models_builds_models_url_and_passes_auth() -> None:
    """验证 GET 地址是 {base_url}/models（去掉尾部斜杠），并带上 Bearer key。"""
    calls: list = []
    fetch_models(
        "https://api.example.com/v1/",
        "secret-key",
        "groq",
        fetcher=_fake_fetcher('{"data": [{"id": "llama"}]}', calls),
    )
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.example.com/v1/models"
    assert calls[0]["api_key"] == "secret-key"


def test_fetch_models_openrouter_auto_classifies_billing() -> None:
    """OpenRouter：pricing 为 0 标免费，其余标付费，auto=True。"""
    body = json.dumps(
        {
            "data": [
                {
                    "id": "meta-llama/llama-3.3-70b-instruct:free",
                    "pricing": {"prompt": "0", "completion": "0"},
                },
                {
                    "id": "openai/gpt-4o",
                    "pricing": {"prompt": "0.0000025", "completion": "0.00001"},
                },
                {"id": "some/model-no-pricing"},  # 无 pricing → 保守标付费
            ]
        }
    )
    items = fetch_models(
        "https://openrouter.ai/api/v1",
        "ork",
        "openrouter",
        fetcher=_fake_fetcher(body),
    )
    assert items[0]["billing_type"] == "free"
    assert items[0]["auto"] is True
    assert items[0]["billing_label"] == "免费模型"
    assert items[1]["billing_type"] == "paid"
    assert items[1]["auto"] is True
    assert items[2]["billing_type"] == "paid"


@pytest.mark.parametrize(
    "provider",
    ["openrouter", "kilo", "gonka", "sambanova", "meganova"],
)
def test_fetch_models_pricing_object_providers_auto_classify(provider: str) -> None:
    """同构厂商（pricing.prompt/completion 字符串）：0 标免费、非 0 标付费、-1 动态路由标付费。"""
    body = json.dumps(
        {
            "data": [
                {"id": "free-model", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "manta:free", "pricing": {"prompt": "0.0000", "completion": "0.0000"}},
                {"id": "paid-model", "pricing": {"prompt": "0.0000028", "completion": "0.0000088"}},
                {"id": "dynamic-router", "pricing": {"prompt": "-1", "completion": "-1"}},
                {"id": "no-pricing"},
            ]
        }
    )
    items = fetch_models(
        "https://api.example.com/v1", "k", provider, fetcher=_fake_fetcher(body)
    )
    assert [item["billing_type"] for item in items] == [
        "free",
        "free",
        "paid",
        "paid",
        "paid",
    ]
    assert all(item["auto"] is True for item in items)
    assert all(item["billing_type"] in ("free", "paid") for item in items)


def test_fetch_models_requesty_auto_classify() -> None:
    """Requesty：顶层 input_price/output_price 为数字，两者皆 0 才免费。"""
    body = json.dumps(
        {
            "data": [
                {"id": "nvidia/nemotron-free", "input_price": 0, "output_price": 0},
                {
                    "id": "vertex/gemini",
                    "input_price": 1.5e-06,
                    "output_price": 7.5e-06,
                    "pricing": [{"input_price": 1.5e-06, "output_price": 7.5e-06}],
                },
                {"id": "zero-input-only", "input_price": 0, "output_price": 0.00001},
                {"id": "no-price"},
            ]
        }
    )
    items = fetch_models(
        "https://router.requesty.ai/v1", "k", "requesty", fetcher=_fake_fetcher(body)
    )
    assert [item["billing_type"] for item in items] == ["free", "paid", "paid", "paid"]
    assert all(item["auto"] is True for item in items)


def test_fetch_models_auto_classify_is_conservative() -> None:
    """未知字段、非数字价格、缺失字段一律保守标付费，绝不误标免费导致扣费。"""
    body = json.dumps(
        {
            "data": [
                {"id": "bad-price", "pricing": {"prompt": "abc", "completion": "0"}},
                {"id": "partial", "pricing": {"prompt": "0"}},
                {"id": "null-price", "pricing": {"prompt": None, "completion": "0"}},
            ]
        }
    )
    items = fetch_models(
        "https://api.example.com/v1", "k", "openrouter", fetcher=_fake_fetcher(body)
    )
    assert all(item["billing_type"] == "paid" for item in items)


def test_fetch_models_generic_pricing_fields_any_provider() -> None:
    """非白名单网关：只要返回常见的价格字段对，也按价格标记免费/付费。"""
    body = json.dumps(
        {
            "data": [
                {"id": "free-a", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "paid-a", "pricing": {"prompt": "0.001", "completion": "0.002"}},
                {"id": "free-b", "input_price": 0, "output_price": 0},
                {"id": "paid-b", "input_price": 1e-6, "output_price": 2e-6},
                {"id": "paid-c", "pricing": {"input": "0.5", "output": "0.5"}},
                {"id": "free-d", "prompt_price": "0", "completion_price": "0"},
            ]
        }
    )
    items = fetch_models(
        "https://gateway.example.com/v1", "k", "custom_gateway", fetcher=_fake_fetcher(body)
    )
    assert [item["billing_type"] for item in items] == [
        "free", "paid", "free", "paid", "paid", "free"
    ]
    assert all(item["auto"] is True for item in items)


def test_fetch_models_explicit_billing_type_recognizes_credit() -> None:
    """显式计费字段是唯一能识别「积分」档的途径，且优先级高于价格字段。"""
    body = json.dumps(
        {
            "data": [
                {"id": "credit-a", "billing_type": "credit"},
                {"id": "credit-b", "billing": "积分"},
                {"id": "free-c", "billing_type": "free"},
                # 显式 credit 优先于价格为 0 的字段
                {"id": "credit-d", "billing_type": "credit", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "unknown", "billing_type": "某种未知计费"},
            ]
        }
    )
    items = fetch_models(
        "https://api.example.com/v1", "k", "custom_gateway", fetcher=_fake_fetcher(body)
    )
    assert [item["billing_type"] for item in items] == [
        "credit", "credit", "free", "credit", None
    ]
    assert items[4]["auto"] is False


def test_fetch_models_no_price_keeps_conservative_contract() -> None:
    """完全无价格字段时保持既有契约：非白名单待确认、白名单保守付费。"""
    body = json.dumps({"data": [{"id": "no-price"}]})
    pending = fetch_models("https://a/v1", "k", "custom_gateway", fetcher=_fake_fetcher(body))
    assert pending[0]["billing_type"] is None
    assert pending[0]["auto"] is False
    white = fetch_models("https://a/v1", "k", "openrouter", fetcher=_fake_fetcher(body))
    assert white[0]["billing_type"] == "paid"


def test_fetch_models_generic_bad_price_is_paid() -> None:
    """价格字段存在但值非法或为负数（动态路由）时按付费，绝不误标免费导致扣费。"""
    body = json.dumps(
        {
            "data": [
                {"id": "bad", "pricing": {"prompt": "abc", "completion": "0"}},
                {"id": "dynamic", "pricing": {"prompt": "-1", "completion": "-1"}},
            ]
        }
    )
    items = fetch_models("https://a/v1", "k", "custom_gateway", fetcher=_fake_fetcher(body))
    assert [item["billing_type"] for item in items] == ["paid", "paid"]
    assert all(item["auto"] is True for item in items)


def test_fetch_models_rejects_invalid_url() -> None:
    """非 http(s) 地址拒绝，防止误用 file:// 等协议。"""
    with pytest.raises(ModelFetchError, match="http"):
        fetch_models("ftp://example.com", "k", fetcher=_fake_fetcher("{}"))


def test_fetch_models_rejects_empty_key() -> None:
    with pytest.raises(ModelFetchError, match="API Key"):
        fetch_models("https://api.example.com/v1", "  ", fetcher=_fake_fetcher("{}"))


def test_fetch_models_wraps_fetch_error() -> None:
    """底层请求失败时包装成 ModelFetchError，不泄漏原始异常类型。"""

    def boom(url: str, api_key: str, timeout: float) -> str:
        raise OSError("connection refused")

    with pytest.raises(ModelFetchError, match="connection refused"):
        fetch_models("https://api.example.com/v1", "k", fetcher=boom)


def test_fetch_models_rejects_bad_json() -> None:
    with pytest.raises(ModelFetchError, match="JSON"):
        fetch_models("https://api.example.com/v1", "k", fetcher=_fake_fetcher("not json"))


def test_fetch_models_rejects_non_list_data() -> None:
    with pytest.raises(ModelFetchError, match="data"):
        fetch_models("https://api.example.com/v1", "k", fetcher=_fake_fetcher('{"data": {}}'))


def test_fetch_models_accepts_empty_data() -> None:
    assert fetch_models("https://api.example.com/v1", "k", fetcher=_fake_fetcher('{"data": []}')) == []


def test_fetch_models_falls_back_to_default_models_when_models_unsupported() -> None:
    """厂商未实现 /models（讯飞星火即如此）时回退内置默认模型，并明确标记来源与默认计费。"""

    def unsupported(url: str, api_key: str, timeout: float) -> str:
        raise ModelFetchError("厂商接口返回 HTTP 404", status=404)

    items = fetch_models(
        "https://spark-api-open.xf-yun.com/v1", "k", "spark", fetcher=unsupported
    )
    assert [item["id"] for item in items] == ["lite"]
    assert items[0]["fallback"] is True
    assert items[0]["fallback_reason"] == "HTTP 404"
    assert items[0]["billing_type"] == "free"
    assert items[0]["auto"] is False


def test_fetch_models_no_fallback_for_auth_error_or_unknown_provider() -> None:
    """鉴权失败（401）与未知厂商不能回退默认模型，避免掩盖密钥错误。"""

    def auth_error(url: str, api_key: str, timeout: float) -> str:
        raise ModelFetchError("厂商接口返回 HTTP 401：invalid key", status=401)

    with pytest.raises(ModelFetchError, match="HTTP 401"):
        fetch_models("https://spark-api-open.xf-yun.com/v1", "k", "spark", fetcher=auth_error)

    def unsupported(url: str, api_key: str, timeout: float) -> str:
        raise ModelFetchError("厂商接口返回 HTTP 404", status=404)

    with pytest.raises(ModelFetchError, match="HTTP 404"):
        fetch_models("https://example.com/v1", "k", "custom_gateway", fetcher=unsupported)


def test_fetch_models_rejects_placeholder_base_url() -> None:
    with pytest.raises(ModelFetchError, match="占位符"):
        fetch_models(
            "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
            "k",
            "cloudflare",
        )


def test_fetch_models_upstream_error_includes_status_and_message() -> None:
    """默认抓取器保留 HTTP 状态码并附带上游错误信息，便于前端直接展示原因。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"error": {"message": "apikey not found"}}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(ModelFetchError) as caught:
            fetch_models(
                f"http://127.0.0.1:{httpd.server_address[1]}/v1",
                "k",
                "spark",
                timeout=5,
            )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert caught.value.status == 401
    assert "HTTP 401" in str(caught.value)
    assert "apikey not found" in str(caught.value)
