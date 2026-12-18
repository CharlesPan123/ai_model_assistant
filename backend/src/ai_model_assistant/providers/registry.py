"""免费模型渠道定义与配置解析。

管理员在后台页面配置各厂商的 API Key、模型列表与免费截止时间（保存在 MySQL `provider_configs` 表），
统一走 OpenAI 兼容协议。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping


@dataclass(frozen=True)
class ProviderDef:
    id: str
    name: str
    env_prefix: str
    default_base_url: str
    default_models: tuple[str, ...]
    default_priority: int = 100
    extra_key_envs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelCandidate:
    provider: str
    provider_name: str
    model: str
    base_url: str
    api_key: str
    free_until: float | None = None
    priority: int = 100

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


PROVIDER_DEFS: tuple[ProviderDef, ...] = (
    ProviderDef(
        id="zhipu",
        name="智谱 BigModel",
        env_prefix="ZHIPU",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_models=("glm-4-flash",),
        default_priority=10,
    ),
    ProviderDef(
        id="deepseek",
        name="DeepSeek",
        env_prefix="DEEPSEEK",
        default_base_url="https://api.deepseek.com/v1",
        default_models=("deepseek-chat",),
        default_priority=20,
    ),
    ProviderDef(
        id="siliconflow",
        name="硅基流动 SiliconFlow",
        env_prefix="SILICONFLOW",
        default_base_url="https://api.siliconflow.cn/v1",
        default_models=("Qwen/Qwen2.5-7B-Instruct",),
        default_priority=30,
    ),
    ProviderDef(
        id="dashscope",
        name="通义千问 DashScope",
        env_prefix="DASHSCOPE",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_models=("qwen-turbo",),
        default_priority=40,
    ),
    ProviderDef(
        id="groq",
        name="Groq",
        env_prefix="GROQ",
        default_base_url="https://api.groq.com/openai/v1",
        default_models=("llama-3.3-70b-versatile",),
        default_priority=50,
    ),
    ProviderDef(
        id="openrouter",
        name="OpenRouter",
        env_prefix="OPENROUTER",
        default_base_url="https://openrouter.ai/api/v1",
        default_models=("meta-llama/llama-3.3-70b-instruct:free",),
        default_priority=60,
    ),
    ProviderDef(
        id="gemini",
        name="Google Gemini",
        env_prefix="GEMINI",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_models=("gemini-2.0-flash",),
        default_priority=70,
        extra_key_envs=("GOOGLE_API_KEY",),
    ),
)

PROVIDER_NAMES: dict[str, str] = {definition.id: definition.name for definition in PROVIDER_DEFS}
PROVIDER_DEFS_BY_ID: dict[str, ProviderDef] = {definition.id: definition for definition in PROVIDER_DEFS}
_PROVIDER_ORDER: dict[str, int] = {definition.id: index for index, definition in enumerate(PROVIDER_DEFS)}


def get_provider_def(provider_id: str) -> ProviderDef | None:
    return PROVIDER_DEFS_BY_ID.get((provider_id or "").strip().lower())


def parse_free_until(value: str | None) -> float | None:
    """解析免费截止时间（ISO 8601），返回 epoch 秒；空值返回 None。"""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"免费截止时间格式无效：{value!r}（示例：2026-12-31T23:59:59+08:00）"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def parse_model_specs(
    raw: str | None,
    defaults: tuple[str, ...],
    provider_free_until: float | None = None,
) -> list[tuple[str, float | None]]:
    """解析模型列表，支持 `模型名@免费截止时间`；未填写则使用默认模型。"""
    specs: list[tuple[str, float | None]] = []
    items = raw.split(",") if raw and raw.strip() else list(defaults)
    for item in items:
        text = item.strip()
        if not text:
            continue
        if "@" in text:
            model, until_text = text.rsplit("@", 1)
            model = model.strip()
            until = parse_free_until(until_text)
        else:
            model = text
            until = provider_free_until
        if model:
            specs.append((model, until))
    return specs


def build_candidates_from_configs(configs: Mapping[str, Mapping[str, object]]) -> list[ModelCandidate]:
    """根据后台保存的厂商配置构造按优先级排序的免费模型候选列表。

    configs 的每个值为包含以下键的字典（从 MySQL provider_configs 解密后得到）：
    api_key、base_url、models、free_until、enabled、priority。
    未配置 API Key 或已停用的厂商会被跳过。
    """

    def sort_key(candidate: ModelCandidate) -> tuple[int, int]:
        return (candidate.priority, _PROVIDER_ORDER.get(candidate.provider, 999))

    candidates: list[ModelCandidate] = []
    for definition in PROVIDER_DEFS:
        config = configs.get(definition.id)
        if not config:
            continue
        if not config.get("enabled", True):
            continue
        api_key = str(config.get("api_key") or "").strip()
        if not api_key:
            continue

        base_url = str(config.get("base_url") or "").strip().rstrip("/") or definition.default_base_url
        provider_free_until = parse_free_until(str(config.get("free_until") or ""))
        specs = parse_model_specs(
            str(config.get("models") or "") or None, definition.default_models, provider_free_until
        )
        try:
            priority = int(config.get("priority", definition.default_priority))
        except (TypeError, ValueError):
            priority = definition.default_priority
        for model, free_until in specs:
            candidates.append(
                ModelCandidate(
                    provider=definition.id,
                    provider_name=definition.name,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    free_until=free_until,
                    priority=priority,
                )
            )
    candidates.sort(key=sort_key)
    return candidates
