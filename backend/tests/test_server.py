import http.cookiejar
import json
import threading
import urllib.error
import urllib.request

import pytest
from http.server import ThreadingHTTPServer

from ai_model_assistant import api_keys, auth, db, usage
from ai_model_assistant.model_router import ModelRouter
from ai_model_assistant.providers.base import ChatMessage, ChatResult, Provider, ProviderError
from ai_model_assistant.providers.registry import ModelCandidate
from ai_model_assistant.server import (
    AppContext,
    _finish_usage_log,
    _persist_usage_log,
    make_handler,
)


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
    state = {"fail_all": False, "image_unsupported_all": False}

    class FakeProvider(Provider):
        def __init__(self, candidate: ModelCandidate) -> None:
            super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
            self.candidate = candidate

        def complete(self, messages: list[ChatMessage]) -> ChatResult:
            received.append((self.candidate.key, [dict(m) for m in messages]))
            if state["fail_all"] or self.candidate.provider == "zhipu":
                raise ProviderError("免费额度已用完", status=429, kind="quota")
            return ChatResult(
                content=f"echo[{self.candidate.model}]: {messages[-1]['content']}",
                model=self.candidate.model,
                finish_reason="stop",
                prompt_tokens=5,
                completion_tokens=7,
                total_tokens=12,
            )

        def stream_with_options(self, messages: list[ChatMessage], options: dict):
            received.append((self.candidate.key, [dict(m) for m in messages]))
            if state["fail_all"] or self.candidate.provider == "zhipu":
                raise ProviderError("免费额度已用完", status=429, kind="quota")
            yield {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}
            yield {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": f"echo[{self.candidate.model}]: {messages[-1]['content']}"},
                    }
                ]
            }
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            yield {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}}

    class FakeImageProvider(Provider):
        def __init__(self, candidate: ModelCandidate) -> None:
            super().__init__(base_url=candidate.base_url, api_key=candidate.api_key, model=candidate.model)
            self.candidate = candidate

        def complete(self, messages: list[ChatMessage]) -> ChatResult:
            received.append((self.candidate.key, [dict(m) for m in messages]))
            if (
                state["fail_all"]
                or state["image_unsupported_all"]
                or self.candidate.provider == "zhipu"
            ):
                raise ProviderError("该模型不支持生图", status=404, kind="unsupported")
            return ChatResult(
                content=f"![生成的图片](https://example.test/{self.candidate.model}.png)",
                model=self.candidate.model,
                finish_reason="stop",
            )

    def make_router(candidates: list[ModelCandidate]) -> ModelRouter:
        return ModelRouter(
            candidates,
            provider_factory=FakeProvider,
            image_provider_factory=FakeImageProvider,
        )

    app = AppContext(db_config=mysql_config, router_factory=make_router, static_dir=None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base_url, state, received
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def configure_provider(client: HttpClient, provider: str, payload: dict) -> None:
    status, _, response = client.request("PUT", f"/api/provider-configs/{provider}", payload)
    assert status == 200, response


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
    base_url, state, received = server_env
    admin = HttpClient(base_url)

    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})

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

    # 第二次调用：带上第一轮回复作为上下文，groq 已在成功缓存中，直接命中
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
    assert len(received) == 3  # 第二次直接命中缓存的 groq，没有再调用 zhipu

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

    # 非法 JSON 请求同样留痕（认证通过后的每一次请求都记录）
    bad_req = urllib.request.Request(
        base_url + "/v1/chat/completions",
        data=b"{not json",
        headers={"Content-Type": "application/json", **auth_headers},
        method="POST",
    )
    try:
        admin.opener.open(bad_req, timeout=10)
        raise AssertionError("非法 JSON 应返回 400")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400

    # 渠道状态
    status, _, payload = admin.request("GET", "/api/providers")
    assert status == 200
    assert payload["total"] == 2 and payload["available"] == 2
    statuses = {m["provider"]: m["status"] for m in payload["models"]}
    assert statuses == {"zhipu": "available", "groq": "available"}
    assert payload["known_providers"]
    provider_cards = {p["id"]: p for p in payload["known_providers"]}
    assert provider_cards["zhipu"]["website"].startswith("https://")
    assert provider_cards["zhipu"]["configured"] is True
    assert provider_cards["groq"]["configured"] is True
    assert provider_cards["deepseek"]["configured"] is False

    # 管理员查看自己的统计
    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    # 2 次成功 + 无效 messages + 非法 JSON = 4 次，全部留痕
    assert stats["totals"]["requests"] == 4
    assert stats["totals"]["success"] == 2
    assert stats["totals"]["failed"] == 2
    # 首次调用 1 次真实失败切换；第二次直接命中缓存的 groq，不计切换
    assert stats["totals"]["failover_count"] == 1
    assert stats["totals"]["total_tokens"] == 24
    assert [p["model"] for p in stats["by_provider"]] == ["llama-free"]
    assert stats["by_provider"][0]["provider_name"] == "Groq"
    assert stats["by_key"][0]["name"] == "客服机器人"
    assert stats["by_key"][0]["requests"] == 4
    assert stats["by_key"][0]["last_used_at"] is not None
    assert stats["recent"][0]["status"] == "failed"
    assert stats["recent"][0]["key_name"] == "客服机器人"
    assert stats["by_user"][0]["username"] == "alice"

    # 第二个用户（普通用户）：同样可以配置自己的厂商；只能看自己的数据、不能用管理员权限跨账户访问
    bob = HttpClient(base_url)
    status, _, payload = bob.request(
        "POST", "/api/auth/register", {"username": "bob", "password": "secret456"}
    )
    assert status == 201 and payload["user"]["is_admin"] is False

    # scope=all 也不会泄露其他用户数据，只返回 bob 自己的统计
    status, _, payload = bob.request("GET", "/api/stats?scope=all")
    assert status == 200 and payload["totals"]["requests"] == 0

    status, _, stats_bob = bob.request("GET", "/api/stats")
    assert status == 200 and stats_bob["totals"]["requests"] == 0

    # bob 看不到 alice 的厂商配置、模型渠道和 API Key
    status, _, payload = bob.request("GET", "/api/provider-configs")
    assert status == 200
    assert all(p["has_key"] is False for p in payload["providers"])
    status, _, payload = bob.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 0
    status, _, keys_bob = bob.request("GET", "/api/keys")
    assert status == 200 and keys_bob["keys"] == []

    # bob 可以添加自己的厂商，且不影响 alice
    configure_provider(bob, "zhipu", {"api_key": "bob-key-9999", "models": "glm-4-air"})
    status, _, payload = bob.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 1
    assert [(m["provider"], m["model"]) for m in payload["models"]] == [("zhipu", "glm-4-air")]
    status, _, payload = admin.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 2
    assert [(m["provider"], m["model"]) for m in payload["models"]] == [
        ("zhipu", "glm-4-flash"),
        ("groq", "llama-free"),
    ]

    # bob 创建自己的 Key；alice（管理员）也看不到、删不掉 bob 的数据
    status, _, bob_key_payload = bob.request("POST", "/api/keys", {"name": "bob-key"})
    assert status == 201
    bob_key_id = bob_key_payload["item"]["id"]
    status, _, payload = admin.request("GET", "/api/keys")
    assert status == 200 and [k["id"] for k in payload["keys"]] == [key_id]
    status, _, payload = admin.request("DELETE", f"/api/keys/{bob_key_id}")
    assert status == 403
    status, _, payload = bob.request("DELETE", f"/api/keys/{key_id}")
    assert status == 403
    status, _, stats_admin_all = admin.request("GET", "/api/stats?scope=all")
    assert status == 200 and stats_admin_all["totals"]["requests"] == 4

    status, _, payload = admin.request("DELETE", f"/api/keys/{key_id}")
    assert status == 200
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": messages}, auth_headers
    )
    assert status == 401 and payload["error"]["code"] == "invalid_api_key"


def test_image_intent_discovers_capability_and_fails_over(server_env, mysql_conn) -> None:
    """生图能力由厂商决定：无需 image: 标记，按顺序逐个模型尝试，生成不了自动换下一个。"""
    from ai_model_assistant import router_state

    base_url, _, received = server_env
    admin = HttpClient(base_url)
    status, _, registered = admin.request(
        "POST", "/api/auth/register", {"username": "alice", "password": "secret123"}
    )
    assert status == 201
    user_id = registered["user"]["id"]
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})

    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "image-auto"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "画一只橘猫"}]},
        headers,
    )
    assert status == 200
    assert payload["provider"] == "groq"
    assert payload["model"] == "llama-free"
    assert (
        "[生成的图片](https://example.test/llama-free.png)"
        in payload["choices"][0]["message"]["content"]
    )
    # zhipu 被厂商判定不支持生图 → 自动切换 groq
    assert [key for key, _ in received] == ["zhipu:glm-4-flash", "groq:llama-free"]
    # 生图成功缓存单独落库，不写入聊天成功缓存
    assert router_state.load_image_preferred(mysql_conn, user_id) == "groq:llama-free"
    assert router_state.load_preferred(mysql_conn, user_id) is None

    status, _, providers = admin.request("GET", "/api/providers")
    assert status == 200
    assert "image_available" not in providers
    assert [m["id"] for m in admin.request("GET", "/v1/models", headers=headers)[2]["data"]] == [
        "glm-4-flash",
        "llama-free",
    ]

    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    attempts = stats["recent"][0]["attempts"]
    assert [(a["model"], a["status"], a["error_kind"]) for a in attempts] == [
        ("glm-4-flash", "error", "image_unsupported"),
        ("llama-free", "success", ""),
    ]

    # 后续生图直接命中生图缓存 groq，不再从 zhipu 重试
    received.clear()
    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "画一只小狗"}]},
        headers,
    )
    assert status == 200 and payload["model"] == "llama-free"
    assert [key for key, _ in received] == ["groq:llama-free"]


def test_multimodal_message_routes_to_chat_with_image_preserved(server_env) -> None:
    """图文消息走视觉聊天（非生图），image_url 分段原样到达厂商，不被静默删除。"""
    base_url, _, received = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "vision-model"})

    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "vision"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    image_part = {"type": "image_url", "image_url": {"url": "https://example.test/cat.png"}}
    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "画一只猫"},
                        image_part,
                    ],
                }
            ]
        },
        headers,
    )
    assert status == 200
    assert payload["provider"] == "groq"
    # 走的是聊天 provider（echo），不是生图 provider
    assert "echo[" in payload["choices"][0]["message"]["content"]
    # 图片分段完整到达上游，未被删除
    assert received[0][1][-1]["content"] == [
        {"type": "text", "text": "画一只猫"},
        image_part,
    ]


def test_image_intent_all_models_unavailable_returns_503(server_env) -> None:
    base_url, state, _ = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "groq", {"api_key": "k1", "models": "llama-free"})
    state["fail_all"] = True
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "image-fail"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "画一只猫"}]},
        headers,
    )
    assert status == 503
    assert payload["error"]["code"] == "all_models_exhausted"
    # 生图不支持 → 回退聊天 → 聊天也失败；完整明细保留两个阶段，便于客户端定位
    assert [(a["model"], a["status"], a["error_kind"]) for a in payload["attempts"]] == [
        ("llama-free", "error", "image_unsupported"),
        ("llama-free", "error", "quota"),
    ]
    status, _, stats = admin.request("GET", "/api/stats")
    latest = stats["recent"][0]
    attempts = latest["attempts"]
    assert [(a["model"], a["status"], a["error_kind"]) for a in attempts] == [
        ("llama-free", "error", "image_unsupported"),
        ("llama-free", "error", "quota"),
    ]
    # 失败请求同样写上最后尝试的厂商 / 模型，便于看出尝试过哪些模型
    assert latest["provider"] == "groq"
    assert latest["provider_name"] == "Groq"
    assert latest["model"] == "llama-free"


def test_image_unsupported_falls_back_to_chat(server_env, mysql_conn) -> None:
    """所有模型都"不支持生图"时回退按聊天处理，不返回 503（意图误判兜底）。"""
    base_url, state, received = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "groq", {"api_key": "k1", "models": "chat-model"})
    state["image_unsupported_all"] = True
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "fallback"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "画一只猫"}]},
        headers,
    )
    assert status == 200
    # 回退后走聊天 provider（echo），不是生图 provider
    assert "echo[" in payload["choices"][0]["message"]["content"]
    # 先尝试生图失败，再回退聊天成功，两次尝试都记录在下游
    assert [key for key, _ in received] == ["groq:chat-model", "groq:chat-model"]

    status, _, stats = admin.request("GET", "/api/stats")
    attempts = stats["recent"][0]["attempts"]
    assert [(a["model"], a["status"], a["error_kind"]) for a in attempts] == [
        ("chat-model", "error", "image_unsupported"),
        ("chat-model", "success", ""),
    ]


def test_stats_recent_records_pagination(server_env, mysql_conn) -> None:
    """最近调用记录支持分页：默认每页 5 条，支持指定页码 / 每页条数。"""
    base_url, _, _ = server_env
    admin = HttpClient(base_url)
    status, _, payload = admin.request(
        "POST", "/api/auth/register", {"username": "alice", "password": "secret123"}
    )
    assert status == 201
    user_id = payload["user"]["id"]
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "pager"})
    assert status == 201
    key_id = key_payload["item"]["id"]
    for index in range(12):
        usage.log_request(
            mysql_conn,
            user_id=user_id,
            api_key_id=key_id,
            provider="zhipu",
            provider_name="智谱 BigModel",
            model=f"model-{index}",
            status="success",
            duration_ms=100,
            failover_count=0,
            attempts=[],
        )

    status, _, first = admin.request("GET", "/api/stats")
    assert status == 200
    assert first["recent_total"] == 12
    assert first["recent_page"] == 1
    assert first["recent_page_size"] == 5
    assert first["recent_total_pages"] == 3
    assert [item["model"] for item in first["recent"]] == [
        f"model-{index}" for index in range(11, 6, -1)
    ]

    status, _, second = admin.request("GET", "/api/stats?recent_page=2&recent_page_size=5")
    assert status == 200
    assert second["recent_page"] == 2
    assert [item["model"] for item in second["recent"]] == [
        f"model-{index}" for index in range(6, 1, -1)
    ]

    # 页码越界时夹到最后一页
    status, _, last = admin.request("GET", "/api/stats?recent_page=99&recent_page_size=5")
    assert status == 200
    assert last["recent_page"] == 3
    assert [item["model"] for item in last["recent"]] == ["model-1", "model-0"]

    # 非法参数回退默认值（第 1 页、每页 5 条）
    status, _, fallback = admin.request(
        "GET", "/api/stats?recent_page=oops&recent_page_size=oops"
    )
    assert status == 200
    assert fallback["recent_page"] == 1
    assert fallback["recent_page_size"] == 5
    assert len(fallback["recent"]) == 5


def test_admin_user_management_and_disable_login(server_env) -> None:
    base_url, _, _ = server_env
    admin = HttpClient(base_url)
    bob = HttpClient(base_url)

    status, _, payload = admin.request(
        "POST", "/api/auth/register", {"username": "alice", "password": "secret123"}
    )
    assert status == 201 and payload["user"]["is_admin"] is True
    status, _, payload = bob.request(
        "POST", "/api/auth/register", {"username": "bob", "password": "secret456"}
    )
    assert status == 201 and payload["user"]["is_admin"] is False
    bob_id = payload["user"]["id"]

    # 普通用户不能访问用户管理接口
    status, _, payload = bob.request("GET", "/api/admin/users")
    assert status == 403
    status, _, payload = bob.request(
        "PUT", f"/api/admin/users/{bob_id}/disabled", {"disabled": True}
    )
    assert status == 403

    # 管理员可以看到注册用户总数与列表
    status, _, payload = admin.request("GET", "/api/admin/users")
    assert status == 200 and payload["total"] == 2
    assert [u["username"] for u in payload["users"]] == ["alice", "bob"]
    assert all(u["disabled"] is False for u in payload["users"])

    # bob 创建 API Key 并配置自己的渠道，禁用前可正常访问
    status, _, key_payload = bob.request("POST", "/api/keys", {"name": "bob-key"})
    assert status == 201
    bob_headers = {"Authorization": f"Bearer {key_payload['key']}"}
    configure_provider(bob, "zhipu", {"api_key": "bob-key", "models": "glm-4-air"})
    status, _, _ = bob.request("GET", "/v1/models", headers=bob_headers)
    assert status == 200

    # 参数校验与自我保护
    status, _, payload = admin.request(
        "PUT", f"/api/admin/users/{bob_id}/disabled", {"disabled": "yes"}
    )
    assert status == 400
    status, _, payload = admin.request(
        "PUT", "/api/admin/users/1/disabled", {"disabled": True}
    )
    assert status == 400 and "不能禁用" in payload["error"]
    status, _, payload = admin.request(
        "PUT", "/api/admin/users/999999/disabled", {"disabled": True}
    )
    assert status == 404

    # 管理员禁用 bob：登录失败、已有会话失效、API Key 调用也被拒绝
    status, _, payload = admin.request(
        "PUT", f"/api/admin/users/{bob_id}/disabled", {"disabled": True}
    )
    assert status == 200 and payload["item"]["disabled"] is True
    status, _, payload = bob.request("GET", "/api/auth/me")
    assert status == 401
    status, _, payload = bob.request(
        "POST", "/api/auth/login", {"username": "bob", "password": "secret456"}
    )
    assert status == 403 and "禁用" in payload["error"]
    status, _, payload = bob.request("GET", "/v1/models", headers=bob_headers)
    assert status == 401 and payload["error"]["code"] == "invalid_api_key"

    status, _, payload = admin.request("GET", "/api/admin/users")
    users = {u["id"]: u for u in payload["users"]}
    assert users[bob_id]["disabled"] is True

    # 恢复登录后 bob 可重新登录，API Key 也恢复可用
    status, _, payload = admin.request(
        "PUT", f"/api/admin/users/{bob_id}/disabled", {"disabled": False}
    )
    assert status == 200 and payload["item"]["disabled"] is False
    status, _, payload = bob.request(
        "POST", "/api/auth/login", {"username": "bob", "password": "secret456"}
    )
    assert status == 200 and payload["user"]["username"] == "bob"
    status, _, _ = bob.request("GET", "/v1/models", headers=bob_headers)
    assert status == 200


def test_all_models_unavailable_returns_503_and_logs(server_env) -> None:
    base_url, state, _ = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})
    _, _, payload = admin.request("POST", "/api/keys", {"name": "k1"})
    headers = {"Authorization": f"Bearer {payload['key']}"}

    # 让两个渠道都失败
    state["fail_all"] = True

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
    failed = stats["recent"][0]
    assert "耗尽" in failed["error"]
    # 失败日志也记录最后尝试的模型（zhipu 失败后切换到 groq）
    assert failed["provider"] == "groq"
    assert failed["provider_name"] == "Groq"
    assert failed["model"] == "llama-free"
    assert [a["model"] for a in failed["attempts"]] == ["glm-4-flash", "llama-free"]


def test_disabled_provider_is_never_routed_even_after_out_of_band_db_change(
    server_env, mysql_conn
) -> None:
    base_url, _, received = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})
    _, _, key_payload = admin.request("POST", "/api/keys", {"name": "k1"})
    headers = {"Authorization": f"Bearer {key_payload['key']}"}
    messages = {"messages": [{"role": "user", "content": "hi"}]}

    # 正常请求：zhipu 失败后切换到 groq
    status, _, payload = admin.request("POST", "/v1/chat/completions", messages, headers)
    assert status == 200 and payload["provider"] == "groq"
    assert [key for key, _ in received] == ["zhipu:glm-4-flash", "groq:llama-free"]

    # 模拟其他进程 / 直接改库停用智谱（未经本进程 PUT 重建路由）
    with mysql_conn.cursor() as cursor:
        cursor.execute("UPDATE provider_configs SET enabled = 0 WHERE provider = 'zhipu'")
    mysql_conn.commit()

    received.clear()
    status, _, payload = admin.request("POST", "/v1/chat/completions", messages, headers)
    assert status == 200 and payload["provider"] == "groq"
    # 停用期间智谱完全不会收到请求，也不出现在逐次尝试里
    assert [key for key, _ in received] == ["groq:llama-free"]
    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    assert all(a["provider"] != "zhipu" for a in stats["recent"][0]["attempts"])
    status, _, payload = admin.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 1
    assert [m["provider"] for m in payload["models"]] == ["groq"]
    # 对外提供的模型列表同样过滤掉已停用的智谱
    status, _, payload = admin.request("GET", "/v1/models", headers=headers)
    assert status == 200
    assert {m["id"] for m in payload["data"]} == {"llama-free"}
    assert all(m["owned_by"] != "zhipu" for m in payload["data"])

    # 再停用唯一可用的 Groq 后，接口应返回 503 且尝试列表为空（绝不复用已停用渠道）
    admin.request("PUT", "/api/provider-configs/groq", {"enabled": False})
    received.clear()
    status, _, payload = admin.request("POST", "/v1/chat/completions", messages, headers)
    assert status == 503
    assert payload["error"]["code"] == "all_models_exhausted"
    assert payload["attempts"] == []
    assert received == []
    # 全部停用后对外模型列表应为空，不向任何调用方提供已停用模型
    status, _, payload = admin.request("GET", "/v1/models", headers=headers)
    assert status == 200 and payload["data"] == []


def test_usage_report_endpoint_records_external_workflow_calls(server_env) -> None:
    base_url, _, _ = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    _, _, key_payload = admin.request("POST", "/api/keys", {"name": "ai-work-flow"})
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    # 未鉴权不能上报
    status, _, _ = admin.request("POST", "/api/usage/report", {"provider": "zhipu", "model": "x"})
    assert status == 401

    status, _, payload = admin.request(
        "POST",
        "/api/usage/report",
        {
            "provider": "zhipu",
            "model": "glm-4.5",
            "status": "success",
            "duration_ms": 1200,
            "prompt_tokens": 10,
            "completion_tokens": 20,
            "total_tokens": 30,
            "attempts": [
                {
                    "provider": "zhipu",
                    "provider_name": "智谱 BigModel",
                    "model": "glm-4.5",
                    "status": "success",
                    "duration_ms": 1200,
                }
            ],
        },
        headers,
    )
    assert status == 201 and payload["ok"] is True

    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    assert stats["totals"]["requests"] == 1
    assert stats["totals"]["success"] == 1
    assert stats["recent"][0]["provider"] == "zhipu"
    assert stats["recent"][0]["provider_name"] == "智谱 BigModel"
    assert stats["recent"][0]["model"] == "glm-4.5"
    assert stats["recent"][0]["total_tokens"] == 30
    assert stats["recent"][0]["attempts"][0]["status"] == "success"

    # 非法状态与缺失模型字段都会被拒绝，不会写脏数据
    status, _, _ = admin.request(
        "POST", "/api/usage/report", {"provider": "zhipu", "model": "x", "status": "oops"}, headers
    )
    assert status == 400
    status, _, _ = admin.request("POST", "/api/usage/report", {"provider": "zhipu"}, headers)
    assert status == 400


def test_cached_provider_call_is_recorded_in_recent_stats(server_env) -> None:
    """命中成功缓存的厂商调用同样写入最近调用记录，并记录实际执行的厂商与模型。"""
    base_url, _, received = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "ai-work-flow"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    messages = [{"role": "user", "content": "你好"}]
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": messages}, headers
    )
    assert status == 200 and payload["provider"] == "groq"

    # 第二次命中缓存：直接使用上一次成功的 groq，不再尝试 zhipu
    received.clear()
    status, _, payload = admin.request(
        "POST", "/v1/chat/completions", {"messages": messages}, headers
    )
    assert status == 200 and payload["provider"] == "groq"
    assert [key for key, _ in received] == ["groq:llama-free"]

    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    assert stats["totals"]["requests"] == 2
    assert stats["totals"]["success"] == 2
    latest = stats["recent"][0]
    assert latest["status"] == "success"
    assert latest["provider"] == "groq"
    assert latest["provider_name"] == "Groq"
    assert latest["model"] == "llama-free"
    assert latest["key_name"] == "ai-work-flow"
    assert latest["attempts"][0]["status"] == "success"
    assert latest["attempts"][0]["provider"] == "groq"
    assert latest["attempts"][0]["cache_hit"] is True


def test_usage_log_retries_with_fresh_connection_after_stale_conn(
    mysql_config, mysql_conn
) -> None:
    """长耗时模型调用后原数据库连接可能已失效，日志必须换新连接重试写入，避免成功调用漏统计。"""
    user = auth.register_user(mysql_conn, "alice", "secret123")
    item, _ = api_keys.create_key(mysql_conn, user["id"], "ai-work-flow")
    dead_conn = db.connect(mysql_config)
    dead_conn.close()

    ok = _persist_usage_log(
        dead_conn,
        mysql_config,
        user_id=user["id"],
        api_key_id=item["id"],
        provider="zhipu",
        provider_name="智谱 BigModel",
        model="glm-5.3-flash",
        status="success",
        duration_ms=1500,
        failover_count=0,
        attempts=[
            {
                "provider": "zhipu",
                "provider_name": "智谱 BigModel",
                "model": "glm-5.3-flash",
                "status": "success",
                "duration_ms": 1500,
            }
        ],
        prompt_tokens=10,
        completion_tokens=20,
        total_tokens=30,
        error="",
    )
    assert ok is True

    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["totals"]["requests"] == 1
    assert stats["totals"]["success"] == 1
    assert stats["recent"][0]["provider"] == "zhipu"
    assert stats["recent"][0]["status"] == "success"


def test_pending_log_updated_to_actual_provider_even_after_stale_conn(
    mysql_config, mysql_conn
) -> None:
    """请求到达先记录「进行中」，结束后补齐实际执行的厂商；原连接失效也不能漏记。"""
    user = auth.register_user(mysql_conn, "alice", "secret123")
    item, _ = api_keys.create_key(mysql_conn, user["id"], "ai-work-flow")

    log_id = usage.start_request(mysql_conn, user_id=user["id"], api_key_id=item["id"])
    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["totals"]["pending"] == 1
    assert stats["recent"][0]["status"] == "pending"

    dead_conn = db.connect(mysql_config)
    dead_conn.close()
    ok = _finish_usage_log(
        dead_conn,
        mysql_config,
        log_id,
        user_id=user["id"],
        api_key_id=item["id"],
        provider="zhipu",
        provider_name="智谱 BigModel",
        model="glm-4.5",
        status="success",
        duration_ms=900,
        failover_count=0,
        attempts=[
            {
                "provider": "zhipu",
                "provider_name": "智谱 BigModel",
                "model": "glm-4.5",
                "status": "success",
                "duration_ms": 900,
            }
        ],
        prompt_tokens=1,
        completion_tokens=2,
        total_tokens=3,
        error="",
    )
    assert ok is True

    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["totals"]["requests"] == 1
    assert stats["totals"]["pending"] == 0
    assert stats["totals"]["success"] == 1
    assert stats["recent"][0]["provider"] == "zhipu"
    assert stats["recent"][0]["model"] == "glm-4.5"
    assert stats["recent"][0]["status"] == "success"

    # 开始记录没写成功时，结束阶段仍会插入一条完整日志兜底
    ok = _finish_usage_log(
        mysql_conn,
        mysql_config,
        None,
        user_id=user["id"],
        api_key_id=item["id"],
        provider="deepseek",
        provider_name="DeepSeek",
        model="deepseek-chat",
        status="failed",
        duration_ms=100,
        failover_count=0,
        attempts=[],
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        error="boom",
    )
    assert ok is True
    stats = usage.get_stats(mysql_conn, user_id=user["id"])
    assert stats["totals"]["requests"] == 2
    assert stats["totals"]["failed"] == 1


def _post_sse(url: str, body: dict, headers: dict):
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, dict(response.headers), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


def _parse_sse(raw: str) -> list[object]:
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


def test_streaming_chat_sse_failover_and_logging(server_env) -> None:
    base_url, state, received = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "zhipu", {"api_key": "k1", "models": "glm-4-flash"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "llama-free"})
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "sse"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "你好"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    status, response_headers, raw = _post_sse(
        base_url + "/v1/chat/completions", body, headers
    )
    assert status == 200
    assert response_headers.get("Content-Type", "").startswith("text/event-stream")
    assert response_headers.get("Cache-Control") == "no-cache, no-transform"
    assert response_headers.get("X-Accel-Buffering") == "no"
    assert not raw.lstrip().startswith("{")

    events = _parse_sse(raw)
    assert events[-1] == "[DONE]"
    assert events.count("[DONE]") == 1
    chunks = [event for event in events if isinstance(event, dict)]
    assert chunks and all(chunk["object"] == "chat.completion.chunk" for chunk in chunks)
    assert len({chunk["id"] for chunk in chunks}) == 1
    assert all(chunk["provider"] == "groq" and chunk["model"] == "llama-free" for chunk in chunks)
    texts = "".join(
        choice["delta"].get("content", "")
        for chunk in chunks
        for choice in chunk.get("choices", [])
    )
    assert texts == "echo[llama-free]: 你好"
    # usage 尾块因客户端 include_usage=true 被转发
    assert chunks[-1]["choices"] == []
    assert chunks[-1]["usage"]["total_tokens"] == 12
    # 上游 zhipu 在提交前失败（quota），无感切换到 groq
    assert [key for key, _ in received] == ["zhipu:glm-4-flash", "groq:llama-free"]

    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    latest = stats["recent"][0]
    assert latest["status"] == "success"
    assert latest["provider"] == "groq"
    assert latest["stream"] is True
    assert latest["first_token_ms"] >= 0
    assert [a["status"] for a in latest["attempts"]] == ["error", "success"]
    assert latest["attempts"][0]["error_kind"] == "quota"
    assert latest["attempts"][0]["committed"] is False
    assert latest["attempts"][0]["rest_until"] is None
    assert latest["attempts"][1]["committed"] is True
    assert latest["attempts"][1]["first_token_ms"] >= 0

    # 未请求 include_usage：不转发 usage 尾块，但日志仍记录 token
    received.clear()
    body2 = {
        "model": "auto",
        "messages": [{"role": "user", "content": "再来一次"}],
        "stream": True,
    }
    status, _, raw2 = _post_sse(base_url + "/v1/chat/completions", body2, headers)
    assert status == 200
    events2 = _parse_sse(raw2)
    chunks2 = [event for event in events2 if isinstance(event, dict)]
    assert all("usage" not in chunk for chunk in chunks2)
    assert events2[-1] == "[DONE]"
    # 第二次命中缓存中的 groq，没有再调用 zhipu
    assert [key for key, _ in received] == ["groq:llama-free"]
    _, _, stats = admin.request("GET", "/api/stats")
    assert stats["recent"][0]["total_tokens"] == 12
    assert stats["recent"][0]["stream"] is True

    # stream 非 bool 视为非流式：返回普通 JSON，结构保持不变
    status, plain_headers, plain = admin.request(
        "POST",
        "/v1/chat/completions",
        {
            "messages": [{"role": "user", "content": "普通"}],
            "stream": "false",
        },
        headers,
    )
    assert status == 200
    assert plain_headers.get("Content-Type", "").startswith("application/json")
    assert plain["object"] == "chat.completion"
    assert plain["provider"] == "groq"
    _, _, stats = admin.request("GET", "/api/stats")
    assert stats["recent"][0]["stream"] is False

    # 提交前全部失败：尚未发送 SSE 头，返回 JSON 503
    state["fail_all"] = True
    status, fail_headers, fail_raw = _post_sse(
        base_url + "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "失败"}], "stream": True},
        headers,
    )
    assert status == 503
    assert fail_headers.get("Content-Type", "").startswith("application/json")
    payload = json.loads(fail_raw)
    assert payload["error"]["code"] == "all_models_exhausted"
    assert len(payload["attempts"]) == 2
    _, _, stats = admin.request("GET", "/api/stats")
    latest = stats["recent"][0]
    assert latest["status"] == "failed" and latest["stream"] is True
    assert all(a["status"] == "error" for a in latest["attempts"])


def test_context_composition_persisted_without_original_text(server_env) -> None:
    """用量统计返回上下文构成（按角色的 token 统计），不保存提示词原文。"""
    base_url, _, _ = server_env
    admin = HttpClient(base_url)
    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    configure_provider(admin, "groq", {"api_key": "k2", "models": "chat-model"})
    status, _, key_payload = admin.request("POST", "/api/keys", {"name": "ctx"})
    assert status == 201
    headers = {"Authorization": f"Bearer {key_payload['key']}"}

    secret = "绝密提示词XYZ"
    status, _, payload = admin.request(
        "POST",
        "/v1/chat/completions",
        {
            "messages": [
                {"role": "system", "content": "你是助手"},
                {"role": "user", "content": secret},
            ]
        },
        headers,
    )
    assert status == 200
    status, _, stats = admin.request("GET", "/api/stats")
    assert status == 200
    context = stats["recent"][0]["context"]
    assert set(context["by_role"]) == {"system", "user"}
    assert context["total_tokens"] > 0
    # 关键：原文不出现在持久化的上下文构成里
    assert secret not in repr(context)
