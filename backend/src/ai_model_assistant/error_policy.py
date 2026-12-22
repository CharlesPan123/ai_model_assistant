"""模型调用错误分类、冷却策略与错误文本脱敏（纯函数，无 IO、无全局状态）。

路由层只依赖这里的 ``ErrorPolicy`` 决定两件事：
1. 是否允许自动切换到下一个候选（``failover``）；
2. 失败后该候选需要冷却多久（``rest_base`` / ``rest_cap`` / ``retry_after``）。

分类优先级：先识别特殊语义（额度耗尽 / 上下文超窗 / 内容审核），再按 HTTP 状态码归类。
热度较低的 4xx 一律视为请求侧问题（``invalid_request``），不再无意义地打满整个免费池。
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import parsedate_to_datetime

MESSAGE_LIMIT = 300

# 冷却基准 / 上限（秒）。首次失败按基准冷却，连续失败 2 倍退避（最多 2^4），封顶 cap。
REST_QUOTA_BASE = 1800.0
REST_QUOTA_CAP = 86400.0
REST_AUTH_BASE = 1800.0
REST_AUTH_CAP = 86400.0
REST_RATE_LIMIT_BASE = 60.0
REST_RATE_LIMIT_CAP = 3600.0
REST_SERVER_BASE = 15.0
REST_SERVER_CAP = 300.0
REST_TIMEOUT_BASE = 15.0
REST_TIMEOUT_CAP = 300.0
REST_NETWORK_BASE = 15.0
REST_NETWORK_CAP = 300.0
REST_BAD_RESPONSE_BASE = 15.0
REST_BAD_RESPONSE_CAP = 300.0
REST_STREAM_INTERRUPTED_BASE = 15.0
REST_STREAM_INTERRUPTED_CAP = 300.0
REST_UNKNOWN_BASE = 15.0
REST_UNKNOWN_CAP = 300.0
REST_NOT_FOUND_BASE = 15.0
REST_NOT_FOUND_CAP = 300.0
# 模型不支持生图（由厂商在调用 /images/generations 时决定）：较长冷却，避免每次生图都重复试错
REST_IMAGE_UNSUPPORTED_BASE = 3600.0
REST_IMAGE_UNSUPPORTED_CAP = 86400.0

MIN_RETRY_AFTER = 1.0
MAX_RETRY_AFTER = 86400.0
BACKOFF_MAX_SHIFT = 4

QUOTA_KEYWORDS = (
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

CONTEXT_KEYWORDS = (
    "context length",
    "context_length",
    "context window",
    "context_window",
    "maximum context",
    "max context",
    "too many tokens",
    "prompt is too long",
    "prompt too long",
    "input is too long",
    "input too long",
    "reduce the length of the messages",
    "reduce your prompt",
    "exceeds the maximum",
    "tokens in the messages",
    "token limit",
    "上下文长度",
    "上下文窗口",
    "超过最大长度",
    "超出最大长度",
    "输入过长",
    "内容过长",
    "令牌数超过",
)

CONTENT_FILTER_KEYWORDS = (
    "content filter",
    "content_filter",
    "content policy",
    "safety",
    "moderation",
    "sensitive",
    "inappropriate",
    "flagged",
    "审核",
    "敏感",
    "违规",
    "不安全",
)

AUTH_KEYWORDS = (
    "invalid api key",
    "incorrect api key",
    "api key not valid",
    "invalid_api_key",
    "unauthorized",
    "authentication",
    "invalid token",
    "未授权",
    "密钥无效",
    "无效的密钥",
    "鉴权失败",
)

RATE_LIMIT_KEYWORDS = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "requests per minute",
    "tokens per minute",
    "rpm",
    "tpm",
    "限流",
    "请求过于频繁",
    "频率",
)


@dataclass(frozen=True)
class ErrorPolicy:
    """某类错误的统一处理策略（可直接序列化/写日志）。"""

    kind: str
    failover: bool
    rest_base: float | None
    rest_cap: float | None
    client_http_status: int
    code: str = ""
    message: str = ""
    retry_after: float | None = None


# kind -> (failover, rest_base, rest_cap, client_http_status, client_code)
_TABLE: dict[str, tuple[bool, float | None, float | None, int, str]] = {
    "quota": (True, REST_QUOTA_BASE, REST_QUOTA_CAP, 429, "insufficient_quota"),
    "auth": (True, REST_AUTH_BASE, REST_AUTH_CAP, 401, "invalid_api_key"),
    "rate_limit": (True, REST_RATE_LIMIT_BASE, REST_RATE_LIMIT_CAP, 429, "rate_limit_exceeded"),
    "server": (True, REST_SERVER_BASE, REST_SERVER_CAP, 502, "server_error"),
    "timeout": (True, REST_TIMEOUT_BASE, REST_TIMEOUT_CAP, 504, "timeout"),
    "network": (True, REST_NETWORK_BASE, REST_NETWORK_CAP, 502, "network_error"),
    "bad_response": (True, REST_BAD_RESPONSE_BASE, REST_BAD_RESPONSE_CAP, 502, "bad_response"),
    "stream_interrupted": (
        False,
        REST_STREAM_INTERRUPTED_BASE,
        REST_STREAM_INTERRUPTED_CAP,
        502,
        "stream_interrupted",
    ),
    "unknown": (True, REST_UNKNOWN_BASE, REST_UNKNOWN_CAP, 502, "unknown_error"),
    "context_overflow": (True, None, None, 400, "context_length_exceeded"),
    "invalid_request": (False, None, None, 400, "invalid_request"),
    "content_filter": (False, None, None, 400, "content_filter"),
    "unsupported": (True, None, None, 400, "unsupported"),
    "image_unsupported": (
        True,
        REST_IMAGE_UNSUPPORTED_BASE,
        REST_IMAGE_UNSUPPORTED_CAP,
        400,
        "image_unsupported",
    ),
    "busy": (True, None, None, 429, "busy"),
    "cooldown": (True, None, None, 503, "cooldown"),
    "free_expired": (True, None, None, 503, "free_expired"),
    "client_disconnect": (False, None, None, 499, "client_disconnect"),
}

DEFAULT_MESSAGES: dict[str, str] = {
    "quota": "模型厂商额度已用完",
    "auth": "模型厂商鉴权失败",
    "rate_limit": "模型厂商限流",
    "server": "模型厂商服务暂时不可用",
    "timeout": "请求模型接口超时",
    "network": "无法连接模型接口",
    "bad_response": "模型接口返回了无法解析的内容",
    "stream_interrupted": "上游流式响应中断",
    "unknown": "模型调用失败",
    "context_overflow": "请求内容超出模型上下文窗口",
    "invalid_request": "请求参数无效",
    "content_filter": "请求被内容安全策略拦截",
    "unsupported": "该渠道暂不支持此调用方式",
    "image_unsupported": "该模型不支持生图",
    "busy": "该模型并发已满",
    "cooldown": "该模型冷却中",
    "free_expired": "免费期已过",
    "client_disconnect": "客户端已断开连接",
}

# 历史 / 别名 kind 归一化为上表里的规范 kind
_KIND_ALIASES: dict[str, str] = {
    "bad_request": "invalid_request",
    "bad_request_error": "invalid_request",
    "context_length_exceeded": "context_overflow",
    "rate_limit_exceeded": "rate_limit",
    "insufficient_quota": "quota",
    "authentication": "auth",
    "unauthorized": "auth",
    "server_error": "server",
    "unexpected": "unknown",
    "": "unknown",
}

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"), "sk-***"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer ***"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|authorization)"
            r"\b(\s*[=:]\s*)[^\s,;\"'&]+"
        ),
        r"\1\2***",
    ),
)


def sanitize_error_text(text: object, limit: int = MESSAGE_LIMIT) -> str:
    """压缩空白、脱敏常见密钥/令牌并截断，用于 attempt/usage 日志与返回给客户端的错误信息。"""
    if text is None:
        return ""
    cleaned = _CONTROL_RE.sub(" ", str(text))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if limit > 0 and len(cleaned) > limit:
        cleaned = cleaned[: max(1, limit - 1)] + "…"
    return cleaned


def _contains_any(lower_text: str, keywords: tuple[str, ...]) -> bool:
    return any(keyword in lower_text for keyword in keywords)


def parse_retry_after(value: object, *, now: float | None = None) -> float | None:
    """解析 ``Retry-After``：支持秒数（整数/小数）与 HTTP-date，返回等待秒数；无法解析返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    now_ts = time.time() if now is None else float(now)
    return max(0.0, parsed.timestamp() - now_ts)


def policy_for_kind(kind: str, *, message: str = "", retry_after: float | None = None) -> ErrorPolicy:
    """按规范 kind 构造策略；不在表内的 kind 回退为 ``unknown``。"""
    normalized = _KIND_ALIASES.get(str(kind or "").strip().lower(), str(kind or "").strip().lower())
    if normalized not in _TABLE:
        normalized = "unknown"
    failover, rest_base, rest_cap, client_status, code = _TABLE[normalized]
    clean = sanitize_error_text(message, MESSAGE_LIMIT) or DEFAULT_MESSAGES.get(normalized, "模型调用失败")
    return ErrorPolicy(
        kind=normalized,
        failover=failover,
        rest_base=rest_base,
        rest_cap=rest_cap,
        client_http_status=client_status,
        code=code,
        message=clean,
        retry_after=retry_after,
    )


def classify_http_error(status: int, body: object = "", *, retry_after: float | None = None) -> ErrorPolicy:
    """根据 HTTP 状态码与响应体判断错误类型，返回带冷却/切换策略的 ``ErrorPolicy``。"""
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 0
    raw = str(body or "")
    lower = raw.lower()
    has_quota = _contains_any(lower, QUOTA_KEYWORDS)
    has_context = _contains_any(lower, CONTEXT_KEYWORDS)
    has_filter = _contains_any(lower, CONTENT_FILTER_KEYWORDS)

    detail = sanitize_error_text(raw, MESSAGE_LIMIT)
    message = f"接口返回 HTTP {status_code}：{detail}" if detail else f"接口返回 HTTP {status_code}"

    if status_code == 402:
        kind = "quota"
    elif has_context and status_code in (400, 413, 422):
        kind = "context_overflow"
    elif (has_filter or status_code == 451) and status_code in (400, 413, 422, 451):
        kind = "content_filter"
    elif has_quota and (
        status_code in (400, 403, 413, 429) or 500 <= status_code < 600
    ):
        kind = "quota"
    elif status_code in (401, 403):
        kind = "auth"
    elif status_code == 429:
        kind = "rate_limit"
    elif status_code in (408, 504):
        kind = "timeout"
    elif status_code >= 500:
        kind = "server"
    elif status_code in (400, 413, 422):
        # 400/413/422 及其他未分类状态：请求侧问题或未知，换厂商不能解决参数错，直接回 400
        kind = "invalid_request"
    else:
        kind = "unknown"

    policy = policy_for_kind(kind, message=message)
    if kind == "rate_limit" and retry_after is not None:
        policy = replace(policy, retry_after=retry_after)
    return policy


def classify_text_error(
    text: object, *, status: int | None = None, retry_after: float | None = None
) -> ErrorPolicy:
    """按错误文本（如 SSE 错误事件、网关返回的错误页）推断类别；有 HTTP 状态码时优先用状态码。"""
    if status is not None and int(status) >= 400:
        return classify_http_error(int(status), text, retry_after=retry_after)
    raw = str(text or "")
    lower = raw.lower()
    if _contains_any(lower, QUOTA_KEYWORDS):
        kind = "quota"
    elif _contains_any(lower, CONTEXT_KEYWORDS):
        kind = "context_overflow"
    elif _contains_any(lower, CONTENT_FILTER_KEYWORDS):
        kind = "content_filter"
    elif _contains_any(lower, AUTH_KEYWORDS):
        kind = "auth"
    elif _contains_any(lower, RATE_LIMIT_KEYWORDS):
        kind = "rate_limit"
    else:
        kind = "server"
    message = sanitize_error_text(raw, MESSAGE_LIMIT) or DEFAULT_MESSAGES[kind]
    policy = policy_for_kind(kind, message=message)
    if kind == "rate_limit" and retry_after is not None:
        policy = replace(policy, retry_after=retry_after)
    return policy


def classify_error_payload(payload: object) -> ErrorPolicy:
    """解析 SSE / JSON 中的 ``error`` 对象（OpenAI 兼容格式或纯字符串）。"""
    status: int | None = None
    if isinstance(payload, dict):
        parts: list[str] = []
        for key in ("message", "type", "code", "param"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        raw_status = payload.get("status") or payload.get("status_code")
        try:
            status = int(raw_status) if raw_status is not None else None
        except (TypeError, ValueError):
            status = None
        text = " / ".join(parts) or str(payload)
    else:
        text = str(payload)
    return classify_text_error(text, status=status)


def classify_exception(exc: object) -> ErrorPolicy:
    """把 ProviderError（或任意带 kind/status/retry_after 的异常）转为规范策略。"""
    raw_kind = str(getattr(exc, "kind", "") or "").strip().lower()
    kind = _KIND_ALIASES.get(raw_kind, raw_kind)
    if kind not in _TABLE:
        kind = "unknown"
    message = sanitize_error_text(str(exc), MESSAGE_LIMIT)
    retry_after = getattr(exc, "retry_after", None)
    if retry_after is not None:
        try:
            retry_after = float(retry_after)
        except (TypeError, ValueError):
            retry_after = None
        else:
            if not math.isfinite(retry_after) or retry_after < 0:
                retry_after = None
    return policy_for_kind(kind, message=message, retry_after=retry_after)


def backoff_seconds(policy: ErrorPolicy, streak: int, retry_after: float | None = None) -> float | None:
    """计算本次冷却秒数：``rate_limit`` 且带 ``Retry-After`` 时优先尊重上游；否则指数退避并封顶。"""
    if policy.rest_base is None:
        return None
    effective_retry = retry_after if retry_after is not None else policy.retry_after
    if policy.kind == "rate_limit" and effective_retry is not None:
        try:
            retry_value = float(effective_retry)
        except (TypeError, ValueError):
            retry_value = None
        if retry_value is not None and math.isfinite(retry_value):
            return max(0.0, min(retry_value, MAX_RETRY_AFTER))
    shift = min(max(int(streak) - 1, 0), BACKOFF_MAX_SHIFT)
    seconds = float(policy.rest_base) * (2**shift)
    cap = float(policy.rest_cap) if policy.rest_cap is not None else seconds
    return max(0.0, min(cap, seconds))
