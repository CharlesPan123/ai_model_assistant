import io
import json
from unittest.mock import patch

import pytest

from ai_model_assistant.providers.image import ImageProvider, image_prompt
from ai_model_assistant.providers.base import ProviderError
from ai_model_assistant.providers.registry import build_candidates_from_configs
from ai_model_assistant.model_router import ModelRouter, AllModelsExhaustedError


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


def test_router_reports_image_candidates():
    chat_only = build_candidates_from_configs({"siliconflow": {"api_key": "key", "models": "chat"}})
    assert ModelRouter(chat_only).has_image_candidates() is False
    with_image = build_candidates_from_configs(
        {"siliconflow": {"api_key": "key", "models": "chat,image:picture"}}
    )
    assert ModelRouter(with_image).has_image_candidates() is True


def test_candidates_separate_image_from_chat():
    candidates = build_candidates_from_configs({"siliconflow": {"api_key": "key", "models": "chat,image:picture#付费"}})
    assert [(c.model, c.capability) for c in candidates] == [("chat", "chat"), ("picture", "image")]
    router = ModelRouter(candidates)
    assert [c["id"] for c in router.list_models()] == ["chat"]


def test_image_response_and_payload():
    class Response(io.BytesIO):
        pass
    def open_request(request, timeout):
        assert request.full_url == "https://example.test/v1/images/generations"
        assert json.loads(request.data)["prompt"] == "画一只猫"
        return Response(b'{"data":[{"url":"https://example.test/cat.png"}]}')
    provider = ImageProvider(base_url="https://example.test/v1", api_key="key", model="image-model")
    with patch("urllib.request.urlopen", open_request):
        assert "![生成的图片](https://example.test/cat.png)" in provider.complete([{"role": "user", "content": "画一只猫"}]).content


def test_base64_only_rejected():
    provider = ImageProvider(base_url="https://example.test/v1", api_key="key", model="m")
    with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"data":[{"b64_json":"abc"}]}')):
        with pytest.raises(ProviderError, match="Base64"):
            provider.complete([{"role": "user", "content": "画一只猫"}])


def test_missing_image_model():
    with pytest.raises(AllModelsExhaustedError, match="尚未配置生图模型"):
        ModelRouter([]).route_image([{"role": "user", "content": "画一只猫"}])


def test_image_failover():
    import urllib.error
    candidates = build_candidates_from_configs({"siliconflow": {"api_key": "key", "models": "image:first,image:second"}})
    calls = []
    def open_request(request, timeout):
        model = json.loads(request.data)["model"]
        calls.append(model)
        if model == "first":
            raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, io.BytesIO(b"not found"))
        return io.BytesIO(b'{"data":[{"url":"https://example.test/cat.png"}]}')
    with patch("urllib.request.urlopen", open_request):
        result = ModelRouter(candidates).route_image([{"role": "user", "content": "画一只猫"}])
    assert calls == ["first", "second"]
    assert result.model == "second"
    assert result.failover_count == 1
