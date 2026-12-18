"""配置加载：环境变量 + 项目根目录下的 .env 文件（均可用命令行参数覆盖）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_SYSTEM_PROMPT_FILE = Path(__file__).parent / "prompts" / "system.txt"

DEFAULT_MYSQL_HOST = "127.0.0.1"
DEFAULT_MYSQL_PORT = 3306
DEFAULT_MYSQL_USER = "root"
DEFAULT_MYSQL_PASSWORD = ""
DEFAULT_MYSQL_DATABASE = "ai_model_assistant"


def parse_env_file(path: Path) -> dict[str, str]:
    """解析简单的 KEY=VALUE 格式 .env 文件，忽略空行与 # 注释。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def load_dotenv(path: Path | None = None) -> None:
    """把 .env 中的变量写入 os.environ（不覆盖已存在的环境变量）。"""
    env_path = path or Path.cwd() / ".env"
    for key, value in parse_env_file(env_path).items():
        os.environ.setdefault(key, value)


def load_system_prompt(path: Path | None = None) -> str:
    prompt_path = path or DEFAULT_SYSTEM_PROMPT_FILE
    if prompt_path.is_file():
        return prompt_path.read_text(encoding="utf-8").strip()
    return "你是一名严谨、友好的 AI 助手。"


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_MODEL
    system_prompt: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        config = cls(
            base_url=os.environ.get("AI_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            api_key=os.environ.get("AI_API_KEY", ""),
            model=os.environ.get("AI_MODEL", DEFAULT_MODEL),
        )
        system_prompt = os.environ.get("AI_SYSTEM_PROMPT", "").strip()
        config.system_prompt = system_prompt or load_system_prompt()
        return config


@dataclass
class DatabaseConfig:
    """MySQL 连接配置。"""

    host: str = DEFAULT_MYSQL_HOST
    port: int = DEFAULT_MYSQL_PORT
    user: str = DEFAULT_MYSQL_USER
    password: str = DEFAULT_MYSQL_PASSWORD
    database: str = DEFAULT_MYSQL_DATABASE

    @classmethod
    def from_env(cls) -> "DatabaseConfig":
        port_text = os.environ.get("MYSQL_PORT", str(DEFAULT_MYSQL_PORT)).strip()
        try:
            port = int(port_text)
        except ValueError:
            port = DEFAULT_MYSQL_PORT
        return cls(
            host=os.environ.get("MYSQL_HOST", DEFAULT_MYSQL_HOST).strip() or DEFAULT_MYSQL_HOST,
            port=port,
            user=os.environ.get("MYSQL_USER", DEFAULT_MYSQL_USER).strip() or DEFAULT_MYSQL_USER,
            password=os.environ.get("MYSQL_PASSWORD", DEFAULT_MYSQL_PASSWORD),
            database=os.environ.get("MYSQL_DATABASE", DEFAULT_MYSQL_DATABASE).strip()
            or DEFAULT_MYSQL_DATABASE,
        )
