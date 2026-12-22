"""测试用 MySQL 夹具：使用独立的 `ai_model_assistant_test` 数据库，不污染正式数据。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pymysql
import pytest

from ai_model_assistant import db
from ai_model_assistant.config import DatabaseConfig, load_dotenv

BACKEND_DIR = Path(__file__).resolve().parents[1]

TABLES = (
    "usage_attempts",
    "usage_logs",
    "sessions",
    "api_keys",
    "provider_configs",
    "claim_tasks",
    "candidate_health",
    "model_catalog",
    "router_state",
    "users",
)


def make_test_db_config() -> DatabaseConfig:
    load_dotenv(BACKEND_DIR / ".env")
    base = DatabaseConfig.from_env()
    return replace(base, database=f"{base.database}_test")


def _drop_database(cfg: DatabaseConfig) -> None:
    conn = pymysql.connect(
        host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password, charset="utf8mb4", autocommit=True
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS `{cfg.database}`")
    finally:
        conn.close()


def clear_tables(conn: pymysql.connections.Connection) -> None:
    with conn.cursor() as cursor:
        cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
        for table in TABLES:
            cursor.execute(f"TRUNCATE TABLE `{table}`")
        cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
    conn.commit()


@pytest.fixture(scope="session")
def mysql_config(tmp_path_factory):
    import os

    secret_file = tmp_path_factory.mktemp("secret") / "secret.key"
    previous_secret = os.environ.get("AI_SECRET_KEY_FILE")
    os.environ["AI_SECRET_KEY_FILE"] = str(secret_file)
    cfg = make_test_db_config()
    _drop_database(cfg)
    db.init_db(cfg)
    try:
        yield cfg
    finally:
        _drop_database(cfg)
        if previous_secret is None:
            os.environ.pop("AI_SECRET_KEY_FILE", None)
        else:
            os.environ["AI_SECRET_KEY_FILE"] = previous_secret


@pytest.fixture()
def mysql_conn(mysql_config):
    conn = db.connect(mysql_config)
    clear_tables(conn)
    try:
        yield conn
    finally:
        conn.close()
