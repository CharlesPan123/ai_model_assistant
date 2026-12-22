import io
import json
from unittest.mock import patch

from ai_model_assistant.model_router import ModelRouter
from ai_model_assistant.providers.openai_compat import OpenAICompatibleProvider
from ai_model_assistant.providers.registry import ModelCandidate


def test_output_limit_forwarded_through_router():
    candidate = ModelCandidate(provider="test", provider_name="Test", model="model", base_url="https://example.test/v1", api_key="key")
    captured = []
    def fake_open(request, timeout):
        captured.append(json.loads(request.data))
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode())
    router = ModelRouter([candidate])
    with patch("urllib.request.urlopen", fake_open):
        assert router.route([{"role": "user", "content": "hello"}], options={"max_tokens": 512}).content == "ok"
    assert captured[0]["max_tokens"] == 512
    assert captured[0]["stream"] is False


def test_no_default_limit_and_modern_limit():
    payloads = []
    def fake_open(request, timeout):
        payloads.append(json.loads(request.data))
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
    provider = OpenAICompatibleProvider(base_url="https://example.test/v1", api_key="key", model="model")
    with patch("urllib.request.urlopen", fake_open):
        provider.complete([{"role": "user", "content": "hello"}])
        provider.complete_with_options([{"role": "user", "content": "hello"}], {"max_completion_tokens": 200})
    assert "max_tokens" not in payloads[0] and "max_completion_tokens" not in payloads[0]
    assert payloads[1]["max_completion_tokens"] == 200
