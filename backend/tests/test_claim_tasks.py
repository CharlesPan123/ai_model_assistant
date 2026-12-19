"""领取任务清单的验收测试（纯函数部分，不依赖 MySQL）。"""

from datetime import datetime, timezone

import pytest

from ai_model_assistant.claim_tasks import (
    BEIJING_OFFSET_SECONDS,
    CLAIM_MODE_AUTO,
    CLAIM_MODE_MANUAL,
    CLAIM_TASKS,
    ClaimTask,
    get_task,
    is_done,
    list_task_statuses,
)

MANUAL_IDS = {"modelscope_daily", "siliconflow_voucher", "spark_tokens", "sealion_key"}
AUTO_IDS = {
    "groq_free",
    "gemini_free",
    "cloudflare_workers_ai",
    "cohere_trial",
    "openrouter_free",
    "zhipu_free_model",
    "siliconflow_free_model",
    "modelscope_api_inference",
}


def test_claim_tasks_definition_complete() -> None:
    """任务清单：字段完整、id 唯一、周期与模式合法、链接为 http(s)。"""
    ids = [task.id for task in CLAIM_TASKS]
    assert len(ids) == len(set(ids)) == 12

    manual = [task for task in CLAIM_TASKS if task.claim_mode == CLAIM_MODE_MANUAL]
    auto = [task for task in CLAIM_TASKS if task.claim_mode == CLAIM_MODE_AUTO]
    assert {task.id for task in manual} == MANUAL_IDS
    assert {task.id for task in auto} == AUTO_IDS

    for task in CLAIM_TASKS:
        assert task.name and task.provider
        assert task.cadence in ("once", "daily", "monthly", "permanent")
        assert task.url.startswith(("http://", "https://"))
        assert task.steps and task.note
        assert task.claim_mode in (CLAIM_MODE_MANUAL, CLAIM_MODE_AUTO)

    # 手动任务的周期保持基于真实领取机制
    by_id = {task.id: task for task in CLAIM_TASKS}
    assert by_id["modelscope_daily"].cadence == "daily"
    assert by_id["siliconflow_voucher"].cadence == "once"
    assert by_id["spark_tokens"].cadence == "once"
    assert by_id["sealion_key"].cadence == "once"


def test_get_task_unknown_returns_none() -> None:
    assert get_task("not_exist") is None
    assert get_task("") is None
    assert get_task("modelscope_daily") is not None
    groq = get_task("groq_free")
    assert groq is not None and groq.claim_mode == CLAIM_MODE_AUTO


# ---------- 状态计算 ----------


def _ts(y: int, m: int, d: int, h: int, minute: int = 0) -> float:
    """构造 UTC 时间戳。"""
    return datetime(y, m, d, h, minute, tzinfo=timezone.utc).timestamp()


def test_is_done_once_task_permanent_after_claim() -> None:
    """一次性任务：领过就永久完成，与当前时间无关。"""
    task = ClaimTask("t", "t", "p", "once", "https://x", "s", "n")
    now = _ts(2026, 12, 19, 2, 0)
    assert is_done(task, None, now) is False
    claimed = _ts(2026, 1, 1, 0, 0)  # 很久以前领的
    assert is_done(task, claimed, now) is True


def test_is_done_daily_task_resets_next_beijing_day() -> None:
    """每日任务：北京时间同一天领过=done，跨天=pending。"""
    task = ClaimTask("t", "t", "p", "daily", "https://x", "s", "n")
    # 北京时间 12-19 10:00 = UTC 12-19 02:00
    morning = _ts(2026, 12, 19, 2, 0)
    claimed = _ts(2026, 12, 19, 1, 0)  # 北京时间 12-19 09:00
    assert is_done(task, claimed, morning) is True

    # 北京时间 12-20 00:30 = UTC 12-19 16:30
    next_day = _ts(2026, 12, 19, 16, 30)
    assert is_done(task, claimed, next_day) is False

    # 跨国际日期变更线但北京时间还是同一天：UTC 12-19 15:00 = 北京 12-19 23:00
    same_beijing_day = _ts(2026, 12, 19, 15, 0)
    assert is_done(task, claimed, same_beijing_day) is True


def test_beijing_offset_is_eight_hours() -> None:
    assert BEIJING_OFFSET_SECONDS == 8 * 3600


def test_list_task_statuses_shape() -> None:
    """列出状态：每项含任务字段 + claim_mode + last_claimed_at + done，按定义顺序。"""
    now = _ts(2026, 12, 19, 2, 0)
    claims = {"siliconflow_voucher": _ts(2026, 6, 1, 0, 0)}
    statuses = list_task_statuses(claims, now)
    assert len(statuses) == len(CLAIM_TASKS)
    assert [s["id"] for s in statuses] == [t.id for t in CLAIM_TASKS]
    by_id = {s["id"]: s for s in statuses}
    assert by_id["siliconflow_voucher"]["done"] is True
    assert by_id["siliconflow_voucher"]["last_claimed_at"] == claims["siliconflow_voucher"]
    assert by_id["modelscope_daily"]["done"] is False
    assert by_id["modelscope_daily"]["last_claimed_at"] is None
    # 必含前端展示所需字段
    for s in statuses:
        assert {"name", "provider", "cadence", "claim_mode", "url", "steps", "note"} <= set(
            s.keys()
        )
        assert s["claim_mode"] in (CLAIM_MODE_MANUAL, CLAIM_MODE_AUTO)


def test_auto_tasks_are_informational_not_pending() -> None:
    """自动任务：标记 auto、无领取记录也视为无需操作，不计入手动待办。"""
    now = _ts(2026, 12, 19, 2, 0)
    statuses = list_task_statuses({}, now)

    auto = [s for s in statuses if s["claim_mode"] == CLAIM_MODE_AUTO]
    assert len(auto) == 8
    for s in auto:
        # 自动发放无需用户打勾：固定 done=True、无领取时间
        assert s["done"] is True
        assert s["last_claimed_at"] is None
        assert {"steps", "note", "url", "cadence"} <= set(s.keys())

    # 待办只统计手动且未完成的任务
    pending = sum(
        1 for s in statuses if s["claim_mode"] == CLAIM_MODE_MANUAL and not s["done"]
    )
    assert pending == 4


# ---------- 存储层与接口（依赖 MySQL，需启动数据库后运行） ----------


def test_claim_store_isolated_and_idempotent(mysql_conn) -> None:
    """领取记录按用户隔离；重复打勾幂等（覆盖为最新时间）。"""
    from ai_model_assistant import auth, claim_store

    alice = auth.register_user(mysql_conn, "alice", "secret123")
    bob = auth.register_user(mysql_conn, "bob", "secret123")

    assert claim_store.get_claims(mysql_conn, alice["id"]) == {}
    claim_store.mark_claimed(mysql_conn, alice["id"], "siliconflow_voucher", 1000.0)
    assert claim_store.get_claims(mysql_conn, alice["id"])["siliconflow_voucher"] == 1000.0
    # bob 看不到 alice 的记录
    assert claim_store.get_claims(mysql_conn, bob["id"]) == {}
    # 重复打勾覆盖为最新时间
    claim_store.mark_claimed(mysql_conn, alice["id"], "siliconflow_voucher", 2000.0)
    assert claim_store.get_claims(mysql_conn, alice["id"])["siliconflow_voucher"] == 2000.0


def test_claim_store_rejects_unknown_task(mysql_conn) -> None:
    from ai_model_assistant import auth, claim_store
    from ai_model_assistant.claim_store import ClaimStoreError

    user = auth.register_user(mysql_conn, "carol", "secret123")
    with pytest.raises(ClaimStoreError):
        claim_store.mark_claimed(mysql_conn, user["id"], "not_exist", 1000.0)


def test_claim_store_rejects_auto_task(mysql_conn) -> None:
    """自动领取任务不接受打勾，防止前端绕过分组直接调用接口。"""
    from ai_model_assistant import auth, claim_store
    from ai_model_assistant.claim_store import ClaimStoreError

    user = auth.register_user(mysql_conn, "dave", "secret123")
    with pytest.raises(ClaimStoreError):
        claim_store.mark_claimed(mysql_conn, user["id"], "groq_free", 1000.0)
