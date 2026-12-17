"""``python -m openkb_eval`` 入口：等价于 ``openkb-eval`` 命令。

本文件只做转发，不实现任何业务逻辑；参数与子命令由 ``cli.main:app`` 定义。
"""

from __future__ import annotations

import sys

from openkb_eval.cli.main import app


def main() -> int:
    """以无参数方式调用 typer 应用；typer 自行处理 argv 与退出码。"""
    app()
    return 0


if __name__ == "__main__":
    sys.exit(main())
