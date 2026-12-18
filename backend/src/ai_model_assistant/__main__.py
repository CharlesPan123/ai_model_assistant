"""允许通过 `python -m ai_model_assistant` 启动。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
