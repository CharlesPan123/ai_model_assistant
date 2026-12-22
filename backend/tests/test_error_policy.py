from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from ai_model_assistant.error_policy import (
    MESSAGE_LIMIT,
    ErrorPolicy,
    backoff_seconds,
    classify_error_payload,
    classify_exception,
    classify_http_error,
    classify_text_error,
    parse_retry_after,
    policy_for_kind,
    sanitize_error_text,
)
from ai_model_assistant.providers.base import ProviderError


def test_http_classification_covers_quota_auth_context_filter_and_request_errors() -> None:
    assert classify_http_error(402, "payment required").kind == "quota"

    overflow = classify_http_error(400, "maximum context length exceeded, too many tokens")
    assert overflow.kind == "context_overflow"
    assert overflow.failover is True
    assert overflow.rest_base is None
    assert overflow.client_http_status == 400
    assert overflow.code == "context_length_exceeded"

    filtered = classify_http_error(400, "blocked by content filter policy")
    assert filtered.kind == "content_filter"
    assert filtered.failover is False
    assert filtered.rest_base is None

    auth = classify_http_error(401, "invalid api key")
    assert auth.kind == "auth"
    assert auth.rest_base == 1800.0
    assert auth.client_http_status == 401

    invalid = classify_http_error(400, "missing field messages")
    assert invalid.kind == "invalid_request"
    assert invalid.failover is False
    assert invalid.rest_base is None

    server = classify_http_error(503, "service unavailable")
    assert server.kind == "server"
    assert server.rest_base == 15.0
    assert server.rest_cap == 300.0
    assert server.client_http_status == 502

    assert classify_http_error(404, "model not found").kind == "unknown"
    assert classify_http_error(408, "request timeout").kind == "timeout"
    assert classify_http_error(504, "gateway timeout").kind == "timeout"


def test_quota_keyword_wins_over_generic_429_and_retry_after_on_rate_limit() -> None:
    quota = classify_http_error(429, '{"error":{"code":"insufficient_quota"}}')
    assert quota.kind == "quota"
    assert quota.rest_base == 1800.0

    limited = classify_http_error(429, "too many requests", retry_after=7.5)
    assert limited.kind == "rate_limit"
    assert limited.retry_after == 7.5
    assert limited.rest_base == 60.0

    # 非限流错误不因带 Retry-After 而改变分类
    server = classify_http_error(503, "overloaded", retry_after=30.0)
    assert server.kind == "server"
    assert server.retry_after is None


def test_parse_retry_after_seconds_http_date_and_invalid_values() -> None:
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 2.5 ") == 2.5
    assert parse_retry_after("-1") is None
    assert parse_retry_after("abc") is None
    assert parse_retry_after(None) is None

    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    future = format_datetime(now + timedelta(seconds=45), usegmt=True)
    assert round(parse_retry_after(future, now=now.timestamp()) or 0) == 45
    past = format_datetime(now - timedelta(seconds=45), usegmt=True)
    assert parse_retry_after(past, now=now.timestamp()) == 0.0


def test_backoff_exponential_caps_and_retry_after() -> None:
    server = policy_for_kind("server")
    assert [backoff_seconds(server, streak) for streak in (1, 2, 3, 4, 5, 6, 50)] == [
        15.0,
        30.0,
        60.0,
        120.0,
        240.0,
        240.0,
        240.0,
    ]
    quota = policy_for_kind("quota")
    assert backoff_seconds(quota, 1) == 1800.0
    assert backoff_seconds(quota, 2) == 3600.0
    # 最多 4 次翻倍：1800 * 16 = 28800（未到 86400 封顶）
    assert backoff_seconds(quota, 20) == 28800.0
    auth = policy_for_kind("auth")
    assert backoff_seconds(auth, 20) == 28800.0

    limited = policy_for_kind("rate_limit", retry_after=90.0)
    assert backoff_seconds(limited, 1) == 90.0
    assert backoff_seconds(limited, 5) == 90.0
    assert backoff_seconds(policy_for_kind("rate_limit", retry_after=999999.0), 1) == 86400.0
    assert backoff_seconds(policy_for_kind("rate_limit"), 1) == 60.0
    assert backoff_seconds(policy_for_kind("rate_limit"), 4) == 480.0

    invalid = policy_for_kind("invalid_request")
    assert invalid.rest_base is None
    assert backoff_seconds(invalid, 1) is None
    assert backoff_seconds(policy_for_kind("context_overflow"), 3) is None


def test_sanitize_error_text_masks_secrets_strips_controls_and_truncates() -> None:
    raw = "  authorization: Bearer abc.def-123 \n api_key=sk-supersecret123456\x00 boom  "
    cleaned = sanitize_error_text(raw)
    assert "abc.def-123" not in cleaned
    assert "sk-supersecret123456" not in cleaned
    assert "\x00" not in cleaned and "\n" not in cleaned
    assert "***" in cleaned
    assert cleaned.startswith("authorization: ***")
    assert "api_key=***" in cleaned
    long_text = "x" * 1000
    result = sanitize_error_text(long_text, 20)
    assert len(result) == 20 and result.endswith("…")
    assert sanitize_error_text(None) == ""
    assert sanitize_error_text("   ") == ""


def test_classify_exception_aliases_and_text_error() -> None:
    legacy = ProviderError("bad request", status=400, kind="bad_request")
    policy = classify_exception(legacy)
    assert policy.kind == "invalid_request"
    assert policy.failover is False

    limited = ProviderError("slow down", status=429, kind="rate_limit_exceeded", retry_after=42)
    assert classify_exception(limited).kind == "rate_limit"
    assert classify_exception(limited).retry_after == 42.0

    unknown = ProviderError("something odd", kind="totally_new")
    assert classify_exception(unknown).kind == "unknown"
    assert classify_exception(RuntimeError("raw")).kind == "unknown"

    assert classify_text_error("insufficient quota for this account").kind == "quota"
    assert classify_text_error("context_window_exceeded").kind == "context_overflow"
    assert classify_text_error("flagged by moderation").kind == "content_filter"
    assert classify_text_error("invalid api key").kind == "auth"
    assert classify_text_error("requests per minute limit").kind == "rate_limit"
    assert classify_text_error("upstream blew up").kind == "server"
    assert classify_text_error("bad gateway", status=502).kind == "server"


def test_classify_error_payload_uses_status_and_fields() -> None:
    payload = {
        "message": "maximum context length",
        "type": "invalid_request_error",
        "status": 400,
    }
    policy = classify_error_payload(payload)
    assert policy.kind == "context_overflow"
    assert policy.code == "context_length_exceeded"
    assert classify_error_payload("rate limit reached").kind == "rate_limit"
    assert classify_error_payload({}).kind == "server"
    assert isinstance(policy, ErrorPolicy)
    assert len(policy.message) <= MESSAGE_LIMIT
