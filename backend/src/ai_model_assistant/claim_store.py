"""领取任务的 MySQL 存储：按用户隔离记录每个任务的上次领取时间。"""

from __future__ import annotations

import pymysql

from .claim_tasks import CLAIM_MODE_AUTO, get_task
from .db import db_to_epoch, epoch_to_db


class ClaimStoreError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def get_claims(conn: pymysql.connections.Connection, user_id: int) -> dict[str, float]:
    """返回该用户的领取记录：task_id -> 上次领取时间（epoch 秒）。"""
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT task_id, last_claimed_at FROM claim_tasks WHERE user_id = %s",
            (user_id,),
        )
        rows = cursor.fetchall()
    return {row["task_id"]: db_to_epoch(row["last_claimed_at"]) for row in rows}


def mark_claimed(
    conn: pymysql.connections.Connection, user_id: int, task_id: str, now: float
) -> float:
    """把某任务标记为已领取（幂等 upsert）；未知 task_id 抛 ClaimStoreError(404)。"""
    task = get_task(task_id)
    if task is None:
        raise ClaimStoreError("未知的领取任务", status=404)
    if task.claim_mode == CLAIM_MODE_AUTO:
        raise ClaimStoreError("该额度自动发放，无需打勾", status=400)
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO claim_tasks (user_id, task_id, last_claimed_at)
            VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE last_claimed_at = VALUES(last_claimed_at)
            """,
            (user_id, task.id, epoch_to_db(now)),
        )
    conn.commit()
    return now
