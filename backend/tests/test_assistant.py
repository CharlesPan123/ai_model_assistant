from pathlib import Path

from ai_model_assistant.assistant import Assistant
from ai_model_assistant.config import Config, parse_env_file
from ai_model_assistant.providers.base import ChatMessage, ChatResult, Provider


class FakeProvider(Provider):
    def __init__(self) -> None:
        super().__init__(base_url="http://example.test", api_key="", model="fake")
        self.received: list[list[ChatMessage]] = []

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        self.received.append([dict(message) for message in messages])  # type: ignore[misc]
        return ChatResult(
            content=f"echo: {messages[-1]['content']}",
            model="fake",
            prompt_tokens=3,
            completion_tokens=2,
            total_tokens=5,
        )


def test_parse_env_file_ignores_comments_and_quotes(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nAI_MODEL="deepseek-chat"\nAI_BASE_URL=https://api.example.com/v1\n\n',
        encoding="utf-8",
    )

    values = parse_env_file(env_file)

    assert values == {
        "AI_MODEL": "deepseek-chat",
        "AI_BASE_URL": "https://api.example.com/v1",
    }


def test_parse_env_file_returns_empty_when_missing(tmp_path: Path) -> None:
    assert parse_env_file(tmp_path / "missing.env") == {}


def test_config_from_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AI_BASE_URL", "https://api.example.com/v1/")
    monkeypatch.setenv("AI_API_KEY", "test-key")
    monkeypatch.setenv("AI_MODEL", "test-model")
    monkeypatch.setenv("AI_SYSTEM_PROMPT", "你好")

    config = Config.from_env()

    assert config.base_url == "https://api.example.com/v1"
    assert config.api_key == "test-key"
    assert config.model == "test-model"
    assert config.system_prompt == "你好"


def test_assistant_keeps_history_and_respects_system_prompt() -> None:
    provider = FakeProvider()
    assistant = Assistant(provider=provider, system_prompt="你是助手")

    assert assistant.ask("你好") == "echo: 你好"
    assert assistant.ask("再见") == "echo: 再见"

    first_request = provider.received[0]
    second_request = provider.received[1]
    assert first_request[0] == {"role": "system", "content": "你是助手"}
    assert first_request[-1] == {"role": "user", "content": "你好"}
    assert second_request[1:] == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "echo: 你好"},
        {"role": "user", "content": "再见"},
    ]

    assistant.reset()
    assert assistant.messages == []
