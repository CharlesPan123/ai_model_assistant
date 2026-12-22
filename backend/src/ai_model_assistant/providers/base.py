"""Provider 抽象：任何模型后端只需实现 complete(messages) -> ChatResult。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Iterator, Literal, TypedDict


class ChatMessage(TypedDict):
    role: Literal["system", "user", "assistant"]
    # 纯文本为 str；视觉请求为 OpenAI 标准分段数组（text / image_url）。
    content: object


@dataclass
class ChatResult:
    content: str
    model: str = ""
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ProviderError(RuntimeError):
    """调用模型接口失败时抛出的异常。

    kind 取值：rate_limit / quota / auth / not_found / bad_request / server /
    network / timeout / unknown，供路由层决定冷却时长与是否自动切换。
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        kind: str = "unknown",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.retry_after = retry_after


class Provider(ABC):
    def __init__(self, *, base_url: str, api_key: str, model: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    @abstractmethod
    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        """发送完整对话历史，返回助手本轮回复及用量信息。"""
        raise NotImplementedError

    def complete_with_options(self, messages: list[ChatMessage], options: dict) -> ChatResult:
        """默认保持旧提供方兼容；支持选项的提供方可覆盖。"""
        return self.complete(messages)

    def stream_with_options(
        self, messages: list[ChatMessage], options: dict
    ) -> Iterator[dict]:
        """流式调用：产出 OpenAI chat.completion.chunk 形状的 dict；默认不支持。"""
        raise ProviderError("该渠道暂不支持流式调用", kind="unsupported")

    def chat(self, messages: list[ChatMessage]) -> str:
        """兼容旧接口：只返回回复文本。"""
        return self.complete(messages).content
