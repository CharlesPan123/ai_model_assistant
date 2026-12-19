"""免费额度领取任务清单（半自动）：列出需要用户手动领取的福利，记录上次领取时间并提醒。

设计原则（基于 2026-12-19 官方资料核查）：
- 魔搭每日 200 魔粒为登录自动发放，短期魔粒 24h 有效，故标记为 daily，提醒每天登录确认；
- 硅基流动 16 元券、讯飞 10 亿 Token、SEA-LION Trial Key 均为一次性领取，标记为 once；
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


@dataclass(frozen=True)
class ClaimTask:
    id: str
    name: str
    provider: str
    cadence: str  # once 一次性 / daily 每日
    url: str
    steps: str
    note: str


# 领取页面直达链接来自公开文档（2026-12-19）；活动页可能改版，失效时更新此处的 url 即可
CLAIM_TASKS: tuple[ClaimTask, ...] = (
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
)

_TASKS_BY_ID = {task.id: task for task in CLAIM_TASKS}


def get_task(task_id: str) -> ClaimTask | None:
    return _TASKS_BY_ID.get((task_id or "").strip())


def _beijing_day(timestamp: float) -> int:
    """把 UTC 时间戳换算为「北京时间自然日序号」，用于每日任务跨天判断。"""
    return int((timestamp + BEIJING_OFFSET_SECONDS) // _SECONDS_PER_DAY)


def is_done(task: ClaimTask, last_claimed_at: float | None, now: float) -> bool:
    """判断任务当前是否已完成（无需领取）。

    - once：领过即永久完成；
    - daily：仅当上次领取与当前处于同一北京时间自然日才完成。
    """
    if last_claimed_at is None:
        return False
    if task.cadence == CADENCE_ONCE:
        return True
    return _beijing_day(last_claimed_at) == _beijing_day(now)


def list_task_statuses(claims: Mapping[str, float], now: float) -> list[dict]:
    """根据每个用户的领取记录构造任务状态列表（按定义顺序）。

    claims: task_id -> 上次领取时间（epoch 秒）；缺失的任务视为未领取。
    """
    statuses: list[dict] = []
    for task in CLAIM_TASKS:
        last = claims.get(task.id)
        statuses.append(
            {
                "id": task.id,
                "name": task.name,
                "provider": task.provider,
                "cadence": task.cadence,
                "url": task.url,
                "steps": task.steps,
                "note": task.note,
                "last_claimed_at": last,
                "done": is_done(task, last, now),
            }
        )
    return statuses
