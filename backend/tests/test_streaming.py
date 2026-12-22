import io
import json
import threading
import time
import urllib.error
import urllib.request
from email.message import Message
from unittest.mock import patch

import pytest

from ai_model_assistant.candidate_health import HealthStore
from ai_model_assistant.context_window import ModelCatalog
from ai_model_assistant.error_policy import classify_exception, policy_for_kind
from ai_model_assistant.lanes import LanePool
from ai_model_assistant.model_router import (
    AllModelsExhaustedError,
    ModelRouter,
    RequestRejectedError,
)
from ai_model_assistant.providers.base import ChatMessage, ChatResult, Provider, ProviderError
from ai_model_assistant.providers.openai_compat import OpenAICompatibleProvider
from ai_model_assistant.providers.registry import ModelCandidate
from ai_model_assistant.stream_relay import (
    DONE_FRAME,
    KEEPALIVE_FRAME,
    ClientDisconnected,
    StreamRelay,
    extract_finish_reason,
    extract_usage,
    iter_openai_chunks,
    iter_sse_events,
    iter_sse_messages,
    meaningful_chunk,
    meaningful_delta,
    usage_only_chunk,
)


class FakeClock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeSink:
    def __init__(self, *, fail_write: bool = False) -> None:
        self.headers = None
        self.header_count = 0
        self.frames: list[bytes] = []
        self.flushes = 0
        self.fail_write = fail_write
        self._lock = threading.Lock()

    def send_headers(self, headers: dict[str, str]) -> None:
        with self._lock:
            self.headers = dict(headers)
            self.header_count += 1

    def write(self, data: bytes) -> None:
        if self.fail_write:
            raise BrokenPipeError("client gone")
        with self._lock:
            self.frames.append(bytes(data))

    def flush(self) -> None:
        self.flushes += 1

    def snapshot(self) -> list[bytes]:
        with self._lock:
            return list(self.frames)


def decode_sink(sink: FakeSink) -> list[object]:
    raw = b"".join(sink.snapshot()).decode("utf-8")
    events: list[object] = []
    for block in raw.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith(":"):
            events.append(block)
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                data = line[len("data: ") :]
                events.append(data if data == "[DONE]" else json.loads(data))
    return events


def candidate(provider: str = "zhipu", model: str = "custom-a") -> ModelCandidate:
    return ModelCandidate(
        provider=provider,
        provider_name=provider.upper(),
        model=model,
        base_url=f"http://{provider}.test/v1",
        api_key="test",
    )


def role_chunk(extra: str | None = None) -> dict:
    chunk: dict = {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]}
    if extra:
        chunk["upstream_marker"] = extra
    return chunk


def content_chunk(text: str, finish: str | None = None) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


def usage_chunk() -> dict:
    return {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}


class ScriptedStreamingProvider(Provider):
    def __init__(self, candidate_obj: ModelCandidate, script: list, recorder: list) -> None:
        super().__init__(
            base_url=candidate_obj.base_url,
            api_key=candidate_obj.api_key,
            model=candidate_obj.model,
        )
        self.candidate = candidate_obj
        self.script = script
        self.recorder = recorder

    def complete(self, messages: list[ChatMessage]) -> ChatResult:
        raise AssertionError("streaming router must not call complete()")

    def stream_with_options(self, messages: list[ChatMessage], options: dict):
        self.recorder.append((self.candidate.key, dict(options)))
        action = self.script.pop(0) if self.script else []
        if isinstance(action, Exception):
            raise action
        for item in action:
            if isinstance(item, tuple) and item and item[0] == "sleep":
                time.sleep(float(item[1]))
                continue
            if isinstance(item, Exception):
                raise item
            yield item


def make_stream_router(
    candidates: list[ModelCandidate],
    scripts: dict[str, list],
    *,
    clock: FakeClock | None = None,
):
    clock = clock or FakeClock()
    health = HealthStore(db_config=None, clock=clock)
    catalog = ModelCatalog(db_config=None)
    lanes = LanePool(max_concurrency=3, wait_seconds=0.05)
    recorder: list[tuple[str, dict]] = []
    router = ModelRouter(
        candidates,
        provider_factory=lambda c: ScriptedStreamingProvider(
            c, scripts.setdefault(c.key, []), recorder
        ),
        clock=clock,
        stream_total_timeout=5.0,
    )
    router.attach_runtime(user_id=7, health=health, lanes=lanes, catalog=catalog)
    return router, health, recorder, clock


def make_relay(sink: FakeSink, **kwargs) -> StreamRelay:
    return StreamRelay(
        send_headers=sink.send_headers,
        write=sink.write,
        flush=sink.flush,
        hold_after=None,
        **kwargs,
    )


# ---------- SSE 解析与 chunk 判定 ----------


def test_iter_openai_chunks_parses_sse_comments_multiline_data_and_done() -> None:
    lines = [
        b": keep-alive\r\n",
        b"\r\n",
        b"data: {\"choices\":[{\"delta\":{\"role\":\"assistant\"}}]}\r\n\r\n",
        b"event: message\n",
        b"data: {\"choices\":\n",
        b"data: [{\"delta\":{\"content\":\"hi\"}}]}\n\n",
        b"data: [DONE]\n\n",
        b"data: {\"choices\":[{\"delta\":{\"content\":\"ignored\"}}]}\n\n",
    ]
    chunks = list(iter_openai_chunks(lines))
    assert len(chunks) == 2
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chunks[1]["choices"][0]["delta"]["content"] == "hi"
    assert list(iter_sse_events(["data: a\n\n", "data: b\n\n"])) == ["a", "b"]
    pairs = list(iter_sse_messages(["event: custom\n", "data: x\n\n"]))
    assert pairs == [("custom", "x")]


def test_iter_openai_chunks_classifies_errors_and_interruptions() -> None:
    with pytest.raises(ProviderError) as excinfo:
        list(iter_openai_chunks([b"data: not-json\n\n"]))
    assert excinfo.value.kind == "bad_response"

    with pytest.raises(ProviderError) as excinfo:
        list(
            iter_openai_chunks(
                [
                    b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n',
                    b"data: {broken\n\n",
                ]
            )
        )
    assert excinfo.value.kind == "stream_interrupted"

    with pytest.raises(ProviderError) as excinfo:
        list(
            iter_openai_chunks(
                [
                    b'event: error\n',
                    b'data: {"error":{"message":"maximum context length exceeded","status":400}}\n\n',
                ]
            )
        )
    assert excinfo.value.kind == "context_overflow"

    with pytest.raises(ProviderError) as excinfo:
        list(iter_openai_chunks([b'data: {"error":{"message":"insufficient quota"}}\n\n']))
    assert excinfo.value.kind == "quota"

    def broken_before():
        raise OSError("reset")
        yield b""

    with pytest.raises(ProviderError) as excinfo:
        list(iter_openai_chunks(broken_before()))
    assert excinfo.value.kind == "network"

    def broken_after():
        yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        raise OSError("reset")

    with pytest.raises(ProviderError) as excinfo:
        list(iter_openai_chunks(broken_after()))
    assert excinfo.value.kind == "stream_interrupted"


def test_meaningful_chunk_and_usage_extraction() -> None:
    assert not meaningful_chunk(role_chunk())
    assert not meaningful_chunk({"choices": [{"delta": {}}]})
    assert not meaningful_chunk({"choices": [{"delta": {"content": ""}}]})
    assert meaningful_chunk(usage_chunk())
    assert meaningful_chunk(content_chunk("x"))
    assert meaningful_chunk({"choices": [{"delta": {"reasoning_content": "think"}}]})
    assert meaningful_chunk({"choices": [{"delta": {"tool_calls": [{"id": "1"}]}}]})
    assert meaningful_chunk({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    assert meaningful_delta(content_chunk("x")) is True
    assert usage_only_chunk(usage_chunk())
    assert not usage_only_chunk(content_chunk("x"))
    assert extract_usage(usage_chunk()) == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }
    assert extract_usage({"choices": []}) is None
    assert extract_finish_reason(content_chunk("x", "length")) == "length"
    assert extract_finish_reason(role_chunk()) == ""


# ---------- StreamRelay 提交点 / 心跳 / 错误帧 ----------


def test_stream_relay_buffers_until_commit_rewrites_chunks_and_finishes_once() -> None:
    sink = FakeSink()
    relay = StreamRelay(
        send_headers=sink.send_headers,
        write=sink.write,
        flush=sink.flush,
        hold_after=None,
        emit_usage_to_client=False,
    )
    cand = candidate()
    relay.send(role_chunk("held"))
    relay.hold_chunk({"choices": [{"delta": {"content": ""}}]})
    assert sink.headers is None and sink.frames == []
    assert relay.committed is False and relay.headers_sent is False

    relay.commit(cand)
    assert sink.header_count == 1
    assert sink.headers["Content-Type"].startswith("text/event-stream")
    assert sink.headers["Cache-Control"] == "no-cache, no-transform"
    assert relay.committed is True and relay.headers_sent is True
    assert len(decode_sink(sink)) == 2  # 两个占位 chunk 在提交时一起冲刷

    relay.send(content_chunk("hello", "stop"))
    relay.send_usage(usage_chunk())
    relay.finish()
    relay.finish()
    relay.send(content_chunk("late"))

    events = decode_sink(sink)
    assert events[-1] == "[DONE]"
    assert events.count("[DONE]") == 1
    payload_chunks = [event for event in events if isinstance(event, dict)]
    assert len(payload_chunks) == 3  # held role + held empty + hello；usage 被隐藏
    assert all(chunk["object"] == "chat.completion.chunk" for chunk in payload_chunks)
    assert all(chunk["provider"] == "zhipu" and chunk["model"] == "custom-a" for chunk in payload_chunks)
    assert len({chunk["id"] for chunk in payload_chunks}) == 1
    assert payload_chunks[0]["upstream_marker"] == "held"
    assert payload_chunks[2]["choices"][0]["delta"]["content"] == "hello"
    assert sink.flushes >= 4  # 每个事件一次 flush + headers


def test_stream_relay_usage_forwarded_only_when_requested() -> None:
    sink = FakeSink()
    relay = make_relay(sink, emit_usage_to_client=True)
    relay.commit(candidate())
    relay.send_usage(usage_chunk())
    relay.finish()
    events = decode_sink(sink)
    assert events[-1] == "[DONE]"
    assert events[0]["usage"]["total_tokens"] == 18


def test_stream_relay_fail_writes_sse_error_and_abort_writes_nothing() -> None:
    sink = FakeSink()
    relay = make_relay(sink)
    relay.fail(502, "upstream broke", "stream_interrupted")
    relay.finish()
    events = decode_sink(sink)
    assert sink.headers is not None
    assert events[0]["error"]["message"] == "upstream broke"
    assert events[0]["error"]["code"] == "stream_interrupted"
    assert events[0]["error"]["type"] == "server_error"
    assert events[1] == "[DONE]"

    sink2 = FakeSink()
    relay2 = make_relay(sink2)
    relay2.abort()
    relay2.finish()
    assert sink2.headers is None and sink2.frames == []


def test_stream_relay_write_failure_marks_disconnected_and_raises() -> None:
    sink = FakeSink(fail_write=True)
    relay = make_relay(sink)
    relay.commit(candidate())
    assert relay.client_alive() is True
    with pytest.raises(ClientDisconnected):
        relay.send(content_chunk("x"))
    assert relay.client_alive() is False
    assert relay.disconnected is True
    # 断开后 fail/finish 不再抛错也不再写
    relay.fail(502, "err", "server")
    relay.finish()
    assert sink.frames == []


def test_stream_relay_heartbeat_sends_keepalive_after_hold_then_stops_on_commit() -> None:
    sink = FakeSink()
    relay = StreamRelay(
        send_headers=sink.send_headers,
        write=sink.write,
        flush=sink.flush,
        hold_after=0.02,
        keepalive_every=0.02,
    )
    relay.start_clock()
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if sink.headers is not None and any(b": keep-alive" in frame for frame in sink.snapshot()):
            break
        time.sleep(0.01)
    else:
        pytest.fail("heartbeat did not send keep-alive")

    relay.commit(candidate())
    relay.send(content_chunk("late"))
    relay.finish()
    time.sleep(0.08)
    frames_after_finish = sink.snapshot()
    keepalives = sum(1 for frame in frames_after_finish if frame == KEEPALIVE_FRAME)
    assert keepalives >= 1
    assert sink.header_count == 1
    events = decode_sink(sink)
    assert events[-1] == "[DONE]"
    assert any(isinstance(e, dict) and e["choices"][0]["delta"]["content"] == "late" for e in events)
    # 结束后不再继续心跳
    time.sleep(0.06)
    assert sum(1 for frame in sink.snapshot() if frame == KEEPALIVE_FRAME) == keepalives
    assert b"".join(frames_after_finish).endswith(DONE_FRAME)


# ---------- route_stream 提交前切换 / 提交后失败 / 断连 ----------


def test_route_stream_precommit_failure_discards_held_and_switches_candidate() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    scripts = {
        c1.key: [
            [
                role_chunk("from-c1"),
                ProviderError("upstream reset", kind="stream_interrupted"),
            ]
        ],
        c2.key: [
            [
                role_chunk("from-c2"),
                content_chunk("hello"),
                content_chunk(" world"),
                content_chunk("", "stop"),
                usage_chunk(),
            ]
        ],
    }
    router, health, recorder, _ = make_stream_router([c1, c2], scripts, clock=clock)
    sink = FakeSink()
    relay = make_relay(sink)

    result = router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    assert result.streamed is True
    assert result.failed is False
    assert result.provider == "groq" and result.model == "custom-b"
    assert result.finish_reason == "stop"
    assert result.prompt_tokens == 11 and result.completion_tokens == 7 and result.total_tokens == 18
    assert result.committed is True and result.committed_key == c2.key
    assert [key for key, _ in recorder] == [c1.key, c2.key]

    assert result.attempts[0]["status"] == "error"
    assert result.attempts[0]["error_kind"] == "stream_interrupted"
    assert result.attempts[0]["committed"] is False
    assert result.attempts[0]["first_token_ms"] == 0
    assert result.attempts[0]["rest_until"] == clock.now + 15.0
    assert result.attempts[1]["status"] == "success"
    assert result.attempts[1]["committed"] is True
    assert result.attempts[1]["rest_until"] is None
    assert health.describe(7, c1.key).rest_until == clock.now + 15.0
    assert health.rest_until(7, c2.key) is None
    assert router.preferred_key == c2.key

    assert sink.header_count == 1
    events = decode_sink(sink)
    assert events[-1] == "[DONE]"
    chunks = [event for event in events if isinstance(event, dict)]
    texts = [chunk["choices"][0]["delta"].get("content", "") for chunk in chunks]
    assert "".join(texts) == "hello world"
    markers = [chunk.get("upstream_marker") for chunk in chunks]
    assert "from-c1" not in markers
    assert markers[0] == "from-c2"


def test_route_stream_postcommit_failure_writes_error_and_does_not_switch() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    scripts = {
        c1.key: [[content_chunk("partial"), ProviderError("reset mid-stream", kind="stream_interrupted")]],
        c2.key: [[content_chunk("must-not-appear")]],
    }
    router, health, recorder, _ = make_stream_router([c1, c2], scripts, clock=clock)
    router.set_preferred_key(c1.key)
    sink = FakeSink()
    relay = make_relay(sink)

    result = router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    assert result.failed is True
    assert result.committed is True and result.committed_key == c1.key
    assert result.error_kind == "stream_interrupted"
    assert result.streamed is True and result.first_token_ms >= 0
    assert [key for key, _ in recorder] == [c1.key]
    assert len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt["status"] == "error"
    assert attempt["committed"] is True
    assert attempt["rest_until"] == clock.now + 15.0
    assert health.rest_until(7, c1.key) == clock.now + 15.0
    assert health.describe(7, c2.key).fail_count == 0
    assert router.preferred_key is None

    events = decode_sink(sink)
    assert events[-1] == "[DONE]"
    assert events[-2]["error"]["code"] == "stream_interrupted"
    assert sum(1 for event in events if event == "[DONE]") == 1
    payload_texts = [
        e["choices"][0]["delta"].get("content", "")
        for e in events
        if isinstance(e, dict) and "choices" in e
    ]
    assert "".join(payload_texts) == "partial"


def test_route_stream_client_disconnect_does_not_cooldown_candidate() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    scripts = {c1.key: [[content_chunk("a"), content_chunk("b")]], c2.key: [[content_chunk("nope")]]}
    router, health, recorder, _ = make_stream_router([c1, c2], scripts, clock=clock)
    sink = FakeSink(fail_write=True)
    relay = make_relay(sink)

    result = router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    assert result.failed is True
    assert result.error_kind == "client_disconnect"
    assert result.committed is True
    assert [key for key, _ in recorder] == [c1.key]
    attempt = result.attempts[0]
    assert attempt["status"] == "error"
    assert attempt["error_kind"] == "client_disconnect"
    assert attempt["committed"] is True
    assert attempt["rest_until"] is None
    state = health.describe(7, c1.key)
    assert state.rest_until is None
    assert state.failure_streak == 0
    assert state.fail_count == 0
    assert relay.disconnected is True
    assert not any(event == "[DONE]" for event in decode_sink(sink))


def test_route_stream_all_precommit_failures_raise_exhausted_without_headers() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    scripts = {
        c1.key: [ProviderError("down", kind="server")],
        c2.key: [ProviderError("still down", kind="server")],
    }
    router, health, recorder, _ = make_stream_router([c1, c2], scripts, clock=clock)
    sink = FakeSink()
    relay = make_relay(sink)

    with pytest.raises(AllModelsExhaustedError) as excinfo:
        router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    exc = excinfo.value
    assert exc.headers_sent is False
    assert [a["error_kind"] for a in exc.attempts] == ["server", "server"]
    assert all(a["rest_until"] is not None for a in exc.attempts)
    assert sink.headers is None and sink.frames == []
    assert relay.finished is True
    assert len(recorder) == 2


def test_route_stream_non_failover_error_rejected_before_headers() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    scripts = {
        c1.key: [ProviderError("bad request", status=400, kind="invalid_request")],
        c2.key: [[content_chunk("nope")]],
    }
    router, health, recorder, _ = make_stream_router([c1, c2], scripts, clock=clock)
    sink = FakeSink()
    relay = make_relay(sink)

    with pytest.raises(RequestRejectedError) as excinfo:
        router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    assert excinfo.value.policy.kind == "invalid_request"
    assert excinfo.value.policy.client_http_status == 400
    assert len(recorder) == 1
    assert health.rest_until(7, c1.key) is None
    assert sink.headers is None and sink.frames == []


def test_route_stream_overflow_before_and_after_commit() -> None:
    clock = FakeClock()
    c1 = candidate("zhipu", "custom-a")
    c2 = candidate("groq", "custom-b")
    overflow = ProviderError("maximum context length", status=400, kind="context_overflow")
    scripts = {c1.key: [overflow], c2.key: [overflow]}
    router, health, _, _ = make_stream_router([c1, c2], scripts, clock=clock)
    relay = make_relay(FakeSink())
    with pytest.raises(RequestRejectedError) as excinfo:
        router.route_stream([{"role": "user", "content": "hi"}], relay=relay)
    assert excinfo.value.policy.code == "context_length_exceeded"
    assert health.rest_until(7, c1.key) is None

    # 提交后遇到 overflow：按提交后失败处理（写 SSE error，不切换、不冷却）
    c3 = candidate("zhipu", "custom-c")
    c4 = candidate("groq", "custom-d")
    scripts2 = {
        c3.key: [[content_chunk("part"), overflow]],
        c4.key: [[content_chunk("never")]],
    }
    router2, health2, recorder2, _ = make_stream_router([c3, c4], scripts2, clock=clock)
    sink2 = FakeSink()
    result = router2.route_stream(
        [{"role": "user", "content": "hi"}], relay=make_relay(sink2, emit_usage_to_client=False)
    )
    assert result.failed is True and result.committed is True
    assert result.error_kind == "context_overflow"
    assert len(recorder2) == 1
    assert health2.rest_until(7, c3.key) is None
    events = decode_sink(sink2)
    assert events[-2]["error"]["code"] == "context_overflow"
    assert events[-1] == "[DONE]"


# ---------- OpenAICompatibleProvider 流式 ----------


def _http_error(status: int, body: bytes, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(
        "http://upstream.test/v1/chat/completions",
        status,
        f"HTTP {status}",
        message,
        io.BytesIO(body),
    )


def test_openai_provider_streams_and_falls_back_when_stream_options_rejected() -> None:
    calls: list[dict] = []
    sse = (
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}\n\n'
        b"data: [DONE]\n\n"
    )

    def fake_open(request, timeout):
        payload = json.loads(request.data)
        calls.append(payload)
        if len(calls) == 1:
            raise _http_error(
                400, b'{"error":{"message":"Unknown parameter: stream_options"}}'
            )
        return io.BytesIO(sse)

    provider = OpenAICompatibleProvider(
        base_url="http://upstream.test/v1", api_key="k", model="m", timeout=12
    )
    with patch("urllib.request.urlopen", fake_open):
        chunks = list(
            provider.stream_with_options([{"role": "user", "content": "hi"}], {"max_tokens": 64})
        )
    assert [chunk["choices"][0]["delta"].get("content") for chunk in chunks[:2]] == [None, "hi"]
    assert chunks[-1]["usage"]["total_tokens"] == 3
    assert len(calls) == 2
    assert calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert calls[0]["max_tokens"] == 64
    assert "stream_options" not in calls[1] and calls[1]["stream"] is True
    assert calls[1]["max_tokens"] == 64


def test_openai_provider_stream_does_not_fallback_for_other_400_and_classifies_http_errors() -> None:
    calls: list[dict] = []

    def fake_open(request, timeout):
        calls.append(json.loads(request.data))
        raise _http_error(400, b'{"error":{"message":"messages is required"}}')

    provider = OpenAICompatibleProvider(base_url="http://upstream.test/v1", api_key="k", model="m")
    with patch("urllib.request.urlopen", fake_open):
        with pytest.raises(ProviderError) as excinfo:
            list(provider.stream_with_options([{"role": "user", "content": "hi"}], {}))
    assert excinfo.value.kind == "invalid_request"
    assert excinfo.value.status == 400
    assert len(calls) == 1

    def rate_limited(request, timeout):
        raise _http_error(
            429,
            b'{"error":{"message":"too many requests"}}',
            {"Retry-After": "7"},
        )

    with patch("urllib.request.urlopen", rate_limited):
        with pytest.raises(ProviderError) as excinfo:
            list(provider.stream_with_options([{"role": "user", "content": "hi"}], {}))
    policy = classify_exception(excinfo.value)
    assert policy.kind == "rate_limit"
    assert policy.retry_after == 7.0

    def urlerror(request, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    with patch("urllib.request.urlopen", urlerror):
        with pytest.raises(ProviderError) as excinfo:
            list(provider.stream_with_options([{"role": "user", "content": "hi"}], {}))
    assert excinfo.value.kind == "timeout"


def test_openai_provider_default_stream_not_supported_on_base_provider() -> None:
    from ai_model_assistant.providers.base import Provider

    class Minimal(Provider):
        def complete(self, messages):
            raise AssertionError

    p = Minimal(base_url="http://x", api_key="", model="m")
    with pytest.raises(ProviderError) as excinfo:
        list(p.stream_with_options([{"role": "user", "content": "hi"}], {}))
    assert excinfo.value.kind == "unsupported"
