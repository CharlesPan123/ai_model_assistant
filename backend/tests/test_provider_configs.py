import http.cookiejar
import json
import threading
import urllib.error
import urllib.request

import pytest
from http.server import ThreadingHTTPServer

from ai_model_assistant import auth, provider_configs
from ai_model_assistant.provider_configs import ProviderConfigError
from ai_model_assistant.server import AppContext, make_handler


# ---------- 存储层 ----------


def test_upsert_encrypts_key_and_masks_it(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    item = provider_configs.upsert_config(
        mysql_conn,
        "zhipu",
        admin,
        {
            "api_key": "sk-test-secret-abcd",
            "models": "glm-4-flash,glm-4-air",
            "free_until": "2026-12-31T23:59:59+08:00",
            "priority": 5,
        },
    )

    assert item["id"] == "zhipu"
    assert item["has_key"] is True
    assert item["api_key_masked"] == "••••abcd"
    assert item["models"] == "glm-4-flash,glm-4-air"
    assert item["free_until"] == "2026-12-31T23:59:59+08:00"
    assert item["enabled"] is True
    assert item["priority"] == 5
    assert item["updated_by"] == admin["id"]
    assert item["updated_by_username"] == "alice"
    assert item["updated_at"] is not None
    assert "sk-test-secret-abcd" not in json.dumps(item, ensure_ascii=False)

    with mysql_conn.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM provider_configs WHERE user_id = %s AND provider = 'zhipu'",
            (admin["id"],),
        )
        row = cursor.fetchone()
    assert row["api_key_cipher"] != "sk-test-secret-abcd"
    assert row["api_key_cipher"].startswith("gAAAA")
    assert row["api_key_last4"] == "abcd"

    # 读取配置列表：包含全部 24 个内置厂商，只有 zhipu 已配置
    items = provider_configs.list_configs(mysql_conn, admin["id"])
    assert len(items) == 24
    by_id = {i["id"]: i for i in items}
    assert by_id["zhipu"]["has_key"] is True
    assert by_id["zhipu"]["api_key_masked"] == "••••abcd"
    assert by_id["groq"]["has_key"] is False
    assert by_id["groq"]["api_key_masked"] == ""

    # 路由候选从数据库配置解密加载
    candidates = provider_configs.load_candidates(mysql_conn, admin["id"])
    assert [(c.provider, c.model, c.api_key) for c in candidates] == [
        ("zhipu", "glm-4-flash", "sk-test-secret-abcd"),
        ("zhipu", "glm-4-air", "sk-test-secret-abcd"),
    ]


def test_update_keeps_key_unless_cleared(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    provider_configs.upsert_config(mysql_conn, "groq", admin, {"api_key": "gsk-original-9999"})

    # 不传 api_key 时保持原密钥
    updated = provider_configs.upsert_config(mysql_conn, "groq", admin, {"priority": 3})
    assert updated["has_key"] is True
    assert updated["api_key_masked"] == "••••9999"
    assert updated["priority"] == 3
    # 未传 enabled 时保持启用
    assert updated["enabled"] is True

    disabled = provider_configs.upsert_config(mysql_conn, "groq", admin, {"enabled": False})
    assert disabled["enabled"] is False
    assert disabled["has_key"] is True
    assert provider_configs.load_candidates(mysql_conn, admin["id"]) == []
    # 停用只影响路由候选，拉取模型列表仍可复用已保存密钥
    assert provider_configs.get_api_key_for_fetch(mysql_conn, "groq", admin["id"]) == "gsk-original-9999"

    # 传空字符串也不清除，只有 clear_api_key=true 才清除
    kept = provider_configs.upsert_config(mysql_conn, "groq", admin, {"api_key": "   "})
    assert kept["has_key"] is True
    cleared = provider_configs.upsert_config(mysql_conn, "groq", admin, {"clear_api_key": True})
    assert cleared["has_key"] is False
    assert cleared["api_key_masked"] == ""

    provider_configs.upsert_config(mysql_conn, "groq", admin, {"api_key": "new-key-1234"})
    assert provider_configs.delete_config(mysql_conn, "groq", admin) is None
    with mysql_conn.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS n FROM provider_configs WHERE user_id = %s AND provider = 'groq'",
            (admin["id"],),
        )
        assert cursor.fetchone()["n"] == 0
    assert provider_configs.get_config(mysql_conn, "groq", admin["id"])["has_key"] is False


def test_provider_configs_isolated_between_users(mysql_conn) -> None:
    alice = auth.register_user(mysql_conn, "alice", "secret123")
    bob = auth.register_user(mysql_conn, "bob", "secret456")

    provider_configs.upsert_config(
        mysql_conn,
        "zhipu",
        alice,
        {"api_key": "alice-zhipu-1111", "models": "glm-4-flash", "priority": 1},
    )
    provider_configs.upsert_config(
        mysql_conn,
        "zhipu",
        bob,
        {"api_key": "bob-zhipu-2222", "models": "glm-4-air", "priority": 2},
    )

    alice_items = {i["id"]: i for i in provider_configs.list_configs(mysql_conn, alice["id"])}
    bob_items = {i["id"]: i for i in provider_configs.list_configs(mysql_conn, bob["id"])}
    assert alice_items["zhipu"]["api_key_masked"] == "••••1111"
    assert alice_items["zhipu"]["models"] == "glm-4-flash"
    assert bob_items["zhipu"]["api_key_masked"] == "••••2222"
    assert bob_items["zhipu"]["models"] == "glm-4-air"

    assert [(c.provider, c.model, c.api_key) for c in provider_configs.load_candidates(mysql_conn, alice["id"])] == [
        ("zhipu", "glm-4-flash", "alice-zhipu-1111")
    ]
    assert [(c.provider, c.model, c.api_key) for c in provider_configs.load_candidates(mysql_conn, bob["id"])] == [
        ("zhipu", "glm-4-air", "bob-zhipu-2222")
    ]

    # bob 删除自己的配置不影响 alice
    provider_configs.delete_config(mysql_conn, "zhipu", bob)
    assert provider_configs.load_candidates(mysql_conn, bob["id"]) == []
    assert provider_configs.load_candidates(mysql_conn, alice["id"])[0].api_key == "alice-zhipu-1111"


@pytest.mark.parametrize(
    "provider,payload,fragment",
    [
        ("unknown", {}, "未知的模型厂商"),
        ("zhipu", {"api_key": 123}, "API Key"),
        ("zhipu", {"api_key": "x" * 513}, "长度"),
        ("zhipu", {"api_key": "k", "base_url": "ftp://example.com"}, "http"),
        ("zhipu", {"api_key": "k", "base_url": "http://e.com/" + "a" * 260}, "接口地址"),
        ("zhipu", {"api_key": "k", "free_until": "not-a-date"}, "免费截止时间"),
        ("zhipu", {"api_key": "k", "free_until": 123}, "免费截止时间"),
        ("zhipu", {"api_key": "k", "models": "glm-4-flash@bad-date"}, "免费截止时间"),
        ("zhipu", {"api_key": "k", "models": 123}, "模型列表"),
        ("zhipu", {"api_key": "k", "priority": "abc"}, "优先级"),
        ("zhipu", {"api_key": "k", "priority": True}, "优先级"),
        ("zhipu", {"api_key": "k", "priority": 10000}, "优先级"),
        ("zhipu", {"api_key": "k", "priority": -1}, "优先级"),
        ("zhipu", {"api_key": "k", "enabled": "maybe"}, "启用状态"),
        ("zhipu", {"api_key": "k", "models": "x" * 1001}, "模型列表"),
        ("cloudflare", {"api_key": "k"}, "占位符"),
        ("spark", {"api_key": "k", "models": "lite", "free_until": "bad"}, "免费截止时间"),
    ],
)
def test_upsert_validation_errors(mysql_conn, provider, payload, fragment) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    with pytest.raises(ProviderConfigError) as exc_info:
        provider_configs.upsert_config(mysql_conn, provider, admin, payload)
    assert fragment in exc_info.value.message
    assert exc_info.value.status == (404 if provider == "unknown" else 400)


def test_upsert_invalid_payload_keeps_previous_config(mysql_conn) -> None:
    admin = auth.register_user(mysql_conn, "alice", "secret123")
    provider_configs.upsert_config(
        mysql_conn, "zhipu", admin, {"api_key": "valid-key-1111", "models": "glm-4-flash"}
    )
    with pytest.raises(ProviderConfigError):
        provider_configs.upsert_config(
            mysql_conn, "zhipu", admin, {"models": "glm-4-flash@bad-date"}
        )
    current = provider_configs.get_config(mysql_conn, "zhipu", admin["id"])
    assert current["has_key"] is True
    assert current["api_key_masked"] == "••••1111"
    assert current["models"] == "glm-4-flash"


# ---------- HTTP 接口 ----------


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
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8")
        payload = json.loads(raw) if raw else None
        return status, payload


@pytest.fixture()
def config_server(mysql_config, mysql_conn):
    app = AppContext(db_config=mysql_config, static_dir=None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base_url, app
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_provider_config_endpoints_per_user_isolation_and_reload_router(config_server, mysql_conn) -> None:
    base_url, _ = config_server
    admin = HttpClient(base_url)
    bob = HttpClient(base_url)
    anonymous = HttpClient(base_url)

    status, payload = anonymous.request("GET", "/api/provider-configs")
    assert status == 401

    admin.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    status, payload = bob.request(
        "POST", "/api/auth/register", {"username": "bob", "password": "secret456"}
    )
    assert status == 201 and payload["user"]["is_admin"] is False

    # 普通用户也可以读取并配置自己的厂商
    status, payload = bob.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert len(providers) == 24
    assert all(p["has_key"] is False for p in providers.values())
    assert providers["zhipu"]["name"] == "智谱 BigModel"
    assert providers["zhipu"]["default_models"] == ["glm-4-flash"]
    # 特殊配置提醒随厂商定义一起返回
    assert "account_id" in providers["cloudflare"]["note"]
    assert "APIPassword" in providers["spark"]["note"]
    assert "100 次" in providers["moark"]["note"]
    assert "限时" in providers["tencent_tokenhub"]["note"]

    # bob 保存智谱配置：密钥加密入库，只回传脱敏信息，bob 的专属路由立即加载该模型
    status, payload = bob.request(
        "PUT",
        "/api/provider-configs/zhipu",
        {
            "api_key": "bob-zhipu-secret-4321",
            "models": "glm-4-air",
            "priority": 2,
        },
    )
    assert status == 200
    assert "bob-zhipu-secret-4321" not in json.dumps(payload, ensure_ascii=False)
    assert payload["item"]["has_key"] is True
    assert payload["item"]["api_key_masked"] == "••••4321"
    assert payload["provider_status"]["total"] == 1
    assert payload["provider_status"]["models"][0]["provider"] == "zhipu"
    assert payload["provider_status"]["models"][0]["model"] == "glm-4-air"

    # alice 看不到 bob 的配置
    status, payload = admin.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert all(p["has_key"] is False for p in providers.values())
    status, payload = admin.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 0

    # alice 保存自己的智谱配置：与 bob 的配置互不影响
    status, payload = admin.request(
        "PUT",
        "/api/provider-configs/zhipu",
        {
            "api_key": "zhipu-secret-1234",
            "models": "glm-4-flash",
            "priority": 1,
        },
    )
    assert status == 200
    assert "zhipu-secret-1234" not in json.dumps(payload, ensure_ascii=False)
    item = payload["item"]
    assert item["has_key"] is True
    assert item["api_key_masked"] == "••••1234"
    assert item["priority"] == 1
    assert payload["provider_status"]["total"] == 1
    assert [(m["provider"], m["model"]) for m in payload["provider_status"]["models"]] == [
        ("zhipu", "glm-4-flash")
    ]
    assert payload["provider_status"]["models"][0]["status"] == "available"

    with mysql_conn.cursor() as cursor:
        cursor.execute(
            "SELECT user_id, provider, api_key_cipher FROM provider_configs "
            "WHERE provider = 'zhipu' ORDER BY user_id"
        )
        rows = cursor.fetchall()
    assert len(rows) == 2
    ciphers = {row["user_id"]: row["api_key_cipher"] for row in rows}
    assert len(ciphers) == 2
    assert all(cipher and cipher.startswith("gAAAA") for cipher in ciphers.values())
    assert "zhipu-secret-1234" not in ciphers.values()
    assert "bob-zhipu-secret-4321" not in ciphers.values()

    # 再给 alice 配置 Groq，优先级高于智谱 → alice 的路由按优先级排序
    status, payload = admin.request(
        "PUT",
        "/api/provider-configs/groq",
        {"api_key": "groq-secret-5678", "priority": 0, "models": "llama-free"},
    )
    assert status == 200
    assert [m["provider"] for m in payload["provider_status"]["models"]] == ["groq", "zhipu"]

    # bob 的模型渠道仍然只有自己的智谱配置
    status, payload = bob.request("GET", "/api/providers")
    assert status == 200
    assert payload["total"] == 1
    assert [(m["provider"], m["model"]) for m in payload["models"]] == [("zhipu", "glm-4-air")]

    # 更新 alice 智谱（不传 api_key 保留原密钥）并调整优先级；相同优先级按内置厂商顺序：智谱在 Groq 之前
    status, payload = admin.request(
        "PUT", "/api/provider-configs/zhipu", {"priority": 0, "enabled": True}
    )
    assert status == 200
    assert payload["item"]["has_key"] is True
    assert payload["item"]["api_key_masked"] == "••••1234"
    assert [m["provider"] for m in payload["provider_status"]["models"]] == ["zhipu", "groq"]

    # 非法更新时间返回 400 且不影响已保存配置
    status, payload = admin.request(
        "PUT", "/api/provider-configs/zhipu", {"free_until": "not-a-date"}
    )
    assert status == 400 and "免费截止时间" in payload["error"]
    status, payload = admin.request("PUT", "/api/provider-configs/unknown", {"api_key": "x"})
    assert status == 404

    # 各自列表接口只返回自己的脱敏信息
    status, payload = admin.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["zhipu"]["has_key"] is True
    assert providers["zhipu"]["api_key_masked"] == "••••1234"
    assert providers["zhipu"]["updated_by_username"] == "alice"
    assert providers["groq"]["has_key"] is True
    assert "zhipu-secret-1234" not in json.dumps(payload, ensure_ascii=False)

    status, payload = bob.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["zhipu"]["has_key"] is True
    assert providers["zhipu"]["api_key_masked"] == "••••4321"
    assert providers["zhipu"]["models"] == "glm-4-air"
    assert providers["zhipu"]["updated_by_username"] == "bob"
    assert providers["groq"]["has_key"] is False
    assert "bob-zhipu-secret-4321" not in json.dumps(payload, ensure_ascii=False)

    # 状态接口同步反映各自已加载模型
    status, payload = admin.request("GET", "/api/providers")
    assert status == 200
    assert payload["total"] == 2 and payload["available"] == 2
    assert len(payload["known_providers"]) == 24

    # bob 清除自己的智谱配置 → 不影响 alice 的配置和路由
    status, payload = bob.request("DELETE", "/api/provider-configs/zhipu")
    assert status == 200 and payload["ok"] is True
    status, payload = bob.request("GET", "/api/providers")
    assert status == 200 and payload["total"] == 0
    status, payload = admin.request("GET", "/api/providers")
    assert status == 200
    assert [m["provider"] for m in payload["models"]] == ["zhipu", "groq"]

    # alice 清除智谱配置 → 自己的路由立即移除该模型
    status, payload = admin.request("DELETE", "/api/provider-configs/zhipu")
    assert status == 200 and payload["ok"] is True
    status, payload = admin.request("GET", "/api/providers")
    assert [m["provider"] for m in payload["models"]] == ["groq"]
    status, payload = admin.request("GET", "/api/provider-configs")
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["zhipu"]["has_key"] is False

    # 清除不存在的配置依然幂等返回成功
    status, payload = admin.request("DELETE", "/api/provider-configs/zhipu")
    assert status == 200


def test_fetch_models_allowed_for_disabled_provider(config_server) -> None:
    """停用只影响路由候选，拉取模型列表仍可复用已保存密钥。"""
    base_url, app = config_server
    client = HttpClient(base_url)
    client.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    status, _ = client.request(
        "PUT", "/api/provider-configs/zhipu", {"api_key": "k-1234", "models": "glm-4-flash"}
    )
    assert status == 200
    status, _ = client.request("PUT", "/api/provider-configs/zhipu", {"enabled": False})
    assert status == 200

    called: list[tuple[str, str, str]] = []

    def fake_fetcher(url, api_key, provider):
        called.append((url, api_key, provider))
        return [{"id": "glm-4.5"}]

    app.models_fetcher = fake_fetcher
    status, payload = client.request("POST", "/api/provider-configs/zhipu/fetch-models", {})
    assert status == 200
    assert payload["provider"] == "zhipu"
    assert payload["models"] == [{"id": "glm-4.5"}]
    assert payload["fallback"] is False
    assert len(called) == 1
    assert called[0][1] == "k-1234"  # 复用停用厂商已保存的密钥
    assert called[0][2] == "zhipu"


def test_fetch_models_endpoint_returns_fallback_metadata(config_server) -> None:
    """厂商未实现 /models 时接口返回 200 + fallback 标记，前端据此提示并预选默认模型。"""
    base_url, app = config_server
    client = HttpClient(base_url)
    client.request("POST", "/api/auth/register", {"username": "alice", "password": "secret123"})
    status, _ = client.request(
        "PUT", "/api/provider-configs/spark", {"api_key": "spark-key-1234", "models": "lite"}
    )
    assert status == 200

    def fake_fetcher(url: str, api_key: str, provider: str):
        return [
            {
                "id": "lite",
                "billing_type": "free",
                "billing_label": "免费模型",
                "auto": False,
                "fallback": True,
                "fallback_reason": "HTTP 404",
            }
        ]

    app.models_fetcher = fake_fetcher
    status, payload = client.request("POST", "/api/provider-configs/spark/fetch-models", {})
    assert status == 200
    assert payload["fallback"] is True
    assert payload["fallback_reason"] == "HTTP 404"
    assert payload["auto_billing"] is False
    assert payload["models"][0]["id"] == "lite"
