"""命令行入口：支持交互式多轮对话与单次问答。"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .assistant import Assistant
from .config import Config, load_dotenv
from .providers import create_provider
from .providers.base import ProviderError

HELP_TEXT = """可用命令：
  /help    显示本帮助
  /reset   清空当前对话历史
  /exit    退出（也可按 Ctrl+C / Ctrl+D）"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-assistant",
        description="AI 模型助手：通过 OpenAI 兼容接口进行命令行对话",
    )
    parser.add_argument("-p", "--prompt", help="单次模式：提问后直接输出回答并退出")
    parser.add_argument("--provider", default="openai-compatible", help="模型提供方（默认 openai-compatible）")
    parser.add_argument("--base-url", help="覆盖 AI_BASE_URL")
    parser.add_argument("--api-key", help="覆盖 AI_API_KEY")
    parser.add_argument("--model", help="覆盖 AI_MODEL")
    parser.add_argument("--system", help="覆盖系统提示词")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def make_assistant(args: argparse.Namespace) -> Assistant:
    load_dotenv()
    config = Config.from_env()
    if args.base_url:
        config.base_url = args.base_url.rstrip("/")
    if args.api_key:
        config.api_key = args.api_key
    if args.model:
        config.model = args.model
    if args.system:
        config.system_prompt = args.system

    provider = create_provider(
        args.provider,
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model,
    )
    return Assistant(provider=provider, system_prompt=config.system_prompt)


def run_interactive(assistant: Assistant) -> int:
    print("AI 模型助手已就绪（输入 /help 查看命令，/exit 退出）")
    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            return 0

        if not user_input:
            continue
        if user_input in {"/exit", "/quit"}:
            print("再见！")
            return 0
        if user_input == "/help":
            print(HELP_TEXT)
            continue
        if user_input == "/reset":
            assistant.reset()
            print("对话历史已清空。")
            continue

        try:
            reply = assistant.ask(user_input)
        except ProviderError as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            continue
        print(f"\n助手> {reply}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        assistant = make_assistant(args)
    except ProviderError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2

    if args.prompt is not None:
        try:
            print(assistant.ask(args.prompt))
        except (ProviderError, ValueError) as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1
        return 0

    return run_interactive(assistant)


if __name__ == "__main__":
    raise SystemExit(main())
