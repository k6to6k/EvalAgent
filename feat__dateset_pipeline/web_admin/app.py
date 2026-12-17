"""预览/编排服务入口：转发启动数据集管理端（等价仓库根目录 web.py）。

说明：本文件与 ``app/`` 包同目录。Python 导入时包优先于同名模块，
``uvicorn.run("app.main:app")`` 仍解析到 ``app/`` 包，不受本文件影响；
仅当编排器以 ``python app.py`` 方式启动本目录时才执行此文件。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for extra in (str(HERE), str(ROOT), str(ROOT / "src")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

# 首选：编排器创建 .venv_mai 时按本目录 requirements.txt 安装依赖，纯 venv 内运行。
# 兜底：编排器未安装依赖时，以子进程方式借用已装依赖的解释器执行仓库根 web.py，
# 父进程保持存活并转发 SIGTERM/SIGINT——与 execv 不同，生命周期始终绑定编排器，
# 停止时父子进程一起退出，不会产生无法回收的孤儿进程。

try:
    import uvicorn  # noqa: E402

    _HAS_DEPS = True
except ImportError:
    _HAS_DEPS = False


def _run_via_system_interpreter() -> int:
    import shutil
    import signal
    import subprocess

    candidates = ["/home/meta/miniconda3/envs/py311/bin/python"]
    which_python = shutil.which("python3")
    if which_python:
        candidates.append(which_python)
    interpreter = next((item for item in candidates if Path(item).is_file()), None)
    if interpreter is None:
        raise SystemExit("当前 venv 缺少管理端依赖，且找不到已装依赖的 Python 解释器")
    child = subprocess.Popen([interpreter, str(ROOT / "web.py"), *sys.argv[1:]])

    def _forward(_signum: int, _frame: object) -> None:
        child.terminate()

    signal.signal(signal.SIGTERM, _forward)
    signal.signal(signal.SIGINT, _forward)
    return child.wait()


if __name__ == "__main__":
    if not _HAS_DEPS:
        raise SystemExit(_run_via_system_interpreter())
    # 预览器可能追加 --host/--port；这些参数必须真正接管，不能重复传给 uvicorn。
    # 端口优先级：--port 参数 > PORT > FLASK_PORT（预览编排器注入）> 默认 8080
    arguments = sys.argv[1:]
    port = int(os.environ.get("PORT") or os.environ.get("FLASK_PORT") or "8080")
    if "--port" in arguments:
        port = int(arguments[arguments.index("--port") + 1])
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=port,
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )
