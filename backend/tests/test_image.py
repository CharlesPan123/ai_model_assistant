import io
import json
from unittest.mock import patch

import pytest

from ai_model_assistant.candidate_health import HealthStore
from ai_model_assistant.model_router import (
    AllModelsExhaustedError,
    ModelRouter,
    image_health_key,
)
from ai_model_assistant.providers.base import ChatResult, Provider, ProviderError
from ai_model_assistant.providers.image import ImageProvider, image_prompt
from ai_model_assistant.providers.registry import build_candidates_from_configs


def test_image_intent():
    assert image_prompt([{"role": "user", "content": "生成一张猫的图片"}])
    assert image_prompt([{"role": "user", "content": "画一只猫"}])
    assert image_prompt([{"role": "user", "content": "生成一张图"}])
    assert image_prompt([{"role": "user", "content": "绘制一幅插画"}])
    assert image_prompt([{"role": "user", "content": "设计一个封面"}])
    assert image_prompt([{"role": "user", "content": "generate an image of a cat"}])
    assert image_prompt([{"role": "user", "content": "create a picture"}])
    assert not image_prompt([{"role": "user", "content": "帮我写一段生图提示词"}])
    assert not image_prompt([{"role": "user", "content": "如何生成图片"}])
    assert not image_prompt([{"role": "user", "content": "生成流程图"}])
    assert not image_prompt([{"role": "user", "content": "生成架构图"}])
    assert not image_prompt([{"role": "user", "content": "生成思维导图"}])
    assert not image_prompt([{"role": "user", "content": "生成图片描述"}])
    assert not image_prompt([{"role": "user", "content": "生成图片说明"}])
    assert not image_prompt([{"role": "user", "content": "设计一个封面文案"}])
    assert not image_prompt([{"role": "user", "content": "画一张流程图"}])
    assert not image_prompt([{"role": "user", "content": "制作一个表格"}])
    assert not image_prompt([{"role": "user", "content": "画重点"}])
    assert not image_prompt([{"role": "user", "content": "画一个类图"}])
    assert not image_prompt([{"role": "user", "content": "画一个 UML 用例图"}])
    assert not image_prompt([{"role": "user", "content": "画一个时序图"}])
    # 排除词只针对「画重点 / 划重点」，正文里出现「重点」不影响生图判断
    assert image_prompt([{"role": "user", "content": "生成一张图片，重点是猫"}])


def test_image_intent_variants():
    """扩充常见中英文生图变体，减少"调用方只发 /v1"时的漏判。"""
    for text in (
        "来一张猫的图",
        "draw a cat",
        "make me a cat picture",
        "paint a landscape",
        "render an image of a dog",
        "sketch a flower",
    ):
        assert image_prompt([{"role": "user", "content": text}]), text
    # 图表/教程类仍须排除，避免误判
    for text in (
        "draw a flowchart",
        "how to draw a cat",
        "画一张流程图",
        "generate a pie chart",
    ):
        assert not image_prompt([{"role": "user", "content": text}]), text


def test_image_prompt_accepts_multimodal_content_without_crash():
    """多模态（含图片）消息走视觉聊天，不能被当成生图意图而崩溃或误判。"""
    vision = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这张图里画的是什么"},
                {"type": "image_url", "image_url": {"url": "https://example.test/cat.png"}},
            ],
        }
    ]
    assert image_prompt(vision) is None
    # 纯文本分段数组仍按原逻辑判定生图意图
    gen = [{"role": "user", "content": [{"type": "text", "text": "画一只猫"}]}]
    assert image_prompt(gen) == "画一只猫"


def test_image_prefix_is_legacy_compat_only():
    """生图能力由厂商决定：普通模型就是候选，旧的 image: 前缀仅做兼容剥离。"""
    candidates = build_candidates_from_configs(
        {"siliconflow": {"api_key": "key", "models": "chat,image:picture#付费"}}
    )
    assert [c.model for c in candidates] == ["chat", "picture"]
    router = ModelRouter(candidates)
    assert [m["id"] for m in router.list_models()] == ["chat", "picture"]


def test_image_response_and_payload():
    class Response(io.BytesIO):
        pass

    def open_request(request, timeout):
        assert request.full_url == "https://example.test/v1/images/generations"
        assert json.loads(request.data)["prompt"] == "画一只猫"
        return Response(b'{"data":[{"url":"https://example.test/cat.png"}]}')

    provider = ImageProvider(base_url="https://example.test/v1", api_key="key", model="image-model")
    with patch("urllib.request.urlopen", open_request):
        result = provider.complete([{"role": "user", "content": "画一只猫"}])
    assert "![生成的图片](https://example.test/cat.png)" in result.content


def test_base64_only_rejected_as_unsupported():
    provider = ImageProvider(base_url="https://example.test/v1", api_key="key", model="m")
    with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"data":[{"b64_json":"abc"}]}')):
        with pytest.raises(ProviderError, match="Base64") as excinfo:
            provider.complete([{"role": "user", "content": "画一只猫"}])
    assert excinfo.value.kind == "unsupported"


def test_http_error_unsupported_mapping():
    import urllib.error

    provider = ImageProvider(base_url="https://example.test/v1", api_key="key", model="chat-model")

    def raise_404(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 404, "not found", {}, io.BytesIO(b'{"error":"model not found"}')
        )

    with patch("urllib.request.urlopen", raise_404):
        with pytest.raises(ProviderError) as excinfo:
            provider.complete([{"role": "user", "content": "画一只猫"}])
    assert excinfo.value.kind == "unsupported"
    assert excinfo.value.status == 404


def test_missing_image_model():
    with pytest.raises(AllModelsExhaustedError, match="尚未配置任何可用的模型渠道"):
        ModelRouter([]).route_image([{"role": "user", "content": "画一只猫"}])


def test_image_failover():
    import urllib.error

    candidates = build_candidates_from_configs(
        {"siliconflow": {"api_key": "key", "models": "first,second"}}
    )
    calls = []

    def open_request(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == "first":
            raise urllib.error.HTTPError(
                request.full_url, 404, "missing", {}, io.BytesIO(b"model not found")
            )
        return io.BytesIO(b'{"data":[{"url":"https://example.test/cat.png"}]}')

    with patch("urllib.request.urlopen", open_request):
        result = ModelRouter(candidates).route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["first", "second"]
    assert result.model == "second"
    assert result.failover_count == 1
    assert [a["status"] for a in result.attempts] == ["error", "success"]
    assert result.attempts[0]["error_kind"] == "image_unsupported"


class FakeImageProvider(Provider):
    """按脚本返回结果的生图假 provider；记录每次被尝试的模型。"""

    def __init__(self, candidate, scripts, calls):
        super().__init__(
            base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model
        )
        self.candidate = candidate
        self.scripts = scripts
        self.calls = calls

    def complete(self, messages):
        self.calls.append(self.candidate.model)
        outcome = self.scripts.get(self.candidate.model, "ok")
        if isinstance(outcome, Exception):
            raise outcome
        return ChatResult(
            content=f"![生成的图片](https://example.test/{self.candidate.model}.png)",
            model=self.candidate.model,
        )


def make_image_router(models: str, scripts: dict, *, clock=None, health=None, user_id=7):
    candidates = build_candidates_from_configs(
        {"siliconflow": {"api_key": "key", "models": models}}
    )
    calls: list[str] = []

    def factory(candidate):
        return FakeImageProvider(candidate, scripts, calls)

    router = ModelRouter(candidates, image_provider_factory=factory, clock=clock or (lambda: 1000.0))
    if health is not None:
        router.attach_runtime(user_id=user_id, health=health)
    return router, calls


def test_image_switches_on_any_failure_even_non_failover_kinds():
    """模型生成不了就换下一个：即使是请求类错误（不会让聊天切换）也继续尝试。"""
    scripts = {
        "a": ProviderError("内容被审核拦截", status=400, kind="content_filter"),
        "b": ProviderError("参数不被该模型支持", status=400, kind="invalid_request"),
    }
    router, calls = make_image_router("a,b,c", scripts)
    result = router.route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["a", "b", "c"]
    assert result.model == "c"
    assert [a["status"] for a in result.attempts] == ["error", "error", "success"]


def test_image_prefers_last_successful_model():
    scripts = {"a": ProviderError("该模型不支持生图", status=404, kind="unsupported")}
    router, calls = make_image_router("a,b", scripts)

    first = router.route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["a", "b"]
    assert first.model == "b"
    assert router.image_preferred_key == "siliconflow:b"

    calls.clear()
    second = router.route_image([{"role": "user", "content": "画一只狗"}])
    assert calls == ["b"]
    assert second.model == "b"


def test_image_cache_is_separate_and_switches_when_cached_model_unavailable():
    """聊天 / 生图缓存互不干扰；生图缓存模型不可用时清缓存并切换下一个模型。"""
    scripts: dict[str, object] = {}
    router, calls = make_image_router("a,b,c", scripts)
    router.set_preferred_key("siliconflow:c")
    router.set_image_preferred_key("siliconflow:a")

    first = router.route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["a"]
    assert first.model == "a"
    assert router.image_preferred_key == "siliconflow:a"
    assert router.preferred_key == "siliconflow:c"

    # 缓存的生图模型不可用 → 本次自动切换并更新生图缓存，聊天缓存保持不变
    scripts["a"] = ProviderError("额度用完", status=429, kind="quota")
    calls.clear()
    second = router.route_image([{"role": "user", "content": "画一只狗"}])
    assert calls == ["a", "b"]
    assert second.model == "b"
    assert [a["error_kind"] for a in second.attempts] == ["quota", ""]
    assert router.image_preferred_key == "siliconflow:b"
    assert router.preferred_key == "siliconflow:c"

    # 失效 key 不会进入生图缓存
    router.set_image_preferred_key("siliconflow:missing")
    assert router.image_preferred_key is None


def test_image_unsupported_cools_down_only_for_image_endpoint():
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731
    health = HealthStore(db_config=None, clock=clock)
    scripts = {"a": ProviderError("该模型不支持生图", status=404, kind="unsupported")}
    router, calls = make_image_router("a,b", scripts, clock=clock, health=health)

    result = router.route_image([{"role": "user", "content": "画一只猫"}])
    assert result.model == "b"
    assert calls == ["a", "b"]
    # 仅生图健康键进入冷却；聊天健康键不受影响
    assert health.rest_until(7, image_health_key(router._candidates[0])) is not None
    assert health.describe(7, image_health_key(router._candidates[0])).rest_reason == "image_unsupported"
    assert health.rest_until(7, "siliconflow:a") is None
    # 生图路由不会污染聊天的模型状态（最近错误等）
    assert router.snapshot()["models"][0]["last_error"] == ""

    # 成功缓存清空且 b 也失败时：a 因生图冷却被跳过（不再重复试错）
    router._clear_image_preferred()
    scripts["b"] = ProviderError("上游 500", status=500, kind="server")
    calls.clear()
    with pytest.raises(AllModelsExhaustedError) as excinfo:
        router.route_image([{"role": "user", "content": "画一只猫"}])
    attempts = excinfo.value.attempts
    assert calls == ["b"]
    # 计划顺序：先执行就绪候选（b），再附加冷却跳过项（a）
    assert [(a["model"], a["status"], a["error_kind"]) for a in attempts] == [
        ("b", "error", "server"),
        ("a", "skipped", "cooldown"),
    ]
    skipped = attempts[1]
    assert "image_unsupported" in skipped["error"]
    assert skipped["rest_until"] is not None

    # 冷却到期后恢复尝试
    now[0] += 3601
    router._clear_image_preferred()
    scripts["b"] = "ok"
    scripts["a"] = "ok"
    calls.clear()
    recovered = router.route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["a"]
    assert recovered.model == "a"


def test_image_all_failed_reports_aggregated_attempts():
    scripts = {
        "a": ProviderError("该模型不支持生图", status=404, kind="unsupported"),
        "b": ProviderError("无法连接生图接口", kind="network"),
    }
    router, calls = make_image_router("a,b", scripts)
    with pytest.raises(AllModelsExhaustedError, match="所有已配置的模型均无法生成图片") as excinfo:
        router.route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["a", "b"]
    assert [(a["model"], a["status"], a["error_kind"]) for a in excinfo.value.attempts] == [
        ("a", "error", "image_unsupported"),
        ("b", "error", "network"),
    ]
