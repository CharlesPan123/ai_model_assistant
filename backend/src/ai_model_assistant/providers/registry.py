"""免费 / 积分 / 付费模型渠道定义与配置解析。

每个用户在页面独立配置自己的各厂商 API Key、模型列表、计费类型与免费截止时间（保存在 MySQL
`provider_configs` 表，按用户隔离），统一走 OpenAI 兼容协议。

路由严格遵循计费类型顺序：免费模型 → 积分模型 → 付费模型，同一计费类型内才按优先级排序。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping

BILLING_FREE = "free"
BILLING_CREDIT = "credit"
BILLING_PAID = "paid"

# 路由时严格遵守的计费类型顺序：数字越小越先尝试
BILLING_ORDER: dict[str, int] = {
    BILLING_FREE: 0,
    BILLING_CREDIT: 1,
    BILLING_PAID: 2,
}

BILLING_LABELS: dict[str, str] = {
    BILLING_FREE: "免费模型",
    BILLING_CREDIT: "积分模型",
    BILLING_PAID: "付费模型",
}

_BILLING_ALIASES: dict[str, str] = {
    "free": BILLING_FREE,
    "credit": BILLING_CREDIT,
    "credits": BILLING_CREDIT,
    "points": BILLING_CREDIT,
    "point": BILLING_CREDIT,
    "paid": BILLING_PAID,
    "pay": BILLING_PAID,
    "免费": BILLING_FREE,
    "免费模型": BILLING_FREE,
    "积分": BILLING_CREDIT,
    "积分模型": BILLING_CREDIT,
    "点数": BILLING_CREDIT,
    "付费": BILLING_PAID,
    "付费模型": BILLING_PAID,
}


def parse_billing_type(value: object) -> str:
    """把计费类型规范化为 free / credit / paid，无法识别时抛出 ValueError。"""
    text = str(value or "").strip().lower()
    tier = _BILLING_ALIASES.get(text)
    if tier is None:
        raise ValueError(
            f"计费类型无效：{value!r}（可选 free/credit/paid，或 免费/积分/付费）"
        )
    return tier


def billing_type_label(value: str | None) -> str:
    tier = _BILLING_ALIASES.get(str(value or "").strip().lower(), BILLING_PAID)
    return BILLING_LABELS[tier]


class ModelFetchError(Exception):
    """拉取厂商模型列表失败（地址非法、鉴权失败、网络异常、返回格式异常等）。"""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _upstream_error_detail(exc: urllib.error.HTTPError) -> str:
    """提取上游错误响应里的可读信息（JSON 的 message/error 字段优先），避免只显示状态码。"""
    try:
        raw = exc.read(4096)
    except Exception:  # noqa: BLE001 - 读取错误体失败不影响主错误
        raw = b""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    detail = ""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        for key in ("message", "msg", "detail"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip()
                break
        if not detail:
            error = data.get("error")
            if isinstance(error, dict):
                for key in ("message", "msg", "detail"):
                    value = error.get(key)
                    if isinstance(value, str) and value.strip():
                        detail = value.strip()
                        break
            elif isinstance(error, str) and error.strip():
                detail = error.strip()
    if not detail:
        detail = " ".join(text.split())
    return detail[:200]


def _default_fetch_models_text(base_url: str, api_key: str, timeout: float) -> str:
    """默认实现：向 {base_url}/models 发起 GET，带 Bearer 鉴权，返回响应文本。"""
    request = urllib.request.Request(base_url, method="GET")
    request.add_header("Authorization", f"Bearer {api_key}")
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = _upstream_error_detail(exc)
        message = f"厂商接口返回 HTTP {exc.code}"
        if detail:
            message += f"：{detail}"
        raise ModelFetchError(message, status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelFetchError(f"无法连接厂商接口：{exc}") from exc


# 能从 /models 响应自动判定计费类型的厂商及其价格字段解析策略。
# 取值来自真实接口响应核查（2026-12-19）；未列入的厂商一律返回 None（待用户手动确认）。
_AUTO_BILLING_STRATEGIES: dict[str, str] = {
    "openrouter": "pricing_object",
    "kilo": "pricing_object",
    "gonka": "pricing_object",
    "sambanova": "pricing_object",
    "meganova": "pricing_object",
    "requesty": "requesty",
}


def _is_zero(value: object) -> bool:
    """把价格字符串/数字解析为 0.0 才返回 True；非数字、None、负值（动态路由标记）一律 False。"""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return number == 0.0


def _pricing_object_is_free(entry: dict) -> bool:
    """OpenRouter / Kilo / Gonka / SambaNova / MegaNova：pricing.prompt 与 completion 均为 0 才免费。"""
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return False
    return _is_zero(pricing.get("prompt")) and _is_zero(pricing.get("completion"))


def _requesty_is_free(entry: dict) -> bool:
    """Requesty：顶层 input_price 与 output_price（数字）均为 0 才免费。"""
    return _is_zero(entry.get("input_price")) and _is_zero(entry.get("output_price"))


def supports_auto_billing(provider: str) -> bool:
    """该厂商是否有内置的计费类型识别策略。

    注意：是否真的能识别以 fetch_models 返回的 auto 字段为准——任何厂商只要
    /models 响应里带价格或计费字段，都能被通用识别逻辑识别，不限于此处白名单。
    """
    return (provider or "").strip().lower() in _AUTO_BILLING_STRATEGIES


# 条目里可识别的价格字段对：输入价 / 输出价。覆盖主流 OpenAI 兼容网关的命名习惯。
_PRICE_PAIR_KEYS: tuple[tuple[str, str], ...] = (
    ("input_price", "output_price"),
    ("prompt_price", "completion_price"),
    ("input", "output"),
    ("prompt", "completion"),
)

# 条目里显式声明计费类型的字段。价格字段只能区分免费/付费，积分档只能靠这类字段识别。
_EXPLICIT_BILLING_KEYS: tuple[str, ...] = (
    "billing_type",
    "billing",
    "tier",
    "pricing_type",
)


def _extract_price_pair(entry: dict) -> tuple[object, object] | None:
    """从条目中提取 (输入价, 输出价)；同时识别 pricing/price 嵌套对象与顶层字段。"""
    for container in (entry.get("pricing"), entry.get("price")):
        if isinstance(container, dict):
            for input_key, output_key in _PRICE_PAIR_KEYS:
                if input_key in container and output_key in container:
                    return container[input_key], container[output_key]
    for input_key, output_key in _PRICE_PAIR_KEYS:
        if input_key in entry and output_key in entry:
            return entry[input_key], entry[output_key]
    return None


def _explicit_billing(entry: dict) -> str | None:
    """读取显式计费类型字段；值无法识别时忽略，交给价格字段继续判定。"""
    for key in _EXPLICIT_BILLING_KEYS:
        value = entry.get(key)
        if value is None:
            continue
        try:
            return parse_billing_type(value)
        except ValueError:
            continue
    return None


def auto_billing_type(provider: str, entry: dict) -> str | None:
    """返回自动识别的计费类型（free/credit/paid）；无法判定返回 None（待确认）。

    识别优先级：显式计费字段 > 通用价格字段 > 内置策略兜底。
    任何厂商的 /models 响应只要带价格字段对，都会按价格自动标记，不再依赖厂商白名单。

    保守原则：价格缺失、非数字、负数（动态路由）一律判定为 paid，绝不误标免费导致误扣费。
    唯一例外是完全没有任何价格字段时：白名单厂商按既有契约标 paid，其余标 None 待用户确认。
    """
    if not isinstance(entry, dict):
        return None

    explicit = _explicit_billing(entry)
    if explicit is not None:
        return explicit

    pair = _extract_price_pair(entry)
    if pair is not None:
        input_price, output_price = pair
        # 两项都必须是可解析的非负数，才允许判免费；否则一律付费
        if _is_non_negative_number(input_price) and _is_non_negative_number(output_price):
            return BILLING_FREE if _is_zero(input_price) and _is_zero(output_price) else BILLING_PAID
        return BILLING_PAID

    strategy = _AUTO_BILLING_STRATEGIES.get((provider or "").strip().lower())
    return BILLING_PAID if strategy is not None else None


def _is_non_negative_number(value: object) -> bool:
    """价格是否为可解析的非负数；负数（如动态路由 -1）视为不可用。"""
    try:
        return float(value) >= 0  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


_FALLBACK_HTTP_STATUSES = frozenset({404, 405, 501})


def _fallback_model_items(provider: str, status: int) -> list[dict]:
    """厂商未实现 `/models` 时回退到内置默认模型（不计入自动识别，明确标记来源）。"""
    definition = PROVIDER_DEFS_BY_ID.get((provider or "").strip().lower())
    if definition is None or not definition.default_models:
        return []
    billing_type = definition.default_billing_type
    reason = f"HTTP {status}"
    return [
        {
            "id": model_id,
            "billing_type": billing_type,
            "billing_label": billing_type_label(billing_type),
            "auto": False,
            "fallback": True,
            "fallback_reason": reason,
        }
        for model_id in definition.default_models
    ]


def fetch_models(
    base_url: str,
    api_key: str,
    provider: str = "",
    *,
    fetcher: Callable[[str, str, float], str] | None = None,
    timeout: float = 15.0,
) -> list[dict]:
    """从厂商的 OpenAI 兼容 `/models` 接口拉取模型列表。

    返回每项含 `id`、`billing_type`（free/credit/paid 或 None=待确认）、`billing_label`、
    `auto`（是否自动识别）。只要响应带价格字段对或显式计费字段，任何厂商都会按真实数据
    自动标记（含积分档）；完全无可识别字段时，非白名单厂商留空由用户手动确认，避免误标免费。
    若厂商未实现 `/models`（404/405/501），回退到该厂商的内置默认模型并标记 `fallback=True`。
    """
    url = str(base_url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ModelFetchError("接口地址必须是以 http:// 或 https:// 开头的合法地址")
    if not str(api_key or "").strip():
        raise ModelFetchError("请先填写该厂商的 API Key 再拉取模型")
    if "{" in url or "}" in url:
        raise ModelFetchError("接口地址仍包含 {account_id} 之类的占位符，请替换为实际地址后再拉取")

    get_text = fetcher or _default_fetch_models_text
    try:
        body = get_text(f"{url}/models", api_key.strip(), timeout)
    except ModelFetchError as exc:
        if exc.status in _FALLBACK_HTTP_STATUSES:
            fallback = _fallback_model_items(provider, exc.status)
            if fallback:
                return fallback
        raise
    except Exception as exc:  # 防御性：任何底层异常都包装为领域错误，不泄漏给上层
        raise ModelFetchError(str(exc) or exc.__class__.__name__) from exc

    try:
        data = json.loads(body)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ModelFetchError("厂商接口返回的不是合法 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ModelFetchError("厂商接口返回格式无效：缺少 data 数组")

    items: list[dict] = []
    seen: set[str] = set()
    for entry in data["data"]:
        if not isinstance(entry, dict):
            continue
        model_id = str(entry.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        billing_type = auto_billing_type(provider, entry)
        auto = billing_type is not None
        items.append(
            {
                "id": model_id,
                "billing_type": billing_type,
                "billing_label": billing_type_label(billing_type)
                if billing_type
                else "待确认（请手动选择）",
                "auto": auto,
            }
        )
    return items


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
    # 未显式选择计费类型时的默认值：free 免费 / credit 积分 / paid 付费
    default_billing_type: str = BILLING_FREE
    # 厂商官网 / 控制台地址：模型渠道页点击卡片跳转
    website: str = ""


@dataclass(frozen=True)
class ModelCandidate:
    provider: str
    provider_name: str
    model: str
    base_url: str
    api_key: str
    free_until: float | None = None
    priority: int = 100
    billing_type: str = BILLING_FREE

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"

    @property
    def billing_rank(self) -> int:
        tier = _BILLING_ALIASES.get(str(self.billing_type or "").strip().lower(), BILLING_PAID)
        return BILLING_ORDER[tier]


PROVIDER_DEFS: tuple[ProviderDef, ...] = (
    ProviderDef(
        id="zhipu",
        name="智谱 BigModel",
        env_prefix="ZHIPU",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_models=("glm-4-flash",),
        default_priority=10,
        website="https://open.bigmodel.cn/",
    ),
    ProviderDef(
        id="deepseek",
        name="DeepSeek",
        env_prefix="DEEPSEEK",
        default_base_url="https://api.deepseek.com/v1",
        default_models=("deepseek-chat",),
        default_priority=20,
        default_billing_type=BILLING_PAID,
        note="DeepSeek 官方 API 已改为付费，默认标记为付费模型（仅在免费 / 积分模型均不可用时才会被尝试，也可在配置中改选计费类型）。",
        website="https://platform.deepseek.com/",
    ),
    ProviderDef(
        id="siliconflow",
        name="硅基流动 SiliconFlow",
        env_prefix="SILICONFLOW",
        default_base_url="https://api.siliconflow.cn/v1",
        default_models=("Qwen/Qwen2.5-7B-Instruct",),
        default_priority=30,
        website="https://cloud.siliconflow.cn/",
    ),
    ProviderDef(
        id="dashscope",
        name="通义千问 DashScope",
        env_prefix="DASHSCOPE",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_models=("qwen-turbo",),
        default_priority=40,
        website="https://bailian.console.aliyun.com/",
    ),
    ProviderDef(
        id="groq",
        name="Groq",
        env_prefix="GROQ",
        default_base_url="https://api.groq.com/openai/v1",
        default_models=("llama-3.3-70b-versatile",),
        default_priority=50,
        website="https://console.groq.com/",
    ),
    ProviderDef(
        id="openrouter",
        name="OpenRouter",
        env_prefix="OPENROUTER",
        default_base_url="https://openrouter.ai/api/v1",
        default_models=("meta-llama/llama-3.3-70b-instruct:free",),
        default_priority=60,
        website="https://openrouter.ai/",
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
        website="https://aistudio.google.com/",
    ),
    ProviderDef(
        id="nvidia",
        name="NVIDIA NIM",
        env_prefix="NVIDIA",
        default_base_url="https://integrate.api.nvidia.com/v1",
        default_models=("meta/llama-3.3-70b-instruct",),
        default_priority=80,
        note="免费额度面向开发 / 评估用途；模型 ID 必须与 build.nvidia.com 上显示的名称完全一致。",
        website="https://build.nvidia.com/",
    ),
    ProviderDef(
        id="modelscope",
        name="魔搭 ModelScope",
        env_prefix="MODELSCOPE",
        default_base_url="https://api-inference.modelscope.cn/v1",
        default_models=("Qwen/Qwen2.5-7B-Instruct",),
        default_priority=90,
        note="需要手机号并绑定阿里云账号；免费额度按每日魔粒计算，用完后当天调用会失败。",
        website="https://modelscope.cn/",
    ),
    ProviderDef(
        id="spark",
        name="讯飞星火 Spark",
        env_prefix="SPARK",
        default_base_url="https://spark-api-open.xf-yun.com/v1",
        default_models=("lite",),
        default_priority=100,
        note="需先在讯飞控制台开通对应版本，API Key 填该版本的 APIPassword；讯飞未提供 /models 列表接口，点「从接口拉取模型」会回退到内置默认模型 lite，免费模型名通常为 lite。",
        website="https://console.xfyun.cn/",
    ),
    ProviderDef(
        id="qianfan",
        name="百度千帆",
        env_prefix="QIANFAN",
        default_base_url="https://qianfan.baidubce.com/v2",
        default_models=("ernie-speed-128k",),
        default_priority=110,
        note="需完成实名认证；仅 ERNIE-Speed / Lite / Tiny 系列长期免费，其他模型是限时赠送额度。",
        website="https://qianfan.cloud.baidu.com/",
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
        website="https://dash.cloudflare.com/",
    ),
    ProviderDef(
        id="sambanova",
        name="SambaNova Cloud",
        env_prefix="SAMBANOVA",
        default_base_url="https://api.sambanova.ai/v1",
        default_models=("gpt-oss-120b",),
        default_priority=130,
        note="免费层限流较严（约 20 RPM / 20 RPD），适合作为低频兜底渠道。",
        website="https://cloud.sambanova.ai/",
    ),
    ProviderDef(
        id="kilo",
        name="Kilo Gateway",
        env_prefix="KILO",
        default_base_url="https://ai-gateway.kilo.ai/api/v1",
        default_models=("kilo-auto/free",),
        default_priority=140,
        note="免费模型限速约 200 次/小时/IP，无需账号也可调用；模型名可填 kilo-auto/free。",
        website="https://kilocode.ai/",
    ),
    ProviderDef(
        id="cohere",
        name="Cohere Trial",
        env_prefix="COHERE",
        default_base_url="https://api.cohere.ai/compatibility/v1",
        default_models=("command-a-03-2025",),
        default_priority=150,
        note="免费试用 Key 每月共 1000 次调用（约 20 RPM），仅限评估测试，官方不允许生产或商业用途；输入输出可能被用于产品改进。",
        website="https://dashboard.cohere.com/",
    ),
    ProviderDef(
        id="requesty",
        name="Requesty",
        env_prefix="REQUESTY",
        default_base_url="https://router.requesty.ai/v1",
        default_models=("google/gemma-4-31b-it",),
        default_priority=160,
        note="未充值组织免费模型合计约 200 次/天、20 次/分钟；免费模型名单会变动；部分免费模型会记录提示词最长 30 天或用于训练，勿发送敏感数据。",
        website="https://app.requesty.ai/",
    ),
    ProviderDef(
        id="typhoon",
        name="Typhoon (SCB 10X)",
        env_prefix="TYPHOON",
        default_base_url="https://api.opentyphoon.ai/v1",
        default_models=("typhoon-v2.5-30b-a3b-instruct",),
        default_priority=170,
        note="永久免费的研究展示 API（约 5 次/秒、200 次/分钟），主打泰语/英语；调用数据会用于改进模型，生产用途请走官方推荐合作方。",
        website="https://opentyphoon.ai/",
    ),
    ProviderDef(
        id="moark",
        name="模力方舟 Moark",
        env_prefix="MOARK",
        default_base_url="https://api.moark.com/v1",
        default_models=("DeepSeek-V4.1-Flash-1214",),
        default_priority=180,
        note="需 Gitee 账号登录并完成开发者认证后创建「免费体验访问令牌」；每账号每天共 100 次免费调用（所有模型合计），超限返回 400；模型 ID 以模型广场为准。",
        website="https://ai.gitee.com/",
    ),
    ProviderDef(
        id="gonka",
        name="Gonka Broker",
        env_prefix="GONKA",
        default_base_url="https://proxy.gonkabroker.com/v1",
        default_models=("MiniMaxAI/MiniMax-M2.7",),
        default_priority=190,
        note="免费档每月至少 100 万 Tokens（每月 1 日重置、余额不结转，按最贵模型折算）；注册可能要求手机号验证，免费额度用完即报错，需充值才能继续。",
        website="https://gonkabroker.com/",
    ),
    ProviderDef(
        id="meganova",
        name="MegaNova AI",
        env_prefix="MEGANOVA",
        default_base_url="https://api.meganova.ai/v1",
        default_models=("meganova-ai/manta-mini-1.0",),
        default_priority=200,
        note="免费注册无需绑卡，Tier 1 每个免费模型 50 次/天（UTC 零点重置）、60 RPM；偏角色扮演/开源模型，免费额度仅供测试交互且平台对输入内容有较宽授权，勿发送敏感信息。",
        website="https://meganova.ai/",
    ),
    ProviderDef(
        id="sealion",
        name="SEA-LION (AI Singapore)",
        env_prefix="SEALION",
        default_base_url="https://api.sea-lion.ai/v1",
        default_models=("aisingapore/Qwen-SEA-LION-v4.5-27B-IT",),
        default_priority=210,
        note="免费试验 Key（约 10 RPM，需 Google 登录），仅限概念验证，不保证可用性或有效期；主攻东南亚语言，生产请使用官方云合作方。",
        website="https://sea-lion.ai/",
    ),
    ProviderDef(
        id="sensenova",
        name="商汤 SenseNova",
        env_prefix="SENSENOVA",
        default_base_url="https://token.sensenova.cn/v1",
        default_models=("sensenova-6.8-flash-lite",),
        default_priority=220,
        note="公测期免费（约每模型 1500 次/5 小时，以控制台为准），需手机号及实名认证；公测结束或额度规则可能调整。",
        website="https://console.sensenova.cn/",
    ),
    ProviderDef(
        id="volcengine",
        name="火山方舟 Volcengine Ark",
        env_prefix="VOLCENGINE",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_models=("doubao-lite-32k",),
        default_priority=230,
        note="需手机号注册并完成实名认证；Doubao-Lite 据活动长期免费但约 2 QPS，其他模型多为一次性或每日签到额度；默认可能产生后付费，务必先在控制台开启「安心体验」并确认免费状态，模型也可改填 ep- 开头的接入点 ID。",
        website="https://console.volcengine.com/ark/",
    ),
    ProviderDef(
        id="tencent_tokenhub",
        name="腾讯云 TokenHub",
        env_prefix="TENCENT_TOKENHUB",
        default_base_url="https://tokenhub.tencentmaas.com/v1",
        default_models=("hy4-flash",),
        default_priority=240,
        note="限时新人福利：每个语言模型 100 万 Tokens，活动截至 2026-12-31（领取后有效期最长 1 年）；需腾讯云实名认证；额度用尽后未开后付费会自动停止，并非长期免费。",
        website="https://cloud.tencent.com/product/tokenhub",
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
) -> list[tuple[str, float | None, str | None]]:
    """解析模型列表，支持 `模型名@免费截止时间#计费类型`；未填写则使用默认模型。

    返回 `(模型名, 免费截止时间, 计费类型覆盖值或 None)`。
    计费类型可写 free/credit/paid 或 免费/积分/付费，例如：
    `glm-4-flash#免费, deepseek-chat@2026-12-31T23:59:59+08:00#付费`
    """
    specs: list[tuple[str, float | None, str | None]] = []
    items = raw.split(",") if raw and raw.strip() else list(defaults)
    for item in items:
        text = item.strip()
        if not text:
            continue
        billing_override: str | None = None
        if "#" in text:
            text, tier_text = text.rsplit("#", 1)
            text = text.strip()
            billing_override = parse_billing_type(tier_text)
            if not text:
                raise ValueError("模型列表中存在空的模型名")
        if "@" in text:
            model, until_text = text.rsplit("@", 1)
            model = model.strip()
            until = parse_free_until(until_text)
        else:
            model = text
            until = provider_free_until
        if model == "image:":
            raise ValueError("生图模型名不能为空")
        if model:
            specs.append((model, until, billing_override))
    return specs


def build_candidates_from_configs(configs: Mapping[str, Mapping[str, object]]) -> list[ModelCandidate]:
    """根据保存的厂商配置构造候选模型列表，并严格按计费类型排序。

    排序规则（必须严格遵守）：
    1. 计费类型：免费模型 (free) → 积分模型 (credit) → 付费模型 (paid)；
    2. 同一计费类型内按 priority 数字从小到大；
    3. 相同优先级按内置厂商顺序。

    configs 的每个值为包含以下键的字典（从 MySQL provider_configs 解密后得到）：
    api_key、base_url、models、free_until、enabled、priority、billing_type。
    未配置 API Key 或已停用的厂商会被跳过。
    """

    def sort_key(candidate: ModelCandidate) -> tuple[int, int, int]:
        return (
            candidate.billing_rank,
            candidate.priority,
            _PROVIDER_ORDER.get(candidate.provider, 999),
        )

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
        provider_billing = parse_billing_type(
            config.get("billing_type") or definition.default_billing_type
        )
        specs = parse_model_specs(
            str(config.get("models") or "") or None, definition.default_models, provider_free_until
        )
        try:
            priority = int(config.get("priority", definition.default_priority))
        except (TypeError, ValueError):
            priority = definition.default_priority
        for model, free_until, billing_override in specs:
            # 生图能力由厂商在调用时决定，不再用前缀区分候选；仅保留对旧配置 `image:模型名` 的兼容剥离
            if model.startswith("image:"):
                model = model[len("image:"):].strip()
                if not model:
                    continue
            candidates.append(
                ModelCandidate(
                    provider=definition.id,
                    provider_name=definition.name,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    free_until=free_until,
                    priority=priority,
                    billing_type=billing_override or provider_billing,
                )
            )
    candidates.sort(key=sort_key)
    return candidates
