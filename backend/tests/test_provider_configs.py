import http.cookiejar
import json
import threading
import urllib.error
import urllib.request

import pytest
from http.server import ThreadingHTTPServer

from ai_model_assistant import auth, provider_configs
from ai_model_assistant.model_router import ModelRouter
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
        cursor.execute("SELECT * FROM provider_configs WHERE provider = 'zhipu'")
        row = cursor.fetchone()
    assert row["api_key_cipher"] != "sk-test-secret-abcd"
    assert row["api_key_cipher"].startswith("gAAAA")
    assert row["api_key_last4"] == "abcd"

    # 读取配置列表：包含全部 24 个内置厂商，只有 zhipu 已配置
    items = provider_configs.list_admin_configs(mysql_conn)
    assert len(items) == 24
    by_id = {i["id"]: i for i in items}
    assert by_id["zhipu"]["has_key"] is True
    assert by_id["zhipu"]["api_key_masked"] == "••••abcd"
    assert by_id["groq"]["has_key"] is False
    assert by_id["groq"]["api_key_masked"] == ""

    # 路由候选从数据库配置解密加载
    candidates = provider_configs.load_candidates(mysql_conn)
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
    assert provider_configs.load_candidates(mysql_conn) == []

    # 传空字符串也不清除，只有 clear_api_key=true 才清除
    kept = provider_configs.upsert_config(mysql_conn, "groq", admin, {"api_key": "   "})
    assert kept["has_key"] is True
    cleared = provider_configs.upsert_config(mysql_conn, "groq", admin, {"clear_api_key": True})
    assert cleared["has_key"] is False
    assert cleared["api_key_masked"] == ""

    provider_configs.upsert_config(mysql_conn, "groq", admin, {"api_key": "new-key-1234"})
    assert provider_configs.delete_config(mysql_conn, "groq") is None
    with mysql_conn.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) AS n FROM provider_configs WHERE provider = 'groq'")
        assert cursor.fetchone()["n"] == 0
    assert provider_configs.get_admin_config(mysql_conn, "groq")["has_key"] is False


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
    current = provider_configs.get_admin_config(mysql_conn, "zhipu")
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
    app = AppContext(db_config=mysql_config, router=ModelRouter([]), static_dir=None)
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


def test_provider_config_endpoints_admin_only_and_reload_router(config_server, mysql_conn) -> None:
    base_url, app = config_server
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

    # 普通用户无权读取或修改厂商配置
    for method, path, body in [
        ("GET", "/api/provider-configs", None),
        ("PUT", "/api/provider-configs/zhipu", {"api_key": "zk"}),
        ("DELETE", "/api/provider-configs/zhipu", None),
    ]:
        status, payload = bob.request(method, path, body)
        assert status == 403, (method, path, status, payload)

    # 管理员初始看到全部 24 个厂商，均未配置密钥
    status, payload = admin.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert len(providers) == 24
    assert all(p["has_key"] is False for p in providers.values())
    assert providers["zhipu"]["name"] == "智谱 BigModel"
    assert providers["zhipu"]["default_models"] == ["glm-4-flash"]
    assert providers["zhipu"]["has_key"] is False
    # 特殊配置提醒随厂商定义一起返回，供后台配置页显著标记
    assert "account_id" in providers["cloudflare"]["note"]
    assert "APIPassword" in providers["spark"]["note"]
    assert "100 次" in providers["moark"]["note"]
    assert "限时" in providers["tencent_tokenhub"]["note"]

    # 保存智谱配置：密钥加密入库，只回传脱敏信息，路由立即加载该模型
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
    assert payload["provider_status"]["models"][0]["provider"] == "zhipu"
    assert payload["provider_status"]["models"][0]["status"] == "available"
    assert [(m["provider"], m["model"]) for m in app.router.snapshot()["models"]] == [
        ("zhipu", "glm-4-flash")
    ]

    with mysql_conn.cursor() as cursor:
        cursor.execute("SELECT api_key_cipher FROM provider_configs WHERE provider = 'zhipu'")
        cipher = cursor.fetchone()["api_key_cipher"]
    assert cipher and cipher != "zhipu-secret-1234"

    # 再配置 Groq，优先级高于智谱 → 路由按优先级排序
    status, payload = admin.request(
        "PUT",
        "/api/provider-configs/groq",
        {"api_key": "groq-secret-5678", "priority": 0, "models": "llama-free"},
    )
    assert status == 200
    assert [m["provider"] for m in app.router.snapshot()["models"]] == ["groq", "zhipu"]

    # 更新智谱（不传 api_key 保留原密钥）并调整优先级
    status, payload = admin.request(
        "PUT", "/api/provider-configs/zhipu", {"priority": 0, "enabled": True}
    )
    assert status == 200
    assert payload["item"]["has_key"] is True
    assert payload["item"]["api_key_masked"] == "••••1234"
    # 相同优先级按内置厂商顺序：智谱在 Groq 之前
    assert [m["provider"] for m in app.router.snapshot()["models"]] == ["zhipu", "groq"]

    # 非法更新时间返回 400 且不影响已保存配置
    status, payload = admin.request(
        "PUT", "/api/provider-configs/zhipu", {"free_until": "not-a-date"}
    )
    assert status == 400 and "免费截止时间" in payload["error"]
    status, payload = admin.request("PUT", "/api/provider-configs/unknown", {"api_key": "x"})
    assert status == 404

    # 管理员列表接口返回已配置的脱敏信息
    status, payload = admin.request("GET", "/api/provider-configs")
    assert status == 200
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["zhipu"]["has_key"] is True
    assert providers["zhipu"]["api_key_masked"] == "••••1234"
    assert providers["zhipu"]["updated_by_username"] == "alice"
    assert providers["groq"]["has_key"] is True
    assert "zhipu-secret-1234" not in json.dumps(payload, ensure_ascii=False)

    # 状态接口同步反映已加载模型
    status, payload = admin.request("GET", "/api/providers")
    assert status == 200
    assert payload["total"] == 2 and payload["available"] == 2
    assert len(payload["known_providers"]) == 24

    # 清除智谱配置 → 路由立即移除该模型
    status, payload = admin.request("DELETE", "/api/provider-configs/zhipu")
    assert status == 200 and payload["ok"] is True
    assert [m["provider"] for m in app.router.snapshot()["models"]] == ["groq"]
    status, payload = admin.request("GET", "/api/provider-configs")
    providers = {p["id"]: p for p in payload["providers"]}
    assert providers["zhipu"]["has_key"] is False

    # 清除不存在的配置依然幂等返回成功
    status, payload = admin.request("DELETE", "/api/provider-configs/zhipu")
    assert status == 200
