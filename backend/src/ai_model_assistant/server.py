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

from . import (
    __version__,
    api_keys,
    auth,
    claim_store,
    claim_tasks,
    db,
    provider_configs,
    router_state,
    usage,
)
from .api_keys import ApiKeyError
from .auth import AuthError
from .candidate_health import HealthStore
from .config import DatabaseConfig, load_dotenv
from .context_window import ModelCatalog, analyze_context_composition
from .lanes import LanePool
from .model_router import (
    AllModelsExhaustedError,
    ModelRouter,
    RequestRejectedError,
    build_router,
    count_failovers,
    router_signature,
)
from .stream_relay import ClientDisconnected, StreamRelay
from .claim_store import ClaimStoreError
from .provider_configs import ProviderConfigError
from .providers.image import image_prompt
from .providers.registry import (
    PROVIDER_DEFS,
    PROVIDER_NAMES,
    ModelCandidate,
    ModelFetchError,
    fetch_models,
    get_provider_def,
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
    health: HealthStore | None = None
    lanes: LanePool | None = None
    catalog: ModelCatalog | None = None
    stream_total_timeout: float = 600.0
    stream_hold_heartbeat: float = 3.0
    stream_keepalive: float = 5.0
    _routers: dict[int, ModelRouter] = field(default_factory=dict, init=False, repr=False)
    _router_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _attach_runtime(self, conn: pymysql.connections.Connection, user_id: int, router: ModelRouter) -> None:
        """把冷却 / 并发 / 窗口目录挂到路由器；未注入组件时保持旧路由行为。"""
        if self.health is not None:
            self.health.load(conn, user_id)
        if self.catalog is not None:
            self.catalog.ensure_loaded(conn)
        router.attach_runtime(
            user_id=user_id,
            health=self.health,
            lanes=self.lanes,
            catalog=self.catalog,
            stream_total_timeout=self.stream_total_timeout,
        )

    def get_router(self, conn: pymysql.connections.Connection, user_id: int) -> ModelRouter:
        """获取该用户专属的路由器，并在每次请求前校验厂商配置是否已变化。

        每次请求都会从数据库重新读取该用户的厂商配置：若启停状态 / 密钥 / 模型等
        配置发生变化（包括由其他进程或直接修改数据库导致的变化），立即按最新配置
        重建路由，保证已停用的厂商在停用期间绝不会被调用；配置未变化时复用原路由器，
        保留已有的冷却与成功状态，其他路由逻辑不变。
        """
        candidates = provider_configs.load_candidates(conn, user_id)
        signature = router_signature(candidates)
        # 每次请求都从持久化缓存读取成功候选，使跨进程/重启生效；读取失败降级为 None，由内存兜底。
        # 聊天与生图各自读取、各自缓存，互不影响。
        stored = router_state.load_preferred(conn, user_id)
        stored_image = router_state.load_image_preferred(conn, user_id)
        with self._router_lock:
            router = self._routers.get(user_id)
            memory = router.preferred_key if router is not None else None
            memory_image = router.image_preferred_key if router is not None else None
            if router is None or getattr(router, "signature", None) != signature:
                router = self.router_factory(candidates)
                self._routers[user_id] = router
            # 同步仍有效的成功缓存：持久化值优先，失效时回退内存值；配置变更导致失效则清空
            router.set_preferred_key(_preferred_for(candidates, stored, memory))
            router.set_image_preferred_key(
                _preferred_for(candidates, stored_image, memory_image)
            )
            self._attach_runtime(conn, user_id, router)
            return router

    def reload_router(self, conn: pymysql.connections.Connection, user_id: int) -> ModelRouter:
        """该用户的厂商配置变更后，重建其专属路由器并保留其他用户的状态。"""
        with self._router_lock:
            old_router = self._routers.get(user_id)
            memory = old_router.preferred_key if old_router is not None else None
            memory_image = old_router.image_preferred_key if old_router is not None else None
            candidates = provider_configs.load_candidates(conn, user_id)
            stored = router_state.load_preferred(conn, user_id)
            stored_image = router_state.load_image_preferred(conn, user_id)
            router = self.router_factory(candidates)
            # 停用/删除缓存厂商时 _preferred_for 会剔除失效 key，set_*_preferred_key 再兜底清空
            effective = _preferred_for(candidates, stored, memory)
            effective_image = _preferred_for(candidates, stored_image, memory_image)
            router.set_preferred_key(effective)
            router.set_image_preferred_key(effective_image)
            # 厂商停用/模型删除导致缓存失效：只删除对应列的持久化缓存，另一类缓存保留
            if effective is None and stored is not None:
                router_state.clear_preferred(conn, self.db_config, user_id)
            if effective_image is None and stored_image is not None:
                router_state.clear_image_preferred(conn, self.db_config, user_id)
            self._attach_runtime(conn, user_id, router)
            self._routers[user_id] = router
            return router


def _preferred_for(
    candidates: list[ModelCandidate],
    stored: str | None,
    memory: str | None,
) -> str | None:
    """从持久化缓存与内存缓存中选出仍有效的成功候选 key。

    - 持久化值优先（跨进程/重启生效）；它已失效（厂商停用/模型删除）时回退内存值；
    - 两者都不在当前候选里则返回 None，让路由退回配置顺序。
    """
    valid = {candidate.key for candidate in candidates}
    if stored and stored in valid:
        return stored
    if memory and memory in valid:
        return memory
    return None


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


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


def _start_usage_log(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    *,
    user_id: int,
    api_key_id: str,
    stream: bool = False,
) -> int | None:
    """请求到达时立即写入一条「进行中」记录，失败时换新连接重试一次。"""
    try:
        return usage.start_request(
            conn, user_id=user_id, api_key_id=api_key_id, stream=stream
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        traceback.print_exc()
    retry_conn = None
    try:
        retry_conn = db.connect(db_config)
        return usage.start_request(
            retry_conn, user_id=user_id, api_key_id=api_key_id, stream=stream
        )
    except Exception:
        traceback.print_exc()
        return None
    finally:
        if retry_conn is not None:
            try:
                retry_conn.close()
            except Exception:
                pass


def _finish_usage_log(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    log_id: int | None,
    **fields: object,
) -> bool:
    """补齐「进行中」记录的最终结果；原连接失效时换新连接重试，仍失败则插入一条完整日志兜底。"""
    if log_id is not None:
        update_fields = {
            key: value
            for key, value in fields.items()
            if key not in {"user_id", "api_key_id"}
        }
        try:
            usage.finish_request(conn, log_id, **update_fields)  # type: ignore[arg-type]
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
                usage.finish_request(retry_conn, log_id, **update_fields)  # type: ignore[arg-type]
                return True
            except Exception:
                traceback.print_exc()
            finally:
                if retry_conn is not None:
                    try:
                        retry_conn.close()
                    except Exception:
                        pass
    # 无法更新原记录（或开始记录写入失败）时，至少保证完整结果落库
    return _persist_usage_log(conn, db_config, **fields)


def _attempt_event_fields(
    candidate: ModelCandidate, cache_hit: bool, attempt: dict
) -> dict:
    return {
        "provider": candidate.provider,
        "provider_name": candidate.provider_name,
        "model": candidate.model,
        "cache_hit": bool(cache_hit),
        "status": str(attempt.get("status") or "error"),
        "error_kind": str(attempt.get("error_kind") or ""),
        "error": str(attempt.get("error") or ""),
        "duration_ms": max(0, int(attempt.get("duration_ms") or 0)),
        "first_token_ms": max(0, int(attempt.get("first_token_ms") or 0)),
        "committed": bool(attempt.get("committed")),
        "rest_until": attempt.get("rest_until"),
        "prompt_tokens": max(0, int(attempt.get("prompt_tokens") or 0)),
        "completion_tokens": max(0, int(attempt.get("completion_tokens") or 0)),
        "total_tokens": max(0, int(attempt.get("total_tokens") or 0)),
    }


def _start_attempt_log(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    *,
    request_id: int | None,
    candidate: ModelCandidate,
    cache_hit: bool,
) -> int | None:
    """真正发起厂商调用前先写入「调用中」明细；失败换新连接重试。"""
    if request_id is None:
        return None
    kwargs = {
        "request_id": request_id,
        "provider": candidate.provider,
        "provider_name": candidate.provider_name,
        "model": candidate.model,
        "cache_hit": bool(cache_hit),
    }
    try:
        return usage.start_attempt(conn, **kwargs)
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
            return usage.start_attempt(retry_conn, **kwargs)
        except Exception:
            traceback.print_exc()
        finally:
            if retry_conn is not None:
                try:
                    retry_conn.close()
                except Exception:
                    pass
    return None


def _record_attempt_event(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    *,
    request_id: int | None,
    candidate: ModelCandidate,
    cache_hit: bool,
    attempt: dict,
) -> None:
    """一次性写入已结束的厂商尝试（跳过，或开始记录写入失败时的兜底）。"""
    if request_id is None:
        return
    fields = _attempt_event_fields(candidate, cache_hit, attempt)
    try:
        usage.log_attempt_event(conn, request_id=request_id, **fields)
        return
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
            usage.log_attempt_event(retry_conn, request_id=request_id, **fields)
            return
        except Exception:
            traceback.print_exc()
        finally:
            if retry_conn is not None:
                try:
                    retry_conn.close()
                except Exception:
                    pass


def _finish_attempt_log(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    *,
    attempt_id: int | None,
    request_id: int | None,
    candidate: ModelCandidate,
    cache_hit: bool,
    attempt: dict,
) -> None:
    """补齐厂商调用明细；原连接失效时换新连接重试，未创建明细时改为完整插入。"""
    if attempt_id is None:
        _record_attempt_event(
            conn,
            db_config,
            request_id=request_id,
            candidate=candidate,
            cache_hit=cache_hit,
            attempt=attempt,
        )
        return
    fields = _attempt_event_fields(candidate, cache_hit, attempt)
    update_fields = {
        key: fields[key]
        for key in (
            "status",
            "error_kind",
            "error",
            "duration_ms",
            "first_token_ms",
            "committed",
            "rest_until",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        )
    }
    try:
        usage.finish_attempt(conn, attempt_id, **update_fields)
        return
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
            usage.finish_attempt(retry_conn, attempt_id, **update_fields)
            return
        except Exception:
            traceback.print_exc()
        finally:
            if retry_conn is not None:
                try:
                    retry_conn.close()
                except Exception:
                    pass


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


def _sync_preferred_safely(
    conn: pymysql.connections.Connection,
    db_config: DatabaseConfig,
    user_id: int,
    preferred_key: str | None,
    *,
    image: bool = False,
) -> None:
    """把内存成功缓存同步到持久化：有值写入，无值清空；失败只留痕，不影响主链路。

    聊天与生图缓存分别落到 router_state 的不同列，清空时也互不影响。
    """
    if image:
        save = router_state.save_image_preferred
        clear = router_state.clear_image_preferred
        label = "生图"
    else:
        save = router_state.save_preferred
        clear = router_state.clear_preferred
        label = "聊天"
    if preferred_key:
        saved = save(conn, db_config, user_id, preferred_key)
    else:
        saved = clear(conn, db_config, user_id)
    if not saved:
        print(
            f"[router_state] 同步{label}成功缓存失败 user={user_id} preferred={preferred_key}",
            flush=True,
        )


def _query_int(
    query: dict[str, list[str]],
    name: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int = 200,
) -> int:
    """解析查询参数里的整数；缺省或非法时回退默认值，并夹紧到合法范围。"""
    raw = ((query.get(name) or [""])[0] or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


def normalize_messages(raw: object) -> tuple[list[dict] | None, str | None]:
    """规范化 messages：透传多模态图片分段，纯文本分段数组仍拼接为字符串。

    兼容策略：
    - content 为字符串：原样保留；
    - content 为分段数组：
      * 只含 text 分段 → 仍拼接为字符串（旧行为不变）；
      * 含 image_url 分段 → 保留整个数组原样透传给支持视觉的上游厂商；
      * 出现未知分段类型 → 明确报错，不静默吞掉内容。
    """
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
            text_parts: list[str] = []
            has_image = False
            for part in content:
                if not isinstance(part, dict):
                    return None, f"第 {index + 1} 条消息的 content 分段必须是对象"
                part_type = part.get("type")
                if part_type in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                elif part_type in ("image_url", "input_image"):
                    url_obj = part.get("image_url")
                    url = url_obj.get("url") if isinstance(url_obj, dict) else None
                    if not isinstance(url, str) or not url:
                        return None, f"第 {index + 1} 条消息的 image_url 分段缺少有效 url"
                    has_image = True
                else:
                    return None, f"第 {index + 1} 条消息的 content 分段类型不支持：{part_type}"
            # 含图片时保留整个分段数组原样透传（上游不支持视觉时由路由层切换）；
            # 纯文本分段仍拼接为字符串，保持旧行为。
            if not has_image:
                content = "\n".join(text_parts)
        if not isinstance(content, str) and not isinstance(content, list):
            return None, f"第 {index + 1} 条消息的 content 必须是字符串或分段数组"
        cleaned.append({"role": role, "content": content})
    return cleaned, None


def _image_failures_all_unsupported(attempts: list[dict]) -> bool:
    """判断生图失败是否全部因"模型不支持生图"——这是意图误判的信号，可回退聊天。

    额度用尽 / 鉴权失败 / 网络故障属于真实可用性问题，回退聊天只会重复失败，
    因此不触发回退，仍按 503 返回并保持原有错误信息。
    """
    errors = [a for a in attempts if a.get("status") == "error"]
    return bool(errors) and all(
        a.get("error_kind") in ("image_unsupported", "unsupported") for a in errors
    )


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
                if path == "/api/usage/report":
                    self._post_usage_report(conn)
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

        # ---------- 外部调用记录上报 ----------

        def _post_usage_report(self, conn: pymysql.connections.Connection) -> None:
            """供无法经过 /v1/chat/completions 的外部工作流（如钉钉机器人）上报模型调用。

            使用项目 API Key（Bearer sk-aima-...）鉴权，上报后立即写入 usage_logs，
            统计页会在下一次自动刷新时显示。
            """
            record = self._require_api_key(conn)
            if record is None:
                return
            try:
                data = self._read_json()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            status = str(data.get("status") or "success").strip().lower()
            if status not in {"success", "failed"}:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": "status 只能是 success 或 failed"}
                )
                return
            provider = str(data.get("provider") or "").strip().lower()
            model = str(data.get("model") or "").strip()
            if not provider or not model:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"error": "provider 与 model 不能为空"}
                )
                return
            provider_name = str(data.get("provider_name") or "").strip() or PROVIDER_NAMES.get(
                provider, provider
            )

            attempts = data.get("attempts") or []
            if not isinstance(attempts, list) or any(
                not isinstance(item, dict) for item in attempts
            ):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "attempts 必须是对象数组"})
                return

            def int_field(name: str) -> int:
                raw = data.get(name, 0)
                if raw in (None, ""):
                    return 0
                if isinstance(raw, bool):
                    raise ValueError(f"{name} 必须是非负整数")
                try:
                    value = int(raw)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{name} 必须是非负整数") from exc
                if value < 0:
                    raise ValueError(f"{name} 必须是非负整数")
                return value

            try:
                duration_ms = int_field("duration_ms")
                prompt_tokens = int_field("prompt_tokens")
                completion_tokens = int_field("completion_tokens")
                total_tokens = int_field("total_tokens")
                if "failover_count" in data and data.get("failover_count") not in (None, ""):
                    failover_count = int_field("failover_count")
                else:
                    failover_count = count_failovers(attempts)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            _touch_last_used_safely(conn, self.context.db_config, record["id"])
            ok = _persist_usage_log(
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
                attempts=attempts,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                error=str(data.get("error") or ""),
            )
            if not ok:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "调用记录写入失败，请稍后重试上报"},
                )
                return
            self._send_json(HTTPStatus.CREATED, {"ok": True})

        # ---------- 统计与渠道 ----------

        def _get_stats(self, conn: pymysql.connections.Connection, query: dict[str, list[str]]) -> None:
            user = self._require_user(conn)
            if user is None:
                return
            key_id = ((query.get("key_id") or [""])[0] or "").strip() or None
            recent_page = _query_int(query, "recent_page", 1, minimum=1, maximum=1_000_000)
            recent_page_size = _query_int(query, "recent_page_size", 5, minimum=1, maximum=200)
            data = usage.get_stats(
                conn,
                user_id=user["id"],
                api_key_id=key_id,
                recent_page=recent_page,
                recent_page_size=recent_page_size,
            )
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

            # 停用只影响路由候选，不影响拉取模型列表；已保存密钥仍可复用
            base_url = str(data.get("base_url") or "").strip() or definition.default_base_url
            api_key = str(data.get("api_key") or "").strip()
            if not api_key:
                api_key = provider_configs.get_api_key_for_fetch(conn, definition.id, user["id"])
            try:
                models = self.context.models_fetcher(base_url, api_key, definition.id)
            except ModelFetchError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            fallback_reason = next(
                (str(item.get("fallback_reason") or "") for item in models if item.get("fallback")),
                "",
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "provider": definition.id,
                    "provider_name": definition.name,
                    "models": models,
                    # 以本次拉取的实际识别结果为准，而非厂商白名单：通用识别对非白名单厂商同样生效
                    "auto_billing": any(item.get("auto") for item in models),
                    # 厂商未实现 /models（如讯飞星火）时回退到内置默认模型，前端需明确提示
                    "fallback": any(item.get("fallback") for item in models),
                    "fallback_reason": fallback_reason,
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
            # 读取请求体后再落「进行中」记录，以便把 stream 标记一并写入；
            # 请求体无效时 log_call 会走完整插入兜底，仍保证每次请求都留痕。
            log_id: int | None = None
            stream = False
            include_usage = False
            messages: list = []  # 请求体解析后填入，供上下文构成统计使用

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
                stream: bool = False,
                first_token_ms: int = 0,
            ) -> None:
                """每一次进入本接口的请求都留痕（成功/失败一致记录）。"""
                # 上下文构成只存按角色的 token/条数统计，不保存任何提示词原文。
                context = analyze_context_composition(messages)
                duration_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
                ok = _finish_usage_log(
                    conn,
                    self.context.db_config,
                    log_id,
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
                    stream=stream,
                    first_token_ms=first_token_ms,
                    context=context,
                )
                print(
                    f"[usage] chat done log_id={log_id} status={status} "
                    f"provider={provider} model={model} duration_ms={duration_ms} saved={ok}",
                    flush=True,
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

            options = {}
            for name in ("max_tokens", "max_completion_tokens"):
                value = data.get(name)
                if value is not None:
                    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                        log_call(status="failed", error=f"{name} 必须是正整数")
                        self._send_openai_error(HTTPStatus.BAD_REQUEST, f"{name} 必须是正整数", "invalid_request_error", "invalid_parameter")
                        return
                    options[name] = value
            if len(options) > 1:
                log_call(status="failed", error="不能同时指定 max_tokens 和 max_completion_tokens")
                self._send_openai_error(HTTPStatus.BAD_REQUEST, "不能同时指定 max_tokens 和 max_completion_tokens", "invalid_request_error", "invalid_parameter")
                return

            raw_stream = data.get("stream") is True
            stream_options = data.get("stream_options")
            include_usage = isinstance(stream_options, dict) and (
                stream_options.get("include_usage") is True
            )
            # 模型是否具备生图能力由厂商在调用时决定：命中生图意图就逐个模型尝试生图接口，
            # 生成失败自动切换下一个模型，不再依赖 image: 前缀手工标记。
            is_image = bool(image_prompt(messages))
            # 图片请求不改走流式：仍返回普通 JSON，日志也按非流式记录
            stream = raw_stream and not is_image
            log_id = _start_usage_log(
                conn,
                self.context.db_config,
                user_id=record["user_id"],
                api_key_id=record["id"],
                stream=stream,
            )
            print(
                f"[usage] chat start key={record['id']} log_id={log_id} stream={stream}",
                flush=True,
            )

            def on_attempt_start(candidate: ModelCandidate, cache_hit: bool) -> object:
                return _start_attempt_log(
                    conn,
                    self.context.db_config,
                    request_id=log_id,
                    candidate=candidate,
                    cache_hit=cache_hit,
                )

            def on_attempt_finish(
                attempt_id: object, candidate: ModelCandidate, attempt: dict
            ) -> None:
                _finish_attempt_log(
                    conn,
                    self.context.db_config,
                    attempt_id=attempt_id if isinstance(attempt_id, int) else None,
                    request_id=log_id,
                    candidate=candidate,
                    cache_hit=bool(attempt.get("cache_hit")),
                    attempt=attempt,
                )

            def on_attempt_skip(
                candidate: ModelCandidate, cache_hit: bool, attempt: dict
            ) -> None:
                _record_attempt_event(
                    conn,
                    self.context.db_config,
                    request_id=log_id,
                    candidate=candidate,
                    cache_hit=cache_hit,
                    attempt=attempt,
                )

            def send_sse_headers(headers: dict[str, str]) -> None:
                try:
                    self.send_response(HTTPStatus.OK)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.flush()
                except OSError as exc:
                    raise ClientDisconnected() from exc

            relay: StreamRelay | None = None
            if stream:
                relay = StreamRelay(
                    send_headers=send_sse_headers,
                    write=self.wfile.write,
                    flush=self.wfile.flush,
                    clock=self.context.clock,
                    hold_after=self.context.stream_hold_heartbeat,
                    keepalive_every=self.context.stream_keepalive,
                    emit_usage_to_client=include_usage,
                )

            try:
                if is_image:
                    # 图片请求不支持流式，仍返回普通 JSON（与旧行为一致）
                    try:
                        result = router.route_image(
                            messages,
                            options=options,
                            on_attempt_start=on_attempt_start,
                            on_attempt_finish=on_attempt_finish,
                            on_attempt_skip=on_attempt_skip,
                        )
                    except AllModelsExhaustedError as image_exc:
                        # 意图误判兜底：所有模型都"不支持生图"时，把同一条消息按聊天重试。
                        # 额度/鉴权/网络等真实故障不回退，仍按下方 503 处理。
                        if not _image_failures_all_unsupported(image_exc.attempts):
                            raise
                        is_image = False  # 缓存同步与日志都改走聊天分支
                        image_attempts = image_exc.attempts
                        try:
                            result = router.route(
                                messages,
                                options=options,
                                on_attempt_start=on_attempt_start,
                                on_attempt_finish=on_attempt_finish,
                                on_attempt_skip=on_attempt_skip,
                            )
                        except (AllModelsExhaustedError, RequestRejectedError) as chat_exc:
                            # 聊天也失败：保留"先生图失败→再聊天失败"完整明细再向上抛
                            chat_exc.attempts = image_attempts + chat_exc.attempts
                            chat_exc.failover_count = count_failovers(chat_exc.attempts)
                            raise
                        # 把生图失败尝试并入最终明细，路由标签页能看到"先生图失败→改聊天成功"全过程
                        result.attempts = image_attempts + result.attempts
                        result.failover_count = count_failovers(result.attempts)
                elif relay is not None:
                    result = router.route_stream(
                        messages,
                        relay=relay,
                        options=options,
                        on_attempt_start=on_attempt_start,
                        on_attempt_finish=on_attempt_finish,
                        on_attempt_skip=on_attempt_skip,
                    )
                else:
                    result = router.route(
                        messages,
                        options=options,
                        on_attempt_start=on_attempt_start,
                        on_attempt_finish=on_attempt_finish,
                        on_attempt_skip=on_attempt_skip,
                    )
            except RequestRejectedError as exc:
                _touch_last_used_safely(conn, self.context.db_config, record["id"])
                provider, provider_name, model = usage.last_attempt_target(exc.attempts)
                log_call(
                    status="failed",
                    provider=provider,
                    provider_name=provider_name,
                    model=model,
                    failover_count=exc.failover_count,
                    attempts=exc.attempts,
                    error=str(exc),
                    stream=stream,
                )
                if relay is not None and relay.headers_sent:
                    return
                self._send_openai_error(
                    exc.policy.client_http_status,
                    str(exc),
                    "invalid_request_error",
                    exc.policy.code or exc.policy.kind,
                    attempts=exc.attempts,
                )
                return
            except AllModelsExhaustedError as exc:  # noqa: PERF203
                _touch_last_used_safely(conn, self.context.db_config, record["id"])
                provider, provider_name, model = usage.last_attempt_target(exc.attempts)
                log_call(
                    status="failed",
                    provider=provider,
                    provider_name=provider_name,
                    model=model,
                    failover_count=exc.failover_count,
                    attempts=exc.attempts,
                    error=str(exc),
                    stream=stream,
                )
                if exc.headers_sent or (relay is not None and relay.headers_sent):
                    # route_stream 已在 SSE 中写入错误事件与 [DONE]，不能再写 JSON
                    return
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
                log_call(status="failed", error=f"内部错误：{exc}", stream=stream)
                if relay is not None and relay.headers_sent:
                    try:
                        relay.fail(500, "服务内部错误", "internal_error")
                        relay.finish()
                    except ClientDisconnected:
                        pass
                    return
                self._send_openai_error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "服务内部错误",
                    "server_error",
                    "internal_error",
                )
                return
            finally:
                # 把内存中的成功缓存同步到持久化：成功则写入，失败已清缓存则清空。
                # 聊天与生图分别同步各自的缓存列，互不覆盖。
                # router_state 内部已做连接重试与失败降级，这里不影响主链路。
                if is_image:
                    _sync_preferred_safely(
                        conn,
                        self.context.db_config,
                        record["user_id"],
                        router.image_preferred_key,
                        image=True,
                    )
                else:
                    _sync_preferred_safely(
                        conn,
                        self.context.db_config,
                        record["user_id"],
                        router.preferred_key,
                    )

            _touch_last_used_safely(conn, self.context.db_config, record["id"])
            if result.failed:
                log_call(
                    status="failed",
                    provider=result.provider,
                    provider_name=result.provider_name,
                    model=result.model,
                    failover_count=result.failover_count,
                    attempts=result.attempts,
                    error=result.error or result.error_kind or "流式响应失败",
                    stream=stream,
                    first_token_ms=result.first_token_ms,
                )
                return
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
                stream=stream,
                first_token_ms=result.first_token_ms,
            )
            if result.streamed:
                # 流式内容已由 StreamRelay 写完（含 [DONE]），不能再写 JSON
                return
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
        health=HealthStore(db_config),
        lanes=LanePool(
            max_concurrency=_env_int("AI_CANDIDATE_MAX_CONCURRENCY", 3),
            wait_seconds=_env_float("AI_CANDIDATE_QUEUE_SECONDS", 5.0),
        ),
        catalog=ModelCatalog(db_config),
        stream_total_timeout=_env_float("AI_STREAM_TOTAL_TIMEOUT_SECONDS", 600.0),
        stream_hold_heartbeat=_env_float("AI_STREAM_HOLD_HEARTBEAT_SECONDS", 3.0),
        stream_keepalive=_env_float("AI_STREAM_KEEPALIVE_SECONDS", 5.0, minimum=0.05),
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
