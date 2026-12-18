"""模型提供方：抽象接口与 OpenAI 兼容实现。"""

from .base import ChatMessage, ChatResult, Provider, ProviderError
from .openai_compat import OpenAICompatibleProvider, classify_http_error

__all__ = [
    "ChatMessage",
    "ChatResult",
    "OpenAICompatibleProvider",
    "Provider",
    "ProviderError",
    "classify_http_error",
    "create_provider",
]


def create_provider(name: str, *, base_url: str, api_key: str, model: str) -> Provider:
    """根据名称创建 Provider；后续可在此注册更多模型厂商。"""
    normalized = name.strip().lower()
    if normalized in {"openai", "openai-compatible", "openai_compat", "compatible"}:
        return OpenAICompatibleProvider(base_url=base_url, api_key=api_key, model=model)
    raise ProviderError(f"不支持的模型提供方：{name}（当前可用：openai-compatible）", kind="bad_request")
