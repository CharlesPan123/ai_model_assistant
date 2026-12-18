"""MySQL 数据库（PyMySQL）连接、UTC 时间转换与表结构初始化。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymysql
import pymysql.cursors

from .config import DatabaseConfig

SCHEMA_FILE = Path(__file__).with_name("sql") / "schema.sql"


def utc_now() -> datetime:
    """返回不带时区的 UTC 当前时间，用于写入 MySQL DATETIME 字段。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def epoch_to_db(timestamp: float | None) -> datetime | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)


def db_to_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


def connect(config: DatabaseConfig | None = None) -> pymysql.connections.Connection:
    cfg = config or DatabaseConfig.from_env()
    return pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        database=cfg.database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=10,
        read_timeout=60,
        write_timeout=60,
    )


def load_schema_statements() -> list[str]:
    sql = SCHEMA_FILE.read_text(encoding="utf-8")
    statements: list[str] = []
    for raw in sql.split(";"):
        # 去掉整行注释
        lines = [line for line in raw.splitlines() if not line.strip().startswith("--")]
        statement = "\n".join(lines).strip()
        if statement:
            statements.append(statement)
    return statements


def init_db(config: DatabaseConfig | None = None) -> None:
    """创建数据库（如不存在）并初始化全部表结构（幂等）。"""
    cfg = config or DatabaseConfig.from_env()
    connection = pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
    )
    try:
        with connection.cursor() as cursor:
            database = cfg.database.replace("`", "``")
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{database}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            cursor.execute(f"USE `{database}`")
            statements = load_schema_statements()
            for statement in statements:
                cursor.execute(statement)
    finally:
        connection.close()


def main() -> int:
    """命令行入口：python -m ai_model_assistant.db 初始化 MySQL 数据库与表。"""
    from .config import load_dotenv

    load_dotenv()
    cfg = DatabaseConfig.from_env()
    init_db(cfg)
    print(
        f"MySQL 数据库与表已初始化：{cfg.user}@{cfg.host}:{cfg.port}/{cfg.database} "
        f"（共 {len(load_schema_statements())} 张表）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
