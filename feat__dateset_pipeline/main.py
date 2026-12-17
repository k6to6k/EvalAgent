"""预览与简单部署入口：只启动数据集管理端，不启动 S4 数据库或后台任务。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "web_admin"))

import uvicorn  # noqa: E402


if __name__ == "__main__":
    # 预览器可能追加 --host/--port；这些参数必须真正接管，不能重复传给 uvicorn。
    arguments = sys.argv[1:]
    # 端口优先级：--port 参数 > PORT > FLASK_PORT（预览编排器注入）> 默认 8080
    port = int(os.environ.get("PORT") or os.environ.get("FLASK_PORT") or "8080")
    if "--port" in arguments:
        port = int(arguments[arguments.index("--port") + 1])
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )
