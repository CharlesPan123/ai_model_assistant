"""对话状态管理：维护带系统提示词的上下文，并与 Provider 解耦。"""

from __future__ import annotations

from .providers.base import ChatMessage, Provider


class Assistant:
    def __init__(self, provider: Provider, system_prompt: str = "") -> None:
        self.provider = provider
        self.system_prompt = system_prompt.strip()
        self.messages: list[ChatMessage] = []

    def reset(self) -> None:
        self.messages.clear()

    def _build_messages(self, user_input: str) -> list[ChatMessage]:
        history: list[ChatMessage] = []
        if self.system_prompt:
            history.append({"role": "system", "content": self.system_prompt})
        history.extend(self.messages)
        history.append({"role": "user", "content": user_input})
        return history

    def ask(self, user_input: str) -> str:
        """发送一条用户消息并记录本轮问答；调用失败时不会污染历史。"""
        if not user_input.strip():
            raise ValueError("用户输入不能为空")

        request_messages = self._build_messages(user_input)
        reply = self.provider.chat(request_messages)

        self.messages.append({"role": "user", "content": user_input})
        self.messages.append({"role": "assistant", "content": reply})
        return reply
