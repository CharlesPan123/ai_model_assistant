import http.cookiejar
import json
import threading
import urllib.error
import urllib.request

import pytest
from http.server import ThreadingHTTPServer

from ai_model_assistant.model_router import ModelRouter
from ai_model_assistant.providers.base import ChatMessage, ChatResult, Provider, ProviderError
from ai_model_assistant.providers.registry import ModelCandidate
from ai_model_assistant.server import AppContext, make_handler


class HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, method: str, path: str, body=None, headers: dict | None = None):
        data = None
        request_headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=request_headers, method=method
        )
        try:
            with self.opener.open(req, timeout=10) as response:
                status = response.status
                raw = response.read().decode("utf-8")
                response_headers = dict(response.headers)
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8")
            response_headers = dict(exc.headers)
        payload = json.loads(raw) if raw else None
        return status, response_headers, payload


@pytest.fixture()
def server_env(mysql_config, mysql_conn):
    received: list[tuple[str, list[ChatMessage]]] = []

    class FakeProvider(Provider):
        def __init__(self, candidate: ModelCandidate) -> None:
            super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
            self.candidate = candidate

        def complete(self, messages: list[ChatMessage]) -> ChatResult:
            received.append((self.candidate.key, [dict(m) for m in messages]))
            if self.candidate.provider == "zhipu":
                raise ProviderError("免费额度已用完", status=429, kind="quota")
            return ChatResult(
                content=f"echo[{self.candidate.model}]: {messages[-1]['content']}",
                model=self.candidate.model,
                finish_reason="stop",
                prompt_tokens=5,
                completion_tokens=7,
                total_tokens=12,
            )

    zhipu = ModelCandidate(
        provider="zhipu",
        provider_name="智谱 BigModel",
        model="glm-4-flash",
        base_url="http://fake.test/v1",
        api_key="k1",
    )
    groq = ModelCandidate(
        provider="groq",
        provider_name="Groq",
        model="llama-free",
        base_url="http://fake.test/v1",
        api_key="k2",
    )
    router = ModelRouter([zhipu, groq], provider_factory=FakeProvider, exhausted_cooldown=1800)
    app = AppContext(db_config=mysql_config, router=router, static_dir=None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base_url, router, received
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_health_and_auth_flow(server_env) -> None:
    base_url, _, _ = server_env
    client = HttpClient(base_url)

    status, _, payload = client.request("GET", "/api/health")
    assert status == 200 and payload["status"] == "ok"

    status, _, _ = client.request("GET", "/api/auth/me")
    assert status == 401

    # 第一个注册用户成为管理员，并自动登录（HttpOnly Cookie）
    status, headers, payload = client.request(
        "POST", "/api/auth/register", {"username": "alice", "password": "secret123"}
    )
    assert status == 201
    assert payload["user"]["is_admin"] is True
    set_cookie = headers.get("Set-Cookie", "")
    assert "session=" in set_cookie and "HttpOnly" in set_cookie

    status, _, payload = client.request("GET", "/api/auth/me")
    assert status == 200 and payload["user"]["username"] == "alice"

    status, _, payload = client.request(
        "POST", "/api/auth/register", {"username": "alice", "password": "secret123"}
    )
    assert status == 409 and "已存在" in payload["error"]

    status, _, payload = client.request(
        "POST", "/api/auth/register", {"username": "ab", "password": "secret123"}
    )
    assert status == 400

    status, _, _ = client.request("POST", "/api/auth/logout")
    assert status == 200
    status, _, _ = client.request("GET", "/api/auth/me")
    assert status == 401

    status, _, payload = client.request(
        "POST", "/api/auth/login", {"username": "alice", "password": "wrong-pass"}
    )
    assert status == 401 and payload["error"] == "用户名或密码错误"

    status, _, payload = client.request(
        "POST", "/api/auth/login", {"username": "alice", "password": "secret123"}
    )
    assert status == 200 and payload["user"]["is_admin"] is True

    status, _, payload = client.request("GET", "/api/auth/me")
    assert status == 200 and payload["user"]["username"] == "alice"


def test_keys_chat_failover_context_and_stats(server_env) -> None:
    base_url, router, received = server_env
    admin = HttpClient(base_url)

    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})

    status, _, payload = admin.request("POST", "/api/keys", {"name": "客服机器人"})
    assert status == 201
    raw_key = payload["key"]
    key_id = payload["item"]["id"]
    assert raw_key.startswith("sk-aima-")
    assert raw_key not in payload["item"]["key"]

    status, _, payload = admin.request("GET", "/api/keys")
    assert status == 200
    assert len(payload["keys"]) == 1
    assert payload["keys"][0]["name"] == "客服机器人"
    assert payload["keys"][0]["owner"] == "alice"

    auth_headers = {"Authorization": f"Bearer {raw_key}"}

    # 未带 / 带错误 Key 调用统一接口
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert status == 401
    assert payload["error"]["code"] == "invalid_api_key"

    # 第一次调用：zhipu 额度耗尽 → 自动切换到 groq，并保持上下文
    messages = [{"role": "user", "content": "你好"}]
    status, headers, payload = admin.request(
        "POST", "/v1/chat/completions", {"model": "auto", "messages": messages}, auth_headers
    )
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert payload["provider"] == "groq"
    assert payload["model"] == "llama-free"
    assert payload["choices"][0]["message"]["content"] == "echo[llama-free]: 你好"
    assert payload["usage"]["total_tokens"] == 12
    assert received[0][0] == "zhipu:glm-4-flash"
    assert received[1][0] == "groq:llama-free"
    assert received[0][1] == received[1][1] == messages

    # 第二次调用：带上第一轮回复作为上下文，zhipu 冷却中，直接走 groq
    messages2 = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "echo[llama-free]: 你好"},
        {"role": "user", "content": "继续"},
    ]
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": messages2}, auth_headers
    )
    assert status == 200
    assert payload["provider"] == "groq"
    assert received[2][1] == messages2
    assert len(received) == 3  # 第二次没有再调用处于冷却中的 zhipu

    # /v1/models
    status, _, payload = admin.request("GET", "/v1/models", headers=auth_headers)
    assert status == 200
    assert {m["id"] for m in payload["data"]} == {"glm-4-flash", "llama-free"}

    # 无效 messages 也会记录失败调用
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": []}, auth_headers
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_messages"

    # 渠道状态
    status, _, payload = admin.request("GET", "/api/providers")
    assert status == 200
    assert payload["total"] == 2 and payload["available"] == 1
    statuses = {m["provider"]: m["status"] for m in payload["models"]}
    assert statuses == {"zhipu": "cooldown", "groq": "available"}
    assert payload["known_providers"]

    # 管理员查看自己的统计
    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    assert stats["totals"]["requests"] == 3
    assert stats["totals"]["success"] == 2
    assert stats["totals"]["failed"] == 1
    assert stats["totals"]["failover_count"] == 2
    assert stats["totals"]["total_tokens"] == 24
    assert [p["model"] for p in stats["by_provider"]] == ["llama-free"]
    assert stats["by_provider"][0]["provider_name"] == "Groq"
    assert stats["by_key"][0]["name"] == "客服机器人"
    assert stats["by_key"][0]["requests"] == 3
    assert stats["by_key"][0]["last_used_at"] is not None
    assert stats["recent"][0]["status"] == "failed"
    assert stats["recent"][0]["key_name"] == "客服机器人"
    assert stats["by_user"][0]["username"] == "alice"

    # 第二个用户（普通用户）：只能看自己的数据、不能看全部、不能删他人 Key
    bob = HttpClient(base_url)
    status, _, payload = bob.request(
        "POST", "/api/auth/register", {"username": "bob", "password": "secret456"}
    )
    assert status == 201 and payload["user"]["is_admin"] is False

    status, _, payload = bob.request("GET", "/api/stats?scope=all")
    assert status == 403

    status, _, stats_bob = bob.request("GET", "/api/stats")
    assert status == 200 and stats_bob["totals"]["requests"] == 0

    status, _, payload = bob.request("DELETE", f"/api/keys/{key_id}")
    assert status == 403

    status, _, keys_bob = bob.request("GET", "/api/keys")
    assert status == 200 and keys_bob["keys"] == []

    # 管理员可以看到全部用户的统计和 Key
    status, _, stats_all = admin.request("GET", "/api/stats?scope=all")
    assert status == 200 and stats_all["totals"]["requests"] == 3

    status, _, payload = admin.request("DELETE", f"/api/keys/{key_id}")
    assert status == 200
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": messages}, auth_headers
    )
    assert status == 401 and payload["error"]["code"] == "invalid_api_key"


def test_all_models_unavailable_returns_503_and_logs(server_env) -> None:
    base_url, router, _ = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    _, _, payload = admin.request("POST", "/api/keys", {"name": "k1"})
    headers = {"Authorization": f"Bearer {payload['key']}"}

    # 让两个渠道都失败
    from ai_model_assistant.providers.base import ProviderError

    def always_fail(candidate):
        class Failing(Provider):
            def complete(self, messages):
                raise ProviderError("额度用完", status=429, kind="quota")

        return Failing(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)

    router._factory = always_fail  # noqa: SLF001

    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}, headers
    )
    assert status == 503
    assert payload["error"]["code"] == "all_models_exhausted"
    assert len(payload["attempts"]) == 2

    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    assert stats["totals"]["requests"] == 1 and stats["totals"]["failed"] == 1
    assert stats["totals"]["failover_count"] == 1
    assert "耗尽" in stats["recent"][0]["error"]
