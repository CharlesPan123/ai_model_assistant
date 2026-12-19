"""免费额度领取任务清单（半自动）：手动任务提醒 + 自动发放任务信息展示。

设计原则（基于 2026-12-19 官方资料核查）：
- 手动任务（claim_mode=manual）：魔搭每日魔粒、硅基 16 元券、讯飞 10 亿 Token、SEA-LION Trial Key，
  需用户自己操作，面板提供直达链接与打勾记录；
- 自动任务（claim_mode=auto）：注册即用 / 按日按月自动重置的免费层（Groq、Gemini、
  Cloudflare Workers AI、Cohere、OpenRouter :free、魔搭 API-Inference）以及长期零价模型
  （智谱 GLM-Flash、硅基流动免费模型），仅作信息展示，不要求打勾、不计入待办；
- 一次性赠送且需手动领取的火山方舟、百度千帆、腾讯云 TokenHub 不纳入自动清单；
  已取消 API 免费层的 Mistral 亦不纳入。
- 本模块不碰任何自动化签到/模拟登录（灰区），仅做「提醒 + 打勾记录」。

所有任务定义硬编码，领取记录按用户隔离存于 MySQL `claim_tasks` 表。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

# 北京时区相对 UTC 的偏移（秒），"每日"按北京时间自然日判断
BEIJING_OFFSET_SECONDS = 8 * 3600
_SECONDS_PER_DAY = 86400

CADENCE_ONCE = "once"
CADENCE_DAILY = "daily"
CADENCE_MONTHLY = "monthly"
CADENCE_PERMANENT = "permanent"

CLAIM_MODE_MANUAL = "manual"  # 需用户手动领取/确认，可打勾
CLAIM_MODE_AUTO = "auto"  # 自动发放/自动重置，仅信息展示


@dataclass(frozen=True)
class ClaimTask:
    id: str
    name: str
    provider: str
    cadence: str  # once 一次性 / daily 每日 / monthly 每月 / permanent 长期免费
    url: str
    steps: str
    note: str
    # 默认 manual，保证既有按位置构造的调用方（含测试）向后兼容
    claim_mode: str = CLAIM_MODE_MANUAL


# 领取页面直达链接来自公开文档（2026-12-19）；活动页可能改版，失效时更新此处的 url 即可
CLAIM_TASKS: tuple[ClaimTask, ...] = (
    # ===== 需手动领取 / 确认 =====
    ClaimTask(
        id="modelscope_daily",
        name="魔搭 ModelScope：领取每日魔粒",
        provider="modelscope",
        cadence=CADENCE_DAILY,
        url="https://www.modelscope.cn/magicube/usage",
        steps="登录魔搭社区 → 打开「我的魔粒」页确认当日 200 魔粒已到账；绑定阿里云账号每日额外 +50。",
        note="魔粒为登录自动发放，短期魔粒 24 小时有效；不登录当天就浪费。",
    ),
    ClaimTask(
        id="siliconflow_voucher",
        name="硅基流动：实名认证领 16 元券",
        provider="siliconflow",
        cadence=CADENCE_ONCE,
        url="https://cloud.siliconflow.cn",
        steps="登录中国站 → 完成实名认证 → 活动中心「认证专享礼」→ 手动领取 16 元通用代金券。",
        note="一次性任务，同一身份仅一次，券约 180 天有效；活动可能结束。",
    ),
    ClaimTask(
        id="spark_tokens",
        name="讯飞星辰：领 10 亿 Token",
        provider="spark",
        cadence=CADENCE_ONCE,
        url="https://maas.xfyun.cn/overview",
        steps="注册并实名 → 创建 API Key → 首页活动卡片确认领取 Spark-X2.6 10 亿 Token。",
        note="领取弹窗默认勾选「用尽后按量计费」，务必取消勾选再确认，避免扣费；活动可能结束。",
    ),
    ClaimTask(
        id="sealion_key",
        name="SEA-LION：创建 Trial API Key",
        provider="sealion",
        cadence=CADENCE_ONCE,
        url="https://playground.sea-lion.ai",
        steps="用 Google 账号登录 Playground → API Key Manager → Create New Trial API Key → 立即复制保存。",
        note="每用户仅能创建 1 把 Key，创建后无法再次查看，请妥善保存；永久免费层约 10 RPM。",
    ),
    # ===== 自动发放 / 自动重置（无需手动领取，仅信息展示） =====
    ClaimTask(
        id="groq_free",
        name="Groq：Free 计划自动发放",
        provider="groq",
        cadence=CADENCE_DAILY,
        url="https://console.groq.com/keys",
        steps="注册 Groq 账号 → API Keys 页创建 Key 即可调用；免费层按日重置（每模型约 100 请求/天、20 万 tokens/天）。",
        note="无需绑卡、无需领取；限额按整个组织计算，具体以控制台 Limits 页为准。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="gemini_free",
        name="Google Gemini API：免费层自动可用",
        provider="gemini",
        cadence=CADENCE_DAILY,
        url="https://aistudio.google.com/apikey",
        steps="用 Google 账号登录 AI Studio → 生成 API Key 即可调用 Gemini Flash 等免费模型；限额按太平洋时间午夜重置。",
        note="免费层输入输出可能被用于改进 Google 产品；免费模型范围以官方定价页为准。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="cloudflare_workers_ai",
        name="Cloudflare Workers AI：每日 1 万 Neurons",
        provider="cloudflare",
        cadence=CADENCE_DAILY,
        url="https://dash.cloudflare.com",
        steps="任意 Cloudflare 账号即可用 → Workers AI 页创建 API Token；每天 10,000 Neurons 免费额度，00:00 UTC 重置。",
        note="无需绑卡；超额请求直接报错（4006），部分前沿模型仍需付费计费方式。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="cohere_trial",
        name="Cohere：注册自动创建 Trial Key",
        provider="cohere",
        cadence=CADENCE_MONTHLY,
        url="https://dashboard.cohere.com/api-keys",
        steps="注册 Cohere 账号 → API Keys 页直接复制系统自动创建的 Trial Key；每月 1,000 次 API 调用，按月重置。",
        note="Trial Key 不可用于生产/商业用途；Embed、Rerank 等端点另有每分钟限速。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="openrouter_free",
        name="OpenRouter：:free 免费模型自动可用",
        provider="openrouter",
        cadence=CADENCE_DAILY,
        url="https://openrouter.ai/keys",
        steps="注册 OpenRouter → 创建 Key → 调用名字以 :free 结尾的零价模型；20 请求/分钟、50 请求/天（UTC 重置）。",
        note="账户累计充值满 10 credits 后每日上限升至 1,000；免费模型名单每月轮换。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="zhipu_free_model",
        name="智谱 GLM：Flash 系列长期免费模型",
        provider="zhipu",
        cadence=CADENCE_PERMANENT,
        url="https://open.bigmodel.cn",
        steps="注册智谱开放平台 → 创建 API Key → 调用 GLM-4.7-Flash、GLM-4-Flash-250414 等标价 ¥0 的模型即可，无需领取。",
        note="零计价模型，不消耗额度、无每日重置但有并发限制；模型清单以官方定价页为准。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="siliconflow_free_model",
        name="硅基流动：免费开源模型自动可用",
        provider="siliconflow",
        cadence=CADENCE_PERMANENT,
        url="https://cloud.siliconflow.cn",
        steps="完成实名认证 → 调用模型列表中标价 ¥0 的开源模型（如 9B 及以下、SenseVoiceSmall 等），无需领取。",
        note="免费模型按模型单独限速、清单随资源调整；16 元实名券属手动任务，不在此列。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
    ClaimTask(
        id="modelscope_api_inference",
        name="魔搭 ModelScope：API-Inference 每日 2000 次",
        provider="modelscope",
        cadence=CADENCE_DAILY,
        url="https://www.modelscope.cn/my/myaccesstoken",
        steps="绑定阿里云并实名 → 访问令牌页创建 SDK Token → 调用 api-inference.modelscope.cn/v1；每天 2,000 次请求，次日刷新。",
        note="这是 API 调用额度，与上方手动清单里的「每日魔粒」不同；仅供开发测试，不保证 SLA。",
        claim_mode=CLAIM_MODE_AUTO,
    ),
)

_TASKS_BY_ID = {task.id: task for task in CLAIM_TASKS}


def get_task(task_id: str) -> ClaimTask | None:
    return _TASKS_BY_ID.get((task_id or "").strip())


def _beijing_day(timestamp: float) -> int:
    """把 UTC 时间戳换算为「北京时间自然日序号」，用于每日任务跨天判断。"""
    return int((timestamp + BEIJING_OFFSET_SECONDS) // _SECONDS_PER_DAY)


def is_done(task: ClaimTask, last_claimed_at: float | None, now: float) -> bool:
    """判断手动任务当前是否已完成（无需领取）。

    - once：领过即永久完成；
    - daily：仅当上次领取与当前处于同一北京时间自然日才完成。
    自动任务不调用此函数（在 list_task_statuses 中固定视为无需操作）。
    """
    if last_claimed_at is None:
        return False
    if task.cadence == CADENCE_ONCE:
        return True
    return _beijing_day(last_claimed_at) == _beijing_day(now)


def list_task_statuses(claims: Mapping[str, float], now: float) -> list[dict]:
    """根据每个用户的领取记录构造任务状态列表（按定义顺序）。

    claims: task_id -> 上次领取时间（epoch 秒）；缺失的任务视为未领取。
    自动任务不读领取记录，固定 done=True / last_claimed_at=None，仅用于信息展示。
    """
    statuses: list[dict] = []
    for task in CLAIM_TASKS:
        last = claims.get(task.id)
        is_auto = task.claim_mode == CLAIM_MODE_AUTO
        statuses.append(
            {
                "id": task.id,
                "name": task.name,
                "provider": task.provider,
                "cadence": task.cadence,
                "claim_mode": task.claim_mode,
                "url": task.url,
                "steps": task.steps,
                "note": task.note,
                "last_claimed_at": None if is_auto else last,
                "done": True if is_auto else is_done(task, last, now),
            }
        )
    return statuses
