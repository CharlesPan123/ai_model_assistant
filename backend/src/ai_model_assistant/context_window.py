"""上下文窗口预检：内置模型窗口目录 + ``model_catalog`` 表覆盖 + 启发式 token 估算。

设计取舍：
- 不引入 tokenizer 依赖，按「宽字符（CJK/假名/韩文/全角/emoji）1 token、其余约 3.5 字符/token」
  加消息/回复预留开销做保守估算；
- 窗口未知（没有 meta）时返回 ``unknown`` 并放行；
- 估算偏保守：误判 overflow 只会跳过该候选（仍有其他候选可服务或返回 400），
  误判 ok 时上游 400 会被 ``context_overflow`` 分类兜住，不会冷却厂商。
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

import pymysql

from .config import DatabaseConfig

ASCII_CHARS_PER_TOKEN = 3.5
IMAGE_PART_TOKENS = 1000
MESSAGE_OVERHEAD_TOKENS = 4
REQUEST_OVERHEAD_TOKENS = 3
DEFAULT_OUTPUT_RESERVE_TOKENS = 1024
MIN_OUTPUT_RESERVE_TOKENS = 256
DEFAULT_SAFETY_FACTOR = 1.15
DEFAULT_CATALOG_TTL_SECONDS = 86400.0


@dataclass(frozen=True)
class ModelMeta:
    context_window: int | None = None
    max_output_tokens: int | None = None
    source: str = "builtin"


# 规范化模型名（小写、去 org/ 前缀、去 :free 后缀）-> 元数据。
# 只填相对确定的窗口；不确定的模型宁可不填（未知会放行，不会误拒）。
BUILTIN_META: dict[str, ModelMeta] = {
    "glm-4-flash": ModelMeta(128_000, 16_384, "builtin"),
    "glm-4-air": ModelMeta(128_000, 16_384, "builtin"),
    "glm-4.5-flash": ModelMeta(128_000, 16_384, "builtin"),
    "glm-4.5": ModelMeta(128_000, 16_384, "builtin"),
    "deepseek-chat": ModelMeta(64_000, 8_192, "builtin"),
    "deepseek-reasoner": ModelMeta(64_000, 8_192, "builtin"),
    "qwen2.5-7b-instruct": ModelMeta(32_768, 8_192, "builtin"),
    "qwen3-8b": ModelMeta(32_768, 8_192, "builtin"),
    "qwen-turbo": ModelMeta(128_000, 8_192, "builtin"),
    "llama-3.3-70b-versatile": ModelMeta(131_072, 32_768, "builtin"),
    "llama-3.1-8b-instant": ModelMeta(131_072, 32_768, "builtin"),
    "llama-3.3-70b-instruct": ModelMeta(131_072, 32_768, "builtin"),
    "gpt-oss-120b": ModelMeta(131_072, 32_768, "builtin"),
    "gemini-2.0-flash": ModelMeta(1_048_576, 8_192, "builtin"),
    "gemini-2.5-flash": ModelMeta(1_048_576, 65_536, "builtin"),
    "ernie-speed-128k": ModelMeta(128_000, 4_096, "builtin"),
    "command-a-03-2025": ModelMeta(256_000, 8_192, "builtin"),
    "doubao-lite-32k": ModelMeta(32_768, 4_096, "builtin"),
}


def normalize_model_name(model: object) -> str:
    """模型名规范化：小写、去 ``:free`` 后缀、去 ``org/`` 前缀（取最后一段）。"""
    name = str(model or "").strip().lower()
    if not name:
        return ""
    if name.endswith(":free"):
        name = name[: -len(":free")]
    name = name.rsplit("/", 1)[-1]
    return name.strip()


def _is_wide_char(code: int) -> bool:
    return (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
        or 0x1F300 <= code <= 0x1FAFF
        or 0x20000 <= code <= 0x3FFFD
    )


def estimate_text_tokens(text: object) -> int:
    """估算文本 token 数：宽字符 1 个/token，其余按 3.5 字符/token 向上取整。"""
    if not text:
        return 0
    content = str(text)
    wide = 0
    narrow = 0
    for char in content:
        if _is_wide_char(ord(char)):
            wide += 1
        else:
            narrow += 1
    return wide + int(math.ceil(narrow / ASCII_CHARS_PER_TOKEN))


def estimate_content_tokens(content: object) -> int:
    """估算单条消息 content 的 token 数（支持字符串与多模态分段数组）。"""
    if isinstance(content, str):
        return estimate_text_tokens(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                part_type = str(part.get("type") or "")
                if part_type in ("text", "input_text", "output_text"):
                    text = part.get("text")
                    total += estimate_text_tokens(text if isinstance(text, str) else "")
                else:
                    # image_url / input_image / audio 等非文本分段：按固定常量粗估
                    total += IMAGE_PART_TOKENS
            else:
                total += estimate_text_tokens(part)
        return total
    if content is None:
        return 0
    return estimate_text_tokens(content)


def estimate_messages_tokens(messages: Iterable[object]) -> int:
    """估算整组消息的输入 token 数（含每条消息与整个请求的固定开销）。"""
    total = REQUEST_OVERHEAD_TOKENS
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        total += MESSAGE_OVERHEAD_TOKENS
        total += estimate_content_tokens(message.get("content"))
    return total


def analyze_context_composition(messages: Iterable[object]) -> dict:
    """按角色统计上下文构成，只返回数字（token / 条数 / 图片分段数），不含任何原文。

    用于用量页的"上下文构成"展示：让用户看出提示词里 system / user / assistant
    各占多少，而服务端不保存提示词文字（符合隐私承诺）。
    """
    by_role: dict[str, dict] = {}
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "unknown")
        bucket = by_role.setdefault(
            role, {"tokens": 0, "messages": 0, "image_parts": 0}
        )
        bucket["messages"] += 1
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping):
                    part_type = str(part.get("type") or "")
                    if part_type in ("image_url", "input_image"):
                        bucket["image_parts"] += 1
        bucket["tokens"] += estimate_content_tokens(content)
    return {
        "total_tokens": estimate_messages_tokens(messages),
        "by_role": by_role,
    }


def estimate_required_tokens(
    messages: Iterable[object],
    options: dict | None,
    context_window: int,
    *,
    safety_factor: float = DEFAULT_SAFETY_FACTOR,
) -> int:
    """估算完成本次请求需要的总窗口：输入估算 * 安全系数 + 输出预留。"""
    estimated = estimate_messages_tokens(messages)
    raw_reserve = 0
    if isinstance(options, dict):
        raw_reserve = options.get("max_tokens") or options.get("max_completion_tokens") or 0
    try:
        requested = int(raw_reserve)
    except (TypeError, ValueError):
        requested = 0
    if requested <= 0:
        requested = DEFAULT_OUTPUT_RESERVE_TOKENS
    window = max(1, int(context_window))
    reserve = min(requested, max(MIN_OUTPUT_RESERVE_TOKENS, window // 4))
    factor = float(safety_factor) if safety_factor and safety_factor >= 1.0 else 1.0
    return int(estimated * factor) + reserve


def fit_window(
    messages: Iterable[object],
    options: dict | None,
    meta: ModelMeta | None,
    *,
    safety_factor: float = DEFAULT_SAFETY_FACTOR,
) -> str:
    """返回 ``ok`` / ``unknown`` / ``overflow``。窗口未知或未配置时返回 ``unknown``（放行）。"""
    if meta is None or not meta.context_window:
        return "unknown"
    needed = estimate_required_tokens(
        messages, options, meta.context_window, safety_factor=safety_factor
    )
    return "overflow" if needed > meta.context_window else "ok"


class ModelCatalog:
    """模型窗口目录：内置表 + ``model_catalog`` 表覆盖（``provider='*'`` 按规范化模型名通配）。"""

    def __init__(
        self,
        db_config: DatabaseConfig | None = None,
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: float = DEFAULT_CATALOG_TTL_SECONDS,
    ) -> None:
        self._db_config = db_config
        self._clock = clock
        self._ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.RLock()
        self._rows: dict[tuple[str, str], ModelMeta] = {}
        self._loaded_at: float | None = None

    def update_from_rows(self, rows: Iterable[Mapping[str, object]]) -> None:
        """用数据库行刷新缓存（也供测试直接注入）。provider='*' 的行按规范化模型名索引。"""
        parsed: dict[tuple[str, str], ModelMeta] = {}
        for row in rows or []:
            provider = str(row.get("provider") or "").strip().lower()
            model = str(row.get("model") or "").strip().lower()
            if not provider or not model:
                continue
            context_window = _positive_int(row.get("context_window"))
            max_output_tokens = _positive_int(row.get("max_output_tokens"))
            if context_window is None:
                continue
            key_model = normalize_model_name(model) if provider == "*" else model
            if not key_model:
                continue
            parsed[(provider, key_model)] = ModelMeta(
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                source=str(row.get("source") or "manual"),
            )
        with self._lock:
            self._rows = parsed

    def ensure_loaded(self, conn: pymysql.connections.Connection | None) -> None:
        """TTL 过期时从 ``model_catalog`` 重新加载；失败保留旧值并延迟重试。"""
        now = self._clock()
        with self._lock:
            if self._loaded_at is not None and now - self._loaded_at < self._ttl:
                return
        if conn is None:
            with self._lock:
                self._loaded_at = now
            return
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT provider, model, context_window, max_output_tokens, source "
                    "FROM model_catalog"
                )
                rows = cursor.fetchall() or []
        except Exception:
            with self._lock:
                # 失败后最多 60 秒再重试，避免每个请求都查库；保留已有缓存
                self._loaded_at = now - self._ttl + min(60.0, self._ttl)
            return
        self.update_from_rows(rows)
        with self._lock:
            self._loaded_at = now

    # 设计稿中的方法名别名：load(conn) 等价于 ensure_loaded(conn)
    def load(self, conn: pymysql.connections.Connection | None) -> None:
        self.ensure_loaded(conn)

    def meta(self, provider: str, model: str) -> ModelMeta | None:
        """查询顺序：表内精确 (provider, model) → 表内通配 ('*', 规范化模型名) → 内置表。"""
        provider_id = str(provider or "").strip().lower()
        model_name = str(model or "").strip().lower()
        if not model_name:
            return None
        normalized = normalize_model_name(model_name)
        with self._lock:
            exact = self._rows.get((provider_id, model_name))
            if exact is not None:
                return exact
            wildcard = self._rows.get(("*", normalized))
            if wildcard is not None:
                return wildcard
        return BUILTIN_META.get(normalized)


def _positive_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None
