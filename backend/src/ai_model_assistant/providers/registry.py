"""免费模型渠道定义与配置解析。

每个用户在页面独立配置自己的各厂商 API Key、模型列表与免费截止时间（保存在 MySQL `provider_configs` 表，
按用户隔离），统一走 OpenAI 兼容协议。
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
    # 配置时的特殊提醒（如必须替换占位符、需实名、免费额度限制等），会在后台配置页显著展示
    note: str = ""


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
        note="DeepSeek 官方 API 已改为付费，建议设置免费截止时间或仅作为兜底渠道。",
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
        note="这里用的是 OpenAI 兼容地址 /v1beta/openai，与原生 Gemini 接口 /v1beta 不同，不要混用。",
    ),
    ProviderDef(
        id="nvidia",
        name="NVIDIA NIM",
        env_prefix="NVIDIA",
        default_base_url="https://integrate.api.nvidia.com/v1",
        default_models=("meta/llama-3.3-70b-instruct",),
        default_priority=80,
        note="免费额度面向开发 / 评估用途；模型 ID 必须与 build.nvidia.com 上显示的名称完全一致。",
    ),
    ProviderDef(
        id="modelscope",
        name="魔搭 ModelScope",
        env_prefix="MODELSCOPE",
        default_base_url="https://api-inference.modelscope.cn/v1",
        default_models=("Qwen/Qwen2.5-7B-Instruct",),
        default_priority=90,
        note="需要手机号并绑定阿里云账号；免费额度按每日魔粒计算，用完后当天调用会失败。",
    ),
    ProviderDef(
        id="spark",
        name="讯飞星火 Spark",
        env_prefix="SPARK",
        default_base_url="https://spark-api-open.xf-yun.com/v1",
        default_models=("lite",),
        default_priority=100,
        note="需先在讯飞控制台开通对应版本，API Key 填该版本的 APIPassword；免费模型名通常为 lite。",
    ),
    ProviderDef(
        id="qianfan",
        name="百度千帆",
        env_prefix="QIANFAN",
        default_base_url="https://qianfan.baidubce.com/v2",
        default_models=("ernie-speed-128k",),
        default_priority=110,
        note="需完成实名认证；仅 ERNIE-Speed / Lite / Tiny 系列长期免费，其他模型是限时赠送额度。",
    ),
    ProviderDef(
        id="cloudflare",
        name="Cloudflare Workers AI",
        env_prefix="CLOUDFLARE",
        # 需把 {account_id} 替换为 Cloudflare 账户 ID，或在后台配置页填写完整 base_url
        default_base_url="https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        default_models=("@cf/meta/llama-3.3-70b-instruct-fp8-fast",),
        default_priority=120,
        note="接口地址必须把 {account_id} 替换为 Cloudflare 账户 ID 后才能保存；模型名以 @cf/ 开头。",
    ),
    ProviderDef(
        id="sambanova",
        name="SambaNova Cloud",
        env_prefix="SAMBANOVA",
        default_base_url="https://api.sambanova.ai/v1",
        default_models=("gpt-oss-120b",),
        default_priority=130,
        note="免费层限流较严（约 20 RPM / 20 RPD），适合作为低频兜底渠道。",
    ),
    ProviderDef(
        id="kilo",
        name="Kilo Gateway",
        env_prefix="KILO",
        default_base_url="https://ai-gateway.kilo.ai/api/v1",
        default_models=("kilo-auto/free",),
        default_priority=140,
        note="免费模型限速约 200 次/小时/IP，无需账号也可调用；模型名可填 kilo-auto/free。",
    ),
    ProviderDef(
        id="cohere",
        name="Cohere Trial",
        env_prefix="COHERE",
        default_base_url="https://api.cohere.ai/compatibility/v1",
        default_models=("command-a-03-2025",),
        default_priority=150,
        note="免费试用 Key 每月共 1000 次调用（约 20 RPM），仅限评估测试，官方不允许生产或商业用途；输入输出可能被用于产品改进。",
    ),
    ProviderDef(
        id="requesty",
        name="Requesty",
        env_prefix="REQUESTY",
        default_base_url="https://router.requesty.ai/v1",
        default_models=("google/gemma-4-31b-it",),
        default_priority=160,
        note="未充值组织免费模型合计约 200 次/天、20 次/分钟；免费模型名单会变动；部分免费模型会记录提示词最长 30 天或用于训练，勿发送敏感数据。",
    ),
    ProviderDef(
        id="typhoon",
        name="Typhoon (SCB 10X)",
        env_prefix="TYPHOON",
        default_base_url="https://api.opentyphoon.ai/v1",
        default_models=("typhoon-v2.5-30b-a3b-instruct",),
        default_priority=170,
        note="永久免费的研究展示 API（约 5 次/秒、200 次/分钟），主打泰语/英语；调用数据会用于改进模型，生产用途请走官方推荐合作方。",
    ),
    ProviderDef(
        id="moark",
        name="模力方舟 Moark",
        env_prefix="MOARK",
        default_base_url="https://api.moark.com/v1",
        default_models=("DeepSeek-V4.1-Flash-1214",),
        default_priority=180,
        note="需 Gitee 账号登录并完成开发者认证后创建「免费体验访问令牌」；每账号每天共 100 次免费调用（所有模型合计），超限返回 400；模型 ID 以模型广场为准。",
    ),
    ProviderDef(
        id="gonka",
        name="Gonka Broker",
        env_prefix="GONKA",
        default_base_url="https://proxy.gonkabroker.com/v1",
        default_models=("MiniMaxAI/MiniMax-M2.7",),
        default_priority=190,
        note="免费档每月至少 100 万 Tokens（每月 1 日重置、余额不结转，按最贵模型折算）；注册可能要求手机号验证，免费额度用完即报错，需充值才能继续。",
    ),
    ProviderDef(
        id="meganova",
        name="MegaNova AI",
        env_prefix="MEGANOVA",
        default_base_url="https://api.meganova.ai/v1",
        default_models=("meganova-ai/manta-mini-1.0",),
        default_priority=200,
        note="免费注册无需绑卡，Tier 1 每个免费模型 50 次/天（UTC 零点重置）、60 RPM；偏角色扮演/开源模型，免费额度仅供测试交互且平台对输入内容有较宽授权，勿发送敏感信息。",
    ),
    ProviderDef(
        id="sealion",
        name="SEA-LION (AI Singapore)",
        env_prefix="SEALION",
        default_base_url="https://api.sea-lion.ai/v1",
        default_models=("aisingapore/Qwen-SEA-LION-v4.5-27B-IT",),
        default_priority=210,
        note="免费试验 Key（约 10 RPM，需 Google 登录），仅限概念验证，不保证可用性或有效期；主攻东南亚语言，生产请使用官方云合作方。",
    ),
    ProviderDef(
        id="sensenova",
        name="商汤 SenseNova",
        env_prefix="SENSENOVA",
        default_base_url="https://token.sensenova.cn/v1",
        default_models=("sensenova-6.8-flash-lite",),
        default_priority=220,
        note="公测期免费（约每模型 1500 次/5 小时，以控制台为准），需手机号及实名认证；公测结束或额度规则可能调整。",
    ),
    ProviderDef(
        id="volcengine",
        name="火山方舟 Volcengine Ark",
        env_prefix="VOLCENGINE",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_models=("doubao-lite-32k",),
        default_priority=230,
        note="需手机号注册并完成实名认证；Doubao-Lite 据活动长期免费但约 2 QPS，其他模型多为一次性或每日签到额度；默认可能产生后付费，务必先在控制台开启「安心体验」并确认免费状态，模型也可改填 ep- 开头的接入点 ID。",
    ),
    ProviderDef(
        id="tencent_tokenhub",
        name="腾讯云 TokenHub",
        env_prefix="TENCENT_TOKENHUB",
        default_base_url="https://tokenhub.tencentmaas.com/v1",
        default_models=("hy4-flash",),
        default_priority=240,
        note="限时新人福利：每个语言模型 100 万 Tokens，活动截至 2026-12-31（领取后有效期最长 1 年）；需腾讯云实名认证；额度用尽后未开后付费会自动停止，并非长期免费。",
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
