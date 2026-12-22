"""SSE 流式中继：上游 SSE 解析、提交点（commit point）状态机、keep-alive 心跳与 chunk 重写。

提交点定义：
- ``header 提交``：首次需要向客户端写字节时（心跳或首个内容 chunk）发送 200 + SSE 响应头；
- ``内容提交``：某候选的第一个「有意义」chunk 被转发给客户端的瞬间。此前该候选失败可无感切换
  到下一个候选（缓存的 role 块/空 delta 全部丢弃）；此后失败不再切换，改为写一条 SSE 错误事件 + ``[DONE]``。

本模块只依赖标准库与 ``error_policy`` / ``providers.base``，不依赖 HTTP 处理器，便于单元测试。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from typing import Callable, Iterable, Iterator

from .error_policy import (
    ErrorPolicy,
    classify_error_payload,
    classify_text_error,
)
from .providers.base import ProviderError
from .providers.registry import ModelCandidate

SSE_HEADERS: dict[str, str] = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    "Connection": "close",
    "X-Accel-Buffering": "no",
    "Access-Control-Allow-Origin": "*",
}

KEEPALIVE_FRAME = b": keep-alive\n\n"
DONE_FRAME = b"data: [DONE]\n\n"


class ClientDisconnected(Exception):
    """向客户端写 SSE 失败（对端已断开）。"""


class StreamRelay:
    """把上游 chunk 重写后写入客户端；负责提交点、心跳线程与错误/结束帧。"""

    def __init__(
        self,
        *,
        send_headers: Callable[[dict[str, str]], None],
        write: Callable[[bytes], None],
        flush: Callable[[], None] | None = None,
        close: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
        hold_after: float | None = 3.0,
        keepalive_every: float = 5.0,
        emit_usage_to_client: bool = False,
        precommit_buffer_limit: int = 256,
    ) -> None:
        self._send_headers = send_headers
        self._write = write
        self._flush = flush or (lambda: None)
        self._on_close = close
        self._clock = clock
        self._hold_after = None if hold_after is None else max(0.0, float(hold_after))
        self._keepalive_every = max(0.001, float(keepalive_every))
        self._emit_usage = bool(emit_usage_to_client)
        self._precommit_buffer_limit = max(0, int(precommit_buffer_limit))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._response_id = "chatcmpl-" + uuid.uuid4().hex
        self._created = int(self._clock())
        self._candidate: ModelCandidate | None = None
        self._headers_sent = False
        self._committed = False
        self._finished = False
        self._disconnected = False
        self._done_sent = False
        self._closed = False
        self._held: list[dict] = []

    # ---------- 状态查询 ----------

    @property
    def headers_sent(self) -> bool:
        with self._lock:
            return self._headers_sent

    @property
    def committed(self) -> bool:
        with self._lock:
            return self._committed

    @property
    def disconnected(self) -> bool:
        with self._lock:
            return self._disconnected

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._finished

    @property
    def response_id(self) -> str:
        return self._response_id

    def client_alive(self) -> bool:
        with self._lock:
            return not self._disconnected

    # ---------- 心跳 ----------

    def start_clock(self) -> None:
        """路由开始尝试首个候选时调用：超过 hold_after 仍无内容提交则发 ``: keep-alive``。"""
        with self._lock:
            if self._hold_after is None or self._heartbeat_thread is not None:
                return
            if self._finished or self._stop_event.is_set():
                return
            thread = threading.Thread(target=self._heartbeat_loop, name="sse-keepalive", daemon=True)
            self._heartbeat_thread = thread
            thread.start()

    def _heartbeat_loop(self) -> None:
        if self._stop_event.wait(self._hold_after or 0.0):
            return
        while True:
            with self._lock:
                if self._committed or self._finished or self._disconnected:
                    return
                try:
                    self._ensure_headers_locked()
                    self._write_raw_locked(KEEPALIVE_FRAME)
                except ClientDisconnected:
                    return
            if self._stop_event.wait(self._keepalive_every):
                return

    def _stop_heartbeat_locked(self) -> None:
        self._stop_event.set()

    # ---------- 提交点 ----------

    def hold_chunk(self, chunk: dict) -> None:
        """提交前缓存「无意义」chunk（如首个 role/空 delta 块）；切换候选时整体丢弃。"""
        with self._lock:
            if self._committed or self._finished:
                return
            if len(self._held) < self._precommit_buffer_limit:
                self._held.append(chunk)

    def discard_held(self) -> None:
        with self._lock:
            self._held = []

    def commit(self, candidate: ModelCandidate) -> None:
        """内容提交：锁定候选、确保 header 已发送、冲刷缓存的占位 chunk。"""
        with self._lock:
            if self._finished or self._disconnected:
                raise ClientDisconnected()
            if self._committed:
                return
            self._ensure_headers_locked()
            self._candidate = candidate
            self._committed = True
            self._stop_heartbeat_locked()
            held = self._held
            self._held = []
            for chunk in held:
                self._send_chunk_locked(chunk)

    # ---------- 发送 ----------

    def send(self, chunk: dict) -> None:
        with self._lock:
            if self._finished or self._done_sent:
                return
            if not self._committed:
                if len(self._held) < self._precommit_buffer_limit:
                    self._held.append(chunk)
                return
            self._send_chunk_locked(chunk)

    def send_usage(self, chunk: dict) -> None:
        """纯 usage 尾块：仅当客户端请求了 ``stream_options.include_usage`` 时转发。"""
        with self._lock:
            if self._finished or self._done_sent or not self._committed or not self._emit_usage:
                return
            self._send_chunk_locked(chunk)

    def fail(self, status: int, message: str, code: str) -> None:
        """提交后失败（或 header 已由心跳发送）：写 SSE 错误事件 + ``[DONE]``。"""
        with self._lock:
            if self._finished or self._disconnected or self._done_sent:
                return
            try:
                self._ensure_headers_locked()
                self._stop_heartbeat_locked()
                error_type = "server_error" if int(status) >= 500 else "invalid_request_error"
                self._write_event_locked(
                    {
                        "error": {
                            "message": str(message),
                            "type": error_type,
                            "code": str(code),
                        }
                    }
                )
                self._write_raw_locked(DONE_FRAME)
                self._done_sent = True
            except ClientDisconnected:
                return

    def finish(self) -> None:
        """结束响应：保证恰好发送一次 ``data: [DONE]``；写失败抛出 ClientDisconnected。"""
        with self._lock:
            self._stop_heartbeat_locked()
            if self._finished:
                return
            self._finished = True
            try:
                if not self._headers_sent or self._disconnected or self._done_sent:
                    return
                self._write_raw_locked(DONE_FRAME)
                self._done_sent = True
            finally:
                self._call_close_locked()

    def abort(self) -> None:
        """放弃本次流（header 未发送过时使用）：停止心跳、不再写任何字节。"""
        with self._lock:
            self._stop_heartbeat_locked()
            self._finished = True
            self._held = []
            self._call_close_locked()

    # ---------- 内部写入 ----------

    def _call_close_locked(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            try:
                self._on_close()
            except OSError:
                pass

    def _ensure_headers_locked(self) -> None:
        if self._headers_sent:
            return
        try:
            self._send_headers(dict(SSE_HEADERS))
        except OSError as exc:
            self._disconnected = True
            raise ClientDisconnected() from exc
        self._headers_sent = True

    def _write_raw_locked(self, data: bytes) -> None:
        if self._disconnected:
            raise ClientDisconnected()
        try:
            self._write(data)
            self._flush()
        except OSError as exc:
            self._disconnected = True
            raise ClientDisconnected() from exc

    def _write_event_locked(self, payload: dict) -> None:
        frame = (
            b"data: "
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            + b"\n\n"
        )
        self._write_raw_locked(frame)

    def _send_chunk_locked(self, chunk: dict) -> None:
        if not isinstance(chunk, dict):
            return
        self._write_event_locked(self._rewrite_locked(chunk))

    def _rewrite_locked(self, chunk: dict) -> dict:
        rewritten = dict(chunk)
        rewritten["id"] = self._response_id
        rewritten["object"] = "chat.completion.chunk"
        rewritten["created"] = self._created
        if self._candidate is not None:
            rewritten["model"] = self._candidate.model
            rewritten["provider"] = self._candidate.provider
        if "usage" in rewritten and not self._emit_usage:
            rewritten.pop("usage", None)
        return rewritten


# ---------- 上游 SSE 解析与 chunk 判定（纯函数） ----------


def iter_sse_messages(lines: Iterable[bytes | str]) -> Iterator[tuple[str, str]]:
    """按 SSE 规范把行流解析为 ``(event, data)``：空行分隔事件、``:`` 开头为注释、支持多行 data。"""
    event_name = ""
    data_lines: list[str] = []

    def flush():
        nonlocal event_name, data_lines
        if data_lines or event_name:
            yield event_name, "\n".join(data_lines)
        event_name = ""
        data_lines = []

    for raw in lines:
        if isinstance(raw, (bytes, bytearray)):
            text = bytes(raw).decode("utf-8", errors="replace")
        else:
            text = str(raw)
        # 迭代器通常按行产出；若上游一次给出多行 / 以空行结尾的整块，也按规范拆成单行处理
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith(("\n", "\r")):
            text = text[:-1]
        for line in re.split(r"\r\n|\r|\n", text):
            if line == "":
                yield from flush()
                continue
            if line.startswith(":"):
                continue
            field, sep, value = line.partition(":")
            if not sep:
                continue
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_name = value.strip().lower()
            elif field == "data":
                data_lines.append(value)
    yield from flush()


def iter_sse_events(lines: Iterable[bytes | str]) -> Iterator[str]:
    """按 SSE 规范把行流解析为事件 data 字符串（兼容旧调用）。"""
    for _event, data in iter_sse_messages(lines):
        yield data


def iter_openai_chunks(lines: Iterable[bytes | str]) -> Iterator[dict]:
    """把上游 SSE 行流解析为 OpenAI ``chat.completion.chunk`` dict 流，遇到 ``[DONE]`` 结束。

    解析失败：此前未产出过有效 chunk → ``bad_response``；已产出过 → ``stream_interrupted``。
    上游以 ``event: error`` 或 ``data: {"error": ...}`` 报错时按错误内容分类（quota/auth/rate_limit/...）。
    """
    emitted = False
    messages = iter(iter_sse_messages(lines))
    while True:
        try:
            event_name, payload = next(messages)
        except StopIteration:
            return
        except (TimeoutError,) as exc:
            kind = "stream_interrupted" if emitted else "timeout"
            raise ProviderError("流式响应读取超时", kind=kind) from exc
        except OSError as exc:
            kind = "stream_interrupted" if emitted else "network"
            raise ProviderError(f"流式响应读取中断：{exc}", kind=kind) from exc
        text = payload.strip()
        if not text:
            continue
        if text == "[DONE]":
            return
        error_kind = "stream_interrupted" if emitted else "bad_response"
        try:
            decoded = json.loads(text)
        except (ValueError, TypeError) as exc:
            if event_name == "error":
                policy = classify_text_error(text)
                raise ProviderError(
                    policy.message, kind=policy.kind, retry_after=policy.retry_after
                ) from exc
            raise ProviderError("上游流式响应格式异常", kind=error_kind) from exc
        if event_name == "error" or (isinstance(decoded, dict) and decoded.get("error")):
            if isinstance(decoded, dict) and "error" in decoded:
                policy = classify_error_payload(decoded.get("error"))
            elif isinstance(decoded, dict):
                policy = classify_error_payload(decoded)
            else:
                policy = classify_text_error(decoded)
            raise ProviderError(
                policy.message, kind=policy.kind, retry_after=policy.retry_after
            )
        if not isinstance(decoded, dict):
            raise ProviderError("上游流式响应格式异常", kind=error_kind)
        emitted = True
        yield decoded


def _has_delta_value(value: object) -> bool:
    if isinstance(value, str):
        return len(value) > 0
    return bool(value)


def meaningful_chunk(chunk: object) -> bool:
    """是否包含可提交给客户端的内容：非空 delta 文本/推理/工具调用、非空 finish_reason 或纯 usage 尾块。

    仅 ``{"role": "assistant"}`` 或空 delta 不算，避免首个占位块就把候选锁死。
    """
    if not isinstance(chunk, dict):
        return False
    if usage_only_chunk(chunk):
        return True
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            for key in ("content", "reasoning_content", "reasoning", "tool_calls", "function_call", "audio"):
                if _has_delta_value(delta.get(key)):
                    return True
            message = delta.get("message")
            if isinstance(message, dict) and _has_delta_value(message.get("content")):
                return True
        if _has_delta_value(choice.get("finish_reason")) or _has_delta_value(choice.get("text")):
            return True
    return False


def meaningful_delta(chunk: object) -> bool:
    """设计稿中的别名：判定 chunk 是否足以触发内容提交。"""
    return meaningful_chunk(chunk)


def usage_only_chunk(chunk: object) -> bool:
    """是否纯 usage 尾块（无 choices，仅携带 usage）。"""
    if not isinstance(chunk, dict):
        return False
    choices = chunk.get("choices")
    return bool(chunk.get("usage")) and (choices is None or choices == [])


def extract_usage(chunk: object) -> dict | None:
    """从 chunk 中提取用量；无有效 usage 返回 None。"""
    if not isinstance(chunk, dict):
        return None
    usage = chunk.get("usage")
    if not isinstance(usage, dict):
        return None
    try:
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    except (TypeError, ValueError):
        return None
    if prompt_tokens <= 0 and completion_tokens <= 0 and total_tokens <= 0:
        return None
    return {
        "prompt_tokens": max(0, prompt_tokens),
        "completion_tokens": max(0, completion_tokens),
        "total_tokens": max(0, total_tokens),
    }


def extract_finish_reason(chunk: object) -> str:
    if not isinstance(chunk, dict):
        return ""
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return ""
    for choice in choices:
        if isinstance(choice, dict):
            reason = choice.get("finish_reason")
            if isinstance(reason, str) and reason:
                return reason
    return ""
