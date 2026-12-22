"""OpenAI 兼容的 Chat Completions 提供方（仅使用 Python 标准库）。

适用于 OpenAI、DeepSeek、通义千问、智谱 BigModel、硅基流动、Groq、OpenRouter、
Google Gemini（OpenAI 兼容端点）等提供 `/chat/completions` 接口的服务。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .base import ChatMessage, ChatResult, Provider, ProviderError

_QUOTA_KEYWORDS = (
    "quota",
    "insufficient",
    "balance",
    "billing",
    "exceeded your current",
    "free tier",
    "余额",
    "额度",
    "欠费",
    "配额",
    "免费额度",
    "已用完",
    "已耗尽",
)


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def classify_http_error(status: int, body: str) -> tuple[str, str]:
    """根据 HTTP 状态码与响应体判断错误类型，返回 (kind, 可读信息)。"""
    text = (body or "").strip()
    lower = text.lower()
    has_quota_keyword = any(keyword in lower for keyword in _QUOTA_KEYWORDS)

    if status == 402 or (status in (400, 403, 429) and has_quota_keyword):
        kind = "quota"
    elif status == 429:
        kind = "rate_limit"
    elif status in (401, 403):
        kind = "auth"
    elif status == 404:
        kind = "not_found"
    elif status == 400:
        kind = "bad_request"
    elif status >= 500:
        kind = "server"
    else:
        kind = "unknown"

    detail = text[:300] if text else f"HTTP {status}"
    return kind, f"接口返回 HTTP {status}：{detail}"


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

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        return self.complete_with_options(messages, {})

    def complete_with_options(self, messages: list[ChatMessage], options: dict) -> ChatResult:
        url = f"{self.base_url}/chat/completions"
        payload = {"model": self.model, "messages": messages, "stream": False}
        payload.update({k: options[k] for k in ("max_tokens", "max_completion_tokens") if k in options})
        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            kind, message = classify_http_error(exc.code, raw)
            raise ProviderError(
                message,
                status=exc.code,
                kind=kind,
                retry_after=_parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None),
            ) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"无法连接模型接口：{exc.reason}", kind="network") from exc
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
            raise ProviderError(f"无法解析模型返回内容：{body[:300]}", kind="bad_response") from exc
