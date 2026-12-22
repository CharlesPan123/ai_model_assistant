"""OpenAI 兼容的 Chat Completions 提供方（仅使用 Python 标准库）。

适用于 OpenAI、DeepSeek、通义千问、智谱 BigModel、硅基流动、Groq、OpenRouter、
Google Gemini（OpenAI 兼容端点）等提供 `/chat/completions` 接口的服务。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Iterator

from ..error_policy import (
    ErrorPolicy,
    classify_http_error,
    parse_retry_after,
    sanitize_error_text,
)
from ..stream_relay import iter_openai_chunks
from .base import ChatMessage, ChatResult, Provider, ProviderError

# 兼容旧导入名
_parse_retry_after = parse_retry_after

__all__ = [
    "OpenAICompatibleProvider",
    "classify_http_error",
    "parse_retry_after",
    "_parse_retry_after",
]


def _http_error_policy(exc: urllib.error.HTTPError) -> ErrorPolicy:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:
        raw = ""
    retry_after = None
    if exc.headers is not None:
        try:
            retry_after = parse_retry_after(exc.headers.get("Retry-After"))
        except Exception:
            retry_after = None
    return classify_http_error(exc.code, raw, retry_after=retry_after)


class OpenAICompatibleProvider(Provider):
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(base_url=base_url, api_key=api_key, model=model)
        self.timeout = timeout
        self.extra_headers = dict(extra_headers or {})
        # 个别网关不识别 stream_options：首次被 400 拒绝后去字段重试并记住
        self._stream_options_ok = True

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        return self.complete_with_options(messages, {})

    def complete_with_options(self, messages: list[ChatMessage], options: dict) -> ChatResult:
        payload = {"model": self.model, "messages": messages, "stream": False}
        payload.update({k: options[k] for k in ("max_tokens", "max_completion_tokens") if k in options})
        request = urllib.request.Request(
            self._url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            policy = _http_error_policy(exc)
            raise ProviderError(
                policy.message,
                status=exc.code,
                kind=policy.kind,
                retry_after=policy.retry_after,
            ) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(
                f"无法连接模型接口：{exc.reason}", kind="network"
            ) from exc
        except TimeoutError as exc:
            raise ProviderError("请求模型接口超时", kind="timeout") from exc
        except OSError as exc:
            raise ProviderError(f"网络异常：{exc}", kind="network") from exc

        try:
            data = json.loads(body)
            choice = data["choices"][0]
            message = choice.get("message") or {}
            content = message.get("content") or ""
            usage = data.get("usage") or {}
            return ChatResult(
                content=content if isinstance(content, str) else str(content),
                model=str(data.get("model") or self.model),
                finish_reason=str(choice.get("finish_reason") or "stop"),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
            )
        except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
            detail = sanitize_error_text(body[:300])
            raise ProviderError(
                f"无法解析模型返回内容：{detail}", kind="bad_response"
            ) from exc

    def stream_with_options(
        self, messages: list[ChatMessage], options: dict
    ) -> Iterator[dict]:
        """流式调用：返回 OpenAI ``chat.completion.chunk`` dict 迭代器。

        请求默认带 ``stream_options.include_usage`` 以获取用量尾块；若上游以 400
        并提到 ``stream_options`` 拒绝，则本实例后续请求去掉该字段（最多回退一次）。
        """
        payload: dict = {"model": self.model, "messages": messages, "stream": True}
        if self._stream_options_ok:
            payload["stream_options"] = {"include_usage": True}
        payload.update({k: options[k] for k in ("max_tokens", "max_completion_tokens") if k in options})
        request = urllib.request.Request(
            self._url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            policy = _http_error_policy(exc)
            # 兼容不支持 stream_options 的网关：去掉后重发一次
            if (
                self._stream_options_ok
                and exc.code == 400
                and "stream_options" in str(exc).lower() + policy.message.lower()
            ):
                self._stream_options_ok = False
                yield from self.stream_with_options(messages, options)
                return
            raise ProviderError(
                policy.message,
                status=exc.code,
                kind=policy.kind,
                retry_after=policy.retry_after,
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise ProviderError("请求模型接口超时", kind="timeout") from exc
            raise ProviderError(f"无法连接模型接口：{reason}", kind="network") from exc
        except TimeoutError as exc:
            raise ProviderError("请求模型接口超时", kind="timeout") from exc
        except OSError as exc:
            raise ProviderError(f"网络异常：{exc}", kind="network") from exc

        with response:
            yield from iter_openai_chunks(response)
