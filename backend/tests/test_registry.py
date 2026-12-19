from datetime import datetime, timedelta, timezone

import pytest

from ai_model_assistant.providers.registry import (
    PROVIDER_DEFS,
    build_candidates_from_configs,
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
    assert [model for model, _ in specs] == ["glm-4-flash", "glm-4-air"]
    assert specs[0][1] == datetime(2026, 6, 1, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert specs[1][1] == provider_until

    default_specs = parse_model_specs(None, defaults=("m1", "m2"), provider_free_until=None)
    assert default_specs == [("m1", None), ("m2", None)]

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
