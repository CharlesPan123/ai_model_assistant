"""模型厂商配置（MySQL）：每个用户在页面中独立配置自己的各厂商 API Key、模型、计费类型、免费截止时间与优先级。

每个用户相当于独立租户，`provider_configs` 以 `(user_id, provider)` 为主键，配置仅本人可见可用。
厂商 API Key 使用 Fernet 加密后存入 `provider_configs.api_key_cipher`，接口只返回脱敏信息，
完整密钥永远不会再下发给前端。
"""

from __future__ import annotations

import time

import pymysql

from .db import db_to_epoch, epoch_to_db
from .providers.registry import (
    PROVIDER_DEFS,
    ModelCandidate,
    build_candidates_from_configs,
    get_provider_def,
    parse_billing_type,
    parse_free_until,
    parse_model_specs,
)
from .security import decrypt_secret, encrypt_secret

MAX_API_KEY_LENGTH = 512
MAX_BASE_URL_LENGTH = 255
MAX_MODELS_LENGTH = 1000
MAX_FREE_UNTIL_LENGTH = 64


class ProviderConfigError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _mask(last4: str) -> str:
    return f"••••{last4}" if last4 else ""


def _fetch_rows(conn: pymysql.connections.Connection, user_id: int) -> dict[str, dict]:
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT pc.*, u.username AS updated_by_username
            FROM provider_configs pc
            LEFT JOIN users u ON u.id = pc.updated_by
            WHERE pc.user_id = %s
            """,
            (user_id,),
        )
        rows = cursor.fetchall()
    return {row["provider"]: row for row in rows}


def _item_from_row(definition, row: dict | None) -> dict:
    row = row or {}
    has_key = bool(row.get("api_key_cipher"))
    if row:
        priority = int(row.get("priority", definition.default_priority))
        enabled = bool(row.get("enabled", 1))
        billing_type = row.get("billing_type") or definition.default_billing_type
    else:
        priority = definition.default_priority
        enabled = True
        billing_type = definition.default_billing_type
    return {
        "id": definition.id,
        "name": definition.name,
        "note": definition.note,
        "default_base_url": definition.default_base_url,
        "default_models": list(definition.default_models),
        "default_priority": definition.default_priority,
        "default_billing_type": definition.default_billing_type,
        "has_key": has_key,
        "api_key_masked": _mask(row.get("api_key_last4") or "") if has_key else "",
        "base_url": row.get("base_url") or "",
        "models": row.get("models") or "",
        "billing_type": billing_type,
        "free_until": row.get("free_until") or "",
        "enabled": enabled,
        "priority": priority,
        "updated_at": db_to_epoch(row.get("updated_at")),
        "updated_by": row.get("updated_by") or None,
        "updated_by_username": row.get("updated_by_username") or "",
    }


def list_configs(conn: pymysql.connections.Connection, user_id: int) -> list[dict]:
    """返回当前用户所有内置厂商的配置（含未配置的），API Key 仅返回脱敏信息。"""
    rows = _fetch_rows(conn, user_id)
    return [_item_from_row(definition, rows.get(definition.id)) for definition in PROVIDER_DEFS]


def get_config(conn: pymysql.connections.Connection, provider_id: str, user_id: int) -> dict:
    definition = get_provider_def(provider_id)
    if definition is None:
        raise ProviderConfigError("未知的模型厂商", status=404)
    rows = _fetch_rows(conn, user_id)
    return _item_from_row(definition, rows.get(definition.id))


def _parse_bool(value: object, field_label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ProviderConfigError(f"{field_label}必须是布尔值")


def upsert_config(
    conn: pymysql.connections.Connection, provider_id: str, actor: dict, payload: dict
) -> dict:
    """新增或更新厂商配置；api_key 留空表示保持原密钥不变，clear_api_key=true 表示清除密钥。"""
    definition = get_provider_def(provider_id)
    if definition is None:
        raise ProviderConfigError("未知的模型厂商", status=404)
    if not isinstance(payload, dict):
        raise ProviderConfigError("请求体必须是 JSON 对象")

    provider = definition.id
    user_id = actor["id"]
    current = _fetch_rows(conn, user_id).get(provider, {})

    cipher = current.get("api_key_cipher") or None
    last4 = current.get("api_key_last4") or ""
    if payload.get("clear_api_key") is True:
        cipher, last4 = None, ""
    else:
        raw_key = payload.get("api_key")
        if raw_key is not None:
            if not isinstance(raw_key, str):
                raise ProviderConfigError("API Key 必须是字符串")
            raw_key = raw_key.strip()
            if raw_key:
                if len(raw_key) > MAX_API_KEY_LENGTH:
                    raise ProviderConfigError(f"API Key 长度不能超过 {MAX_API_KEY_LENGTH} 个字符")
                try:
                    cipher = encrypt_secret(raw_key)
                except Exception as exc:  # noqa: BLE001
                    raise ProviderConfigError("API Key 加密失败，请检查后端密钥文件权限", status=500) from exc
                last4 = raw_key[-4:]

    base_url = payload.get("base_url", current.get("base_url", ""))
    if base_url is None:
        base_url = ""
    if not isinstance(base_url, str):
        raise ProviderConfigError("接口地址必须是字符串")
    base_url = base_url.strip().rstrip("/")
    if len(base_url) > MAX_BASE_URL_LENGTH:
        raise ProviderConfigError(f"接口地址不能超过 {MAX_BASE_URL_LENGTH} 个字符")
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise ProviderConfigError("接口地址需以 http:// 或 https:// 开头")
    effective_base_url = base_url or definition.default_base_url
    if "{" in effective_base_url or "}" in effective_base_url:
        raise ProviderConfigError(
            "接口地址仍包含 {account_id} 之类的占位符，请替换为实际地址后再保存"
        )

    free_until = payload.get("free_until", current.get("free_until", ""))
    if free_until is None:
        free_until = ""
    if not isinstance(free_until, str):
        raise ProviderConfigError("免费截止时间必须是字符串")
    free_until = free_until.strip()
    if len(free_until) > MAX_FREE_UNTIL_LENGTH:
        raise ProviderConfigError(f"免费截止时间不能超过 {MAX_FREE_UNTIL_LENGTH} 个字符")
    try:
        provider_free_until = parse_free_until(free_until)
    except ValueError as exc:
        raise ProviderConfigError(str(exc)) from exc

    models = payload.get("models", current.get("models", ""))
    if models is None:
        models = ""
    if not isinstance(models, str):
        raise ProviderConfigError("模型列表必须是字符串")
    models = models.strip()
    if len(models) > MAX_MODELS_LENGTH:
        raise ProviderConfigError(f"模型列表不能超过 {MAX_MODELS_LENGTH} 个字符")
    try:
        specs = parse_model_specs(models or None, definition.default_models, provider_free_until)
    except ValueError as exc:
        raise ProviderConfigError(str(exc)) from exc
    if not specs:
        raise ProviderConfigError("至少需要配置一个模型")

    if "enabled" in payload:
        enabled = _parse_bool(payload.get("enabled"), "启用状态")
    else:
        enabled = bool(current.get("enabled", 1)) if current else True

    if "billing_type" in payload and payload.get("billing_type") not in (None, ""):
        billing_raw = payload.get("billing_type")
        if not isinstance(billing_raw, str):
            raise ProviderConfigError("计费类型必须是字符串")
        try:
            billing_type = parse_billing_type(billing_raw)
        except ValueError as exc:
            raise ProviderConfigError(str(exc)) from exc
    else:
        billing_type = (
            current.get("billing_type") or definition.default_billing_type
            if current
            else definition.default_billing_type
        )
        try:
            billing_type = parse_billing_type(billing_type)
        except ValueError:
            billing_type = definition.default_billing_type

    if "priority" in payload and payload.get("priority") not in (None, ""):
        priority_raw = payload.get("priority")
        if isinstance(priority_raw, bool):
            raise ProviderConfigError("优先级必须是 0-9999 的整数")
        try:
            priority = int(str(priority_raw).strip())
        except (TypeError, ValueError) as exc:
            raise ProviderConfigError("优先级必须是 0-9999 的整数") from exc
        if not 0 <= priority <= 9999:
            raise ProviderConfigError("优先级必须是 0-9999 的整数")
    else:
        priority = int(current.get("priority", definition.default_priority)) if current else definition.default_priority

    now = epoch_to_db(time.time())
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO provider_configs (
                user_id, provider, api_key_cipher, api_key_last4, base_url, models, billing_type,
                free_until, enabled, priority, updated_by, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                api_key_cipher = VALUES(api_key_cipher),
                api_key_last4 = VALUES(api_key_last4),
                base_url = VALUES(base_url),
                models = VALUES(models),
                billing_type = VALUES(billing_type),
                free_until = VALUES(free_until),
                enabled = VALUES(enabled),
                priority = VALUES(priority),
                updated_by = VALUES(updated_by),
                updated_at = VALUES(updated_at)
            """,
            (
                user_id,
                provider,
                cipher,
                last4 if last4 else "",
                base_url,
                models,
                billing_type,
                free_until,
                1 if enabled else 0,
                priority,
                actor["id"],
                now if not current else (current.get("created_at") or now),
                now,
            ),
        )
    conn.commit()
    return get_config(conn, provider, user_id)


def delete_config(conn: pymysql.connections.Connection, provider_id: str, actor: dict) -> None:
    definition = get_provider_def(provider_id)
    if definition is None:
        raise ProviderConfigError("未知的模型厂商", status=404)
    with conn.cursor() as cursor:
        cursor.execute(
            "DELETE FROM provider_configs WHERE user_id = %s AND provider = %s",
            (actor["id"], definition.id),
        )
    conn.commit()


def get_api_key_for_fetch(
    conn: pymysql.connections.Connection, provider_id: str, user_id: int
) -> str:
    """返回当前用户已保存的某厂商明文 Key（解密），未配置、已停用或解密失败时返回空串。

    仅用于「拉取模型列表」时复用已保存密钥，避免用户在表单里重新填写；返回值不会下发前端。
    已停用的厂商在停用期间不允许使用已保存的密钥。
    """
    definition = get_provider_def(provider_id)
    if definition is None:
        return ""
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT api_key_cipher FROM provider_configs "
            "WHERE user_id = %s AND provider = %s AND enabled = 1",
            (user_id, definition.id),
        )
        row = cursor.fetchone()
    cipher = row.get("api_key_cipher") if row else None
    if not cipher:
        return ""
    try:
        return decrypt_secret(cipher)
    except ValueError:
        return ""


def load_candidates(conn: pymysql.connections.Connection, user_id: int) -> list[ModelCandidate]:
    """读取当前用户「已启用」的厂商配置并构造排序后的模型候选列表（供该用户专属路由器使用）。

    停用（enabled=0）的厂商在数据库查询阶段就被过滤掉，绝不会被解密复用或提供给任何调用方。
    """
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT * FROM provider_configs
            WHERE user_id = %s AND enabled = 1
            """,
            (user_id,),
        )
        rows = {row["provider"]: row for row in cursor.fetchall()}
    configs: dict[str, dict] = {}
    for provider, row in rows.items():
        api_key = ""
        cipher = row.get("api_key_cipher")
        if cipher:
            try:
                api_key = decrypt_secret(cipher)
            except ValueError:
                api_key = ""
        configs[provider] = {
            "api_key": api_key,
            "base_url": row.get("base_url") or "",
            "models": row.get("models") or "",
            "billing_type": row.get("billing_type") or "free",
            "free_until": row.get("free_until") or "",
            "enabled": bool(row.get("enabled", 1)),
            "priority": int(row.get("priority", 100)),
        }
    return build_candidates_from_configs(configs)
