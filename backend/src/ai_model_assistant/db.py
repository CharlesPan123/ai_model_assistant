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


def _migrate_provider_configs(cursor) -> None:
    """兼容旧库：把全局 provider_configs 迁移为按用户隔离的 (user_id, provider)。

    旧数据归到原修改人（updated_by）；若修改人为空则归到最早注册的用户。
    """
    cursor.execute("SHOW COLUMNS FROM provider_configs LIKE 'user_id'")
    if cursor.fetchone() is None:
        cursor.execute(
            "ALTER TABLE provider_configs ADD COLUMN user_id BIGINT UNSIGNED NULL "
            "COMMENT '所属用户ID（每个用户独立配置自己的厂商）' FIRST"
        )
        cursor.execute("SELECT MIN(id) FROM users")
        fallback_row = cursor.fetchone()
        fallback_id = fallback_row[0] if fallback_row else None
        cursor.execute(
            "UPDATE provider_configs SET user_id = COALESCE(updated_by, %s)",
            (fallback_id,),
        )
        cursor.execute("DELETE FROM provider_configs WHERE user_id IS NULL")
        cursor.execute(
            "ALTER TABLE provider_configs MODIFY COLUMN user_id BIGINT UNSIGNED NOT NULL "
            "COMMENT '所属用户ID（每个用户独立配置自己的厂商）'"
        )

    cursor.execute(
        """
        SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'provider_configs'
          AND CONSTRAINT_NAME = 'PRIMARY'
        ORDER BY ORDINAL_POSITION
        """
    )
    pk_columns = [row[0] for row in cursor.fetchall()]
    if pk_columns != ["user_id", "provider"]:
        cursor.execute(
            "ALTER TABLE provider_configs DROP PRIMARY KEY, ADD PRIMARY KEY (user_id, provider)"
        )

    cursor.execute(
        """
        SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS
        WHERE CONSTRAINT_SCHEMA = DATABASE()
          AND TABLE_NAME = 'provider_configs'
          AND CONSTRAINT_NAME = 'fk_provider_configs_owner'
        """
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            "ALTER TABLE provider_configs ADD CONSTRAINT fk_provider_configs_owner "
            "FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE"
        )

    cursor.execute(
        """
        SELECT COUNT(*) FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'provider_configs'
          AND INDEX_NAME = 'idx_provider_configs_user_priority'
        """
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            "ALTER TABLE provider_configs ADD KEY idx_provider_configs_user_priority (user_id, priority)"
        )


def _migrate_provider_billing_type(cursor) -> None:
    """兼容旧库：补充计费类型字段，并把默认付费的 DeepSeek 旧配置标记为付费模型。"""
    cursor.execute("SHOW COLUMNS FROM provider_configs LIKE 'billing_type'")
    if cursor.fetchone() is None:
        cursor.execute(
            "ALTER TABLE provider_configs ADD COLUMN billing_type VARCHAR(16) NOT NULL DEFAULT 'free' "
            "COMMENT '计费类型：free免费模型 credit积分模型 paid付费模型（路由严格按 免费→积分→付费 顺序）' "
            "AFTER models"
        )
        # 旧库没有计费类型字段，DeepSeek 官方为付费 API，迁移时标记为 paid，避免被误当作免费模型优先调用
        cursor.execute(
            "UPDATE provider_configs SET billing_type = 'paid' WHERE provider = 'deepseek'"
        )


def _migrate_users(cursor) -> None:
    """兼容旧库：为用户表补充禁用登录标记字段。"""
    cursor.execute("SHOW COLUMNS FROM users LIKE 'disabled'")
    if cursor.fetchone() is None:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN disabled TINYINT(1) NOT NULL DEFAULT 0 "
            "COMMENT '是否禁用登录：1禁用 0正常（管理员可在用户管理页禁用账号登录）' AFTER is_admin"
        )


def _ensure_column(cursor, table: str, column: str, ddl: str) -> None:
    cursor.execute(f"SHOW COLUMNS FROM `{table}` LIKE %s", (column,))
    if cursor.fetchone() is None:
        cursor.execute(ddl)


def _migrate_p0_columns(cursor) -> None:
    """兼容旧库：补充 P0 网关所需的流式/提交点/冷却列（幂等）。"""
    _ensure_column(
        cursor,
        "usage_logs",
        "stream",
        "ALTER TABLE usage_logs ADD COLUMN stream TINYINT(1) NOT NULL DEFAULT 0 "
        "COMMENT '是否流式请求：1是 0否' AFTER failover_count",
    )
    _ensure_column(
        cursor,
        "usage_logs",
        "first_token_ms",
        "ALTER TABLE usage_logs ADD COLUMN first_token_ms INT UNSIGNED NOT NULL DEFAULT 0 "
        "COMMENT '首 token 延迟（毫秒；仅流式且产生内容时大于 0）' AFTER duration_ms",
    )
    _ensure_column(
        cursor,
        "usage_attempts",
        "first_token_ms",
        "ALTER TABLE usage_attempts ADD COLUMN first_token_ms INT UNSIGNED NOT NULL DEFAULT 0 "
        "COMMENT '该候选首 token 延迟（毫秒；仅流式）' AFTER duration_ms",
    )
    _ensure_column(
        cursor,
        "usage_attempts",
        "committed",
        "ALTER TABLE usage_attempts ADD COLUMN committed TINYINT(1) NOT NULL DEFAULT 0 "
        "COMMENT '是否为最终对外提交内容的候选（流式提交后不再切换）' AFTER first_token_ms",
    )
    _ensure_column(
        cursor,
        "usage_attempts",
        "rest_until",
        "ALTER TABLE usage_attempts ADD COLUMN rest_until DATETIME NULL DEFAULT NULL "
        "COMMENT '本次失败后该候选的冷却截止时间（UTC；无冷却为 NULL）' AFTER committed",
    )


def _migrate_context_column(cursor) -> None:
    """兼容旧库：usage_logs 新增上下文构成列（幂等，只存数字不存原文）。"""
    _ensure_column(
        cursor,
        "usage_logs",
        "context_json",
        "ALTER TABLE usage_logs ADD COLUMN context_json TEXT NULL "
        "COMMENT '上下文构成（JSON：按角色 token/条数/图片分段数，不含原文）' AFTER attempts_json",
    )


def _migrate_router_state(cursor) -> None:
    """兼容旧库：聊天与生图成功缓存分开持久化（幂等）。"""
    _ensure_column(
        cursor,
        "router_state",
        "image_preferred_key",
        "ALTER TABLE router_state ADD COLUMN image_preferred_key VARCHAR(128) NOT NULL DEFAULT '' "
        "COMMENT '最近一次成功生图的候选 key（厂商:模型），与聊天缓存分开、下次生图优先复用' "
        "AFTER preferred_key",
    )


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
            _migrate_users(cursor)
            _migrate_provider_configs(cursor)
            _migrate_provider_billing_type(cursor)
            _migrate_p0_columns(cursor)
            _migrate_router_state(cursor)
            _migrate_context_column(cursor)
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
