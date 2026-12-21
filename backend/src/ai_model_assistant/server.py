"""HTTP 服务：账号登录注册、API Key 管理、用量统计与统一 OpenAI 兼容调用入口。

所有功能均按用户（租户）相互隔离：每个用户只能看到并使用自己的 API Key、厂商配置、模型路由与用量统计。

路由一览：
- GET  /api/health          健康检查
- POST /api/auth/register   注册（首个用户自动成为管理员）
- POST /api/auth/login      登录（写入 HttpOnly 会话 Cookie）
- POST /api/auth/logout     退出登录
- GET  /api/auth/me         当前登录用户
- GET  /api/keys            当前用户 API Key 列表
- POST /api/keys            创建 API Key（明文仅返回一次）
- DELETE /api/keys/<id>     删除（吊销）自己的 API Key
- GET  /api/stats           当前用户用量统计
- GET  /api/providers       当前用户免费模型渠道及可用状态
- GET  /api/claim-tasks     当前用户免费额度领取任务清单（半自动提醒）
- POST /api/claim-tasks/<任务>/claim  手动标记某任务已领取（幂等）
- GET  /api/provider-configs          查看自己各厂商配置（API Key 仅脱敏展示）
- POST /api/provider-configs/<厂商>/fetch-models  从厂商 /models 接口拉取模型列表（仅 OpenRouter 自动分级）
- PUT  /api/provider-configs/<厂商>   保存自己的厂商 API Key / 模型 / 免费截止时间 / 优先级
- DELETE /api/provider-configs/<厂商> 清除自己的厂商配置
- GET  /api/admin/users               管理员：查看注册用户列表与总数
- PUT  /api/admin/users/<id>/disabled 管理员：禁用 / 恢复指定用户登录
- POST /v1/chat/completions 统一调用入口（Bearer 项目 API Key），按该 Key 所属用户的配置自动切换免费模型
- GET  /v1/models           当前 API Key 所属用户的可用模型列表（Bearer 项目 API Key）
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, unquote, urlparse

import pymysql

from . import __version__, api_keys, auth, claim_store, claim_tasks, db, provider_configs, usage
from .api_keys import ApiKeyError
from .auth import AuthError
from .config import DatabaseConfig, load_dotenv
from .model_router import (
    AllModelsExhaustedError,
    ModelRouter,
    build_router,
    router_signature,
)
from .claim_store import ClaimStoreError
from .provider_configs import ProviderConfigError
from .providers.registry import (
    PROVIDER_DEFS,
    ModelCandidate,
    ModelFetchError,
    fetch_models,
    get_provider_def,
    supports_auto_billing,
)

MAX_BODY_BYTES = 1024 * 1024  # 1 MB
SESSION_COOKIE = "session"
CORS_HEADERS = [("Access-Control-Allow-Origin", "*")]


@dataclass
class AppContext:
    db_config: DatabaseConfig
    router_factory: Callable[[list[ModelCandidate]], ModelRouter] = build_router
    models_fetcher: Callable[[str, str, str], list[dict]] = fetch_models
    clock: Callable[[], float] = time.time
    session_days: int = 7
    static_dir: Path | None = None
    cookie_secure: bool = False
    _routers: dict[int, ModelRouter] = field(default_factory=dict, init=False, repr=False)
    _router_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def get_router(self, conn: pymysql.connections.Connection, user_id: int) -> ModelRouter:
        """获取该用户专属的路由器，并在每次请求前校验厂商配置是否已变化。

        每次请求都会从数据库重新读取该用户的厂商配置：若启停状态 / 密钥 / 模型等
        配置发生变化（包括由其他进程或直接修改数据库导致的变化），立即按最新配置
        重建路由，保证已停用的厂商在停用期间绝不会被调用；配置未变化时复用原路由器，
        保留已有的冷却与成功状态，其他路由逻辑不变。
        """
        candidates = provider_configs.load_candidates(conn, user_id)
        signature = router_signature(candidates)
        with self._router_lock:
            router = self._routers.get(user_id)
            if router is None or getattr(router, "signature", None) != signature:
                router = self.router_factory(candidates)
                self._routers[user_id] = router
            return router

    def reload_router(self, conn: pymysql.connections.Connection, user_id: int) -> ModelRouter:
        """该用户的厂商配置变更后，重建其专属路由器并保留其他用户的状态。"""
        with self._router_lock:
            candidates = provider_configs.load_candidates(conn, user_id)
            router = self.router_factory(candidates)
            self._routers[user_id] = router
            return router


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _persist_usage_log(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    **fields: object,
) -> bool:
    """写入调用日志；模型调用耗时较长时原连接可能已失效，失败后用新连接重试。

    日志写入失败时只打印异常并返回 False，不阻断已经成功的模型回复。
    """
    try:
        usage.log_request(conn, **fields)  # type: ignore[arg-type]
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        traceback.print_exc()
    for _ in range(2):
        retry_conn = None
        try:
            retry_conn = db.connect(db_config)
            usage.log_request(retry_conn, **fields)  # type: ignore[arg-type]
            return True
        except Exception:
            traceback.print_exc()
        finally:
            if retry_conn is not None:
                try:
                    retry_conn.close()
                except Exception:
                    pass
    return False


def _touch_last_used_safely(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    key_id: str,
) -> None:
    """更新 API Key 最后使用时间；原连接失效时换新连接重试，失败不影响主流程。"""
    try:
        api_keys.touch_last_used(conn, key_id)
        return
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        traceback.print_exc()
    retry_conn = None
    try:
        retry_conn = db.connect(db_config)
        api_keys.touch_last_used(retry_conn, key_id)
    except Exception:
        traceback.print_exc()
    finally:
        if retry_conn is not None:
            try:
                retry_conn.close()
            except Exception:
                pass


def normalize_messages(raw: object) -> tuple[list[dict] | None, str | None]:
    if not isinstance(raw, list) or not raw:
        return None, "messages 必须是非空数组"
    cleaned: list[dict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, f"第 {index + 1} 条消息必须是对象"
        role = item.get("role")
        if role not in {"system", "user", "assistant"}:
            return None, f"第 {index + 1} 条消息的 role 无效（仅支持 system/user/assistant）"
        content = item.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
            content = "\n".join(parts)
        if not isinstance(content, str):
            return None, f"第 {index + 1} 条消息的 content 必须是字符串或文本分段数组"
        cleaned.append({"role": role, "content": content})
    return cleaned, None


def make_handler(app: AppContext) -> type[BaseHTTPRequestHandler]:
    class ApiHandler(BaseHTTPRequestHandler):
        server_version = f"AIModelAssistant/{__version__}"
        context = app

        # ---------- 基础工具 ----------

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            sys.stderr.write(f"[{self.log_date_time_string()}] {format % args}\n")

        def _send_json(
            self,
            status: int,
            payload: dict,
            *,
            headers: list[tuple[str, str]] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in headers or []:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_openai_error(
            self, status: int, message: str, error_type: str, code: str, **extra: object
        ) -> None:
            payload = {"error": {"message": message, "type": error_type, "code": code}}
            payload.update(extra)
            self._send_json(status, payload, headers=CORS_HEADERS)

        def _safe_error(self, status: int, message: str) -> None:
            try:
                self._send_json(status, {"error": message})
            except Exception:
                pass

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ValueError("Content-Length 不合法") from exc
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("请求体不是合法的 JSON") from exc
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _session_token(self) -> str | None:
            raw = self.headers.get("Cookie")
            if not raw:
                return None
            cookie = SimpleCookie()
            try:
                cookie.load(raw)
            except Exception:
                return None
            morsel = cookie.get(SESSION_COOKIE)
            return morsel.value if morsel else None

        def _bearer_token(self) -> str | None:
            header = self.headers.get("Authorization", "")
            if header.lower().startswith("bearer "):
                return header[7:].strip() or None
            return None

        def _session_cookie(self, token: str) -> str:
            parts = [
                f"{SESSION_COOKIE}={token}",
                "Path=/",
                "HttpOnly",
                "SameSite=Lax",
                f"Max-Age={self.context.session_days * 86400}",
            ]
            if self.context.cookie_secure:
                parts.append("Secure")
            return "; ".join(parts)

        @staticmethod
        def _clear_cookie() -> str:
            return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"

        def _current_user(self, conn: pymysql.connections.Connection) -> dict | None:
            return auth.get_user_by_session(conn, self._session_token())

        def _require_user(self, conn: pymysql.connections.Connection) -> dict | None:
            user = self._current_user(conn)
            if user is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "请先登录"})
                return None
            return user

        def _require_admin(self, conn: pymysql.connections.Connection) -> dict | None:
            user = self._require_user(conn)
            if user is None:
                return None
            if not user["is_admin"]:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "只有管理员可以执行此操作"})
                return None
            return user

        def _require_api_key(self, conn: pymysql.connections.Connection) -> dict | None:
            record = api_keys.verify_key(conn, self._bearer_token())
            if record is None:
                self._send_openai_error(
                    HTTPStatus.UNAUTHORIZED,
                    "无效或已吊销的 API Key",
                    "invalid_request_error",
                    "invalid_api_key",
                )
                return None
            return record

        # ---------- 请求分发 ----------

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle("PUT")

        def do_OPTIONS(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            self.send_response(HTTPStatus.NO_CONTENT)
            if path.startswith("/v1/"):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def _handle(self, method: str) -> None:
            conn = None
            try:
                conn = db.connect(self.context.db_config)
                self._route(method, conn)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except pymysql.MySQLError:
                traceback.print_exc()
                self._safe_error(HTTPStatus.SERVICE_UNAVAILABLE, "数据库暂时不可用，请稍后重试")
            except Exception:
                traceback.print_exc()
                self._safe_error(HTTPStatus.INTERNAL_SERVER_ERROR, "服务器内部错误")
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        def _route(self, method: str, conn: pymysql.connections.Connection) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if method == "GET":
                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok", "version": __version__})
                    return
                if path == "/api/auth/me":
                    user = self._current_user(conn)
                    if user is None:
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "未登录"})
                    else:
                        self._send_json(HTTPStatus.OK, {"user": user})
                    return
                if path == "/api/keys":
                    self._get_keys(conn)
                    return
                if path == "/api/stats":
                    self._get_stats(conn, query)
                    return
                if path == "/api/providers":
                    self._get_providers(conn)
                    return
                if path == "/api/claim-tasks":
                    self._get_claim_tasks(conn)
                    return
                if path == "/api/provider-configs":
                    self._get_provider_configs(conn)
                    return
                if path == "/api/admin/users":
                    self._get_admin_users(conn)
                    return
                if path == "/v1/models":
                    self._get_v1_models(conn)
                    return
                if not path.startswith(("/api/", "/v1/")):
                    self._serve_static(path)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            if method == "POST":
                if path == "/api/auth/register":
                    self._post_register(conn)
                    return
                if path == "/api/auth/login":
                    self._post_login(conn)
                    return
                if path == "/api/auth/logout":
                    self._post_logout(conn)
                    return
                if path == "/api/keys":
                    self._post_key(conn)
                    return
                if path.startswith("/api/provider-configs/") and path.endswith("/fetch-models"):
                    provider_id = unquote(path[len("/api/provider-configs/") : -len("/fetch-models")])
                    self._post_fetch_models(conn, provider_id)
                    return
                if path.startswith("/api/claim-tasks/") and path.endswith("/claim"):
                    task_id = unquote(path[len("/api/claim-tasks/") : -len("/claim")])
                    self._post_claim_task(conn, task_id)
                    return
                if path == "/v1/chat/completions":
                    self._post_chat(conn)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            if method == "PUT":
                if path.startswith("/api/provider-configs/"):
                    self._put_provider_config(conn, unquote(path[len("/api/provider-configs/") :]))
                    return
                if path.startswith("/api/admin/users/") and path.endswith("/disabled"):
                    target_id = unquote(path[len("/api/admin/users/") : -len("/disabled")])
                    self._put_user_disabled(conn, target_id)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            if method == "DELETE":
                if path.startswith("/api/keys/"):
                    self._delete_key(conn, unquote(path[len("/api/keys/") :]))
                    return
                if path.startswith("/api/provider-configs/"):
                    self._delete_provider_config(conn, unquote(path[len("/api/provider-configs/") :]))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return

            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "不支持的请求方法"})

        # ---------- 认证接口 ----------

        def _post_register(self, conn: pymysql.connections.Connection) -> None:
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            try:
                user = auth.register_user(conn, data.get("username"), data.get("password"))
                token = auth.create_session(conn, user["id"], self.context.session_days)
            except AuthError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(
                HTTPStatus.CREATED,
                {"user": user},
                headers=[("Set-Cookie", self._session_cookie(token))],
            )

        def _post_login(self, conn: pymysql.connections.Connection) -> None:
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            try:
                user = auth.authenticate_user(conn, data.get("username"), data.get("password"))
                token = auth.create_session(conn, user["id"], self.context.session_days)
            except AuthError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(
                HTTPStatus.OK,
                {"user": user},
                headers=[("Set-Cookie", self._session_cookie(token))],
            )

        def _post_logout(self, conn: pymysql.connections.Connection) -> None:
            auth.delete_session(conn, self._session_token())
            self._send_json(
                HTTPStatus.OK,
                {"ok": True},
                headers=[("Set-Cookie", self._clear_cookie())],
            )

        # ---------- API Key 接口 ----------

        def _get_keys(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            self._send_json(HTTPStatus.OK, {"keys": api_keys.list_keys(conn, user["id"])})

        def _post_key(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            try:
                data = self._read_json()
                item, raw_key = api_keys.create_key(conn, user["id"], data.get("name"))
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except ApiKeyError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(HTTPStatus.CREATED, {"item": item, "key": raw_key})

        def _delete_key(self, conn: pymysql.connections.Connection, key_id: str) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            if not key_id:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "API Key 不存在"})
                return
            try:
                api_keys.revoke_key(conn, key_id, user)
            except ApiKeyError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(HTTPStatus.OK, {"ok": True})

        # ---------- 统计与渠道 ----------

        def _get_stats(self, conn: pymysql.connections.Connection, query: dict[str, list[str]]) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            key_id = ((query.get("key_id") or [""])[0] or "").strip() or None
            data = usage.get_stats(conn, user_id=user["id"], api_key_id=key_id)
            self._send_json(HTTPStatus.OK, data)

        def _get_providers(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            router = self.context.get_router(conn, user["id"])
            snapshot = router.snapshot()
            configs = {
                item["id"]: item for item in provider_configs.list_configs(conn, user["id"])
            }
            providers = []
            for definition in PROVIDER_DEFS:
                config = configs.get(definition.id, {})
                has_key = bool(config.get("has_key"))
                enabled = bool(config.get("enabled", True))
                providers.append(
                    {
                        "id": definition.id,
                        "name": definition.name,
                        "website": definition.website,
                        "has_key": has_key,
                        "enabled": enabled,
                        "configured": has_key and enabled,
                    }
                )
            snapshot["known_providers"] = providers
            self._send_json(HTTPStatus.OK, snapshot)

        # ---------- 免费额度领取任务清单（半自动提醒） ----------

        def _get_claim_tasks(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            claims = claim_store.get_claims(conn, user["id"])
            statuses = claim_tasks.list_task_statuses(claims, self.context.clock())
            self._send_json(
                HTTPStatus.OK,
                {
                    "tasks": statuses,
                    "pending": sum(
                        1
                        for item in statuses
                        if item["claim_mode"] == "manual" and not item["done"]
                    ),
                },
            )

        def _post_claim_task(self, conn: pymysql.connections.Connection, task_id: str) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            try:
                claimed_at = claim_store.mark_claimed(conn, user["id"], task_id, self.context.clock())
            except ClaimStoreError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(HTTPStatus.OK, {"id": task_id, "last_claimed_at": claimed_at})

        # ---------- 厂商配置（每个用户独立配置，仅本人可见可用） ----------

        def _get_provider_configs(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            self._send_json(
                HTTPStatus.OK, {"providers": provider_configs.list_configs(conn, user["id"])}
            )

        def _post_fetch_models(self, conn: pymysql.connections.Connection, provider_id: str) -> None:
            """从厂商 /models 接口拉取模型列表；API Key 可传新值，留空则复用已保存密钥。"""
            user = self._require_user(conn)
            if user is None:
                return
            definition = get_provider_def(provider_id)
            if definition is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "未知的模型厂商"})
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            current_config = provider_configs.get_config(conn, definition.id, user["id"])
            if current_config.get("has_key") and not current_config.get("enabled", True):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "该厂商已停用，停用期间不可用于拉取模型，请先启用后再试"},
                )
                return

            base_url = str(data.get("base_url") or "").strip() or definition.default_base_url
            api_key = str(data.get("api_key") or "").strip()
            if not api_key:
                api_key = provider_configs.get_api_key_for_fetch(conn, definition.id, user["id"])
            try:
                models = self.context.models_fetcher(base_url, api_key, definition.id)
            except ModelFetchError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "provider": definition.id,
                    "provider_name": definition.name,
                    "models": models,
                    "auto_billing": supports_auto_billing(definition.id),
                },
            )

        def _put_provider_config(self, conn: pymysql.connections.Connection, provider_id: str) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            try:
                item = provider_configs.upsert_config(conn, provider_id, user, data)
            except ProviderConfigError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            router = self.context.reload_router(conn, user["id"])
            self._send_json(
                HTTPStatus.OK, {"item": item, "provider_status": router.snapshot()}
            )

        def _delete_provider_config(self, conn: pymysql.connections.Connection, provider_id: str) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            try:
                provider_configs.delete_config(conn, provider_id, user)
            except ProviderConfigError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self.context.reload_router(conn, user["id"])
            self._send_json(HTTPStatus.OK, {"ok": True})

        # ---------- 管理员：用户管理 ----------

        def _get_admin_users(self, conn: pymysql.connections.Connection) -> None:
            user = self._require_admin(conn)
            if user is None:
                return
            users = auth.list_users(conn)
            self._send_json(HTTPStatus.OK, {"users": users, "total": len(users)})

        def _put_user_disabled(self, conn: pymysql.connections.Connection, target_id_text: str) -> None:
            user = self._require_admin(conn)
            if user is None:
                return
            try:
                target_id = int(target_id_text)
            except (TypeError, ValueError):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "用户不存在"})
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if "disabled" not in data:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少 disabled 参数"})
                return
            disabled = data.get("disabled")
            if not isinstance(disabled, bool):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "禁用状态必须是布尔值"})
                return
            try:
                item = auth.set_user_disabled(
                    conn, target_id, disabled, actor_id=user["id"]
                )
            except AuthError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            self._send_json(HTTPStatus.OK, {"item": item})

        # ---------- 统一 OpenAI 兼容接口 ----------

        def _get_v1_models(self, conn: pymysql.connections.Connection) -> None:
            record = self._require_api_key(conn)
            if record is None:
                return
            router = self.context.get_router(conn, record["user_id"])
            self._send_json(
                HTTPStatus.OK,
                {"object": "list", "data": router.list_models()},
                headers=CORS_HEADERS,
            )

        def _post_chat(self, conn: pymysql.connections.Connection) -> None:
            record = self._require_api_key(conn)
            if record is None:
                return

            started = time.perf_counter()

            def log_call(
                *,
                status: str,
                provider: str = "",
                provider_name: str = "",
                model: str = "",
                failover_count: int = 0,
                attempts: list | None = None,
                prompt_tokens: int = 0,
                completion_tokens: int = 0,
                total_tokens: int = 0,
                error: str = "",
            ) -> None:
                """每一次进入本接口的请求都留痕（成功/失败一致记录）。"""
                duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
                _persist_usage_log(
                    conn,
                    self.context.db_config,
                    user_id=record["user_id"],
                    api_key_id=record["id"],
                    provider=provider,
                    provider_name=provider_name,
                    model=model,
                    status=status,
                    duration_ms=duration_ms,
                    failover_count=failover_count,
                    attempts=attempts or [],
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    error=error,
                )

            try:
                router = self.context.get_router(conn, record["user_id"])
            except Exception as exc:  # 加载配置失败也留痕
                _touch_last_used_safely(conn, self.context.db_config, record["id"])
                log_call(status="failed", error=f"加载模型路由失败：{exc}")
                self._send_openai_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "服务内部错误",
                    "server_error",
                    "internal_error",
                )
                return

            # 结束鉴权 / 读取配置产生的只读事务，避免长耗时模型调用期间连接状态过期
            try:
                conn.commit()
            except Exception:
                pass

            try:
                data = self._read_json()
            except ValueError as exc:
                log_call(status="failed", error=str(exc))
                self._send_openai_error(
                    HTTPStatus.BAD_REQUEST, str(exc), "invalid_request_error", "invalid_json"
                )
                return

            messages, error = normalize_messages(data.get("messages"))
            if error is not None or messages is None:
                log_call(status="failed", error=error or "messages 无效")
                self._send_openai_error(
                    HTTPStatus.BAD_REQUEST, error or "messages 无效", "invalid_request_error", "invalid_messages"
                )
                return

            try:
                result = router.route(messages)
            except AllModelsExhaustedError as exc:  # noqa: PERF203
                _touch_last_used_safely(conn, self.context.db_config, record["id"])
                log_call(
                    status="failed",
                    failover_count=exc.failover_count,
                    attempts=exc.attempts,
                    error=str(exc),
                )
                self._send_openai_error(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    str(exc),
                    "service_unavailable",
                    "all_models_exhausted",
                    attempts=exc.attempts,
                )
                return
            except Exception as exc:  # 未预期异常也留痕，避免这次请求凭空消失
                _touch_last_used_safely(conn, self.context.db_config, record["id"])
                log_call(status="failed", error=f"内部错误：{exc}")
                self._send_openai_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "服务内部错误",
                    "server_error",
                    "internal_error",
                )
                return

            _touch_last_used_safely(conn, self.context.db_config, record["id"])
            log_call(
                status="success",
                provider=result.provider,
                provider_name=result.provider_name,
                model=result.model,
                failover_count=result.failover_count,
                attempts=result.attempts,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.total_tokens,
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "id": "chatcmpl-" + uuid.uuid4().hex,
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": result.model,
                    "provider": result.provider,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": result.content},
                            "finish_reason": result.finish_reason,
                        }
                    ],
                    "usage": {
                        "prompt_tokens": result.prompt_tokens,
                        "completion_tokens": result.completion_tokens,
                        "total_tokens": result.total_tokens,
                    },
                },
                headers=CORS_HEADERS,
            )

        # ---------- 静态文件（生产环境可直接托管 frontend/dist） ----------

        def _serve_static(self, path: str) -> None:
            static_dir = self.context.static_dir
            if static_dir is None or not static_dir.is_dir():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "接口不存在"})
                return
            root = static_dir.resolve()
            relative = path.lstrip("/")
            candidate = (root / relative).resolve() if relative else root
            try:
                candidate.relative_to(root)
            except ValueError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                return
            if not candidate.is_file():
                if "." in Path(relative).name or relative.startswith(("api", "v1")):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                    return
                candidate = root / "index.html"
            if not candidate.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "文件不存在"})
                return
            content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            if content_type.startswith("text/") or content_type in {
                "application/javascript",
                "application/json",
                "image/svg+xml",
            }:
                content_type += "; charset=utf-8"
            body = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ApiHandler


def build_app() -> AppContext:
    """从环境变量 / .env 构建应用上下文，并确保 MySQL 数据库与表已初始化。

    每个用户的厂商配置从 MySQL `provider_configs` 表按用户隔离读取，再按需构建该用户专属的路由器。
    """
    load_dotenv()
    db_config = DatabaseConfig.from_env()
    db.init_db(db_config)

    static_env = (os.environ.get("AI_STATIC_DIR") or "").strip()
    static_dir = Path(static_env) if static_env else Path(__file__).resolve().parents[3] / "frontend" / "dist"
    try:
        session_days = max(1, int(os.environ.get("AI_SESSION_DAYS", "7")))
    except ValueError:
        session_days = 7
    return AppContext(
        db_config=db_config,
        session_days=session_days,
        static_dir=static_dir,
        cookie_secure=_is_truthy(os.environ.get("AI_COOKIE_SECURE")),
    )


def create_server(host: str = "127.0.0.1", port: int = 8000, app: AppContext | None = None) -> ThreadingHTTPServer:
    context = app or build_app()
    return ThreadingHTTPServer((host, port), make_handler(context))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-assistant-server", description="AI 模型助手后端 API 服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    args = parser.parse_args(argv)

    try:
        server = create_server(args.host, args.port)
    except ValueError as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        return 2
    except pymysql.MySQLError as exc:
        print(f"[数据库错误] 无法连接或初始化 MySQL：{exc}", file=sys.stderr)
        return 2

    print(f"AI 模型助手后端已启动：http://{args.host}:{args.port}")
    print("每个用户的 API Key、厂商配置、模型渠道与用量统计均按账户相互隔离。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务…")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
