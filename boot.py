"""预览服务启动引导。

为什么要这个文件
----------------
预览平台采用的启动命令是 ``<repo>/.venv/bin/python app.py``。该虚拟环境是**现建的**，
里面通常只有 pip / setuptools；如果平台没有执行 ``pip install -r requirements.txt``，
进程会在导入 Flask 时直接以 ImportError 退出——表现为「进程意外退出」而看不到具体原因。

本文件负责三件事（都不影响业务代码，也不改变正式依赖管理）：

1. 若当前解释器缺少运行依赖，在**可联网**的前提下用 ``sys.executable -m pip``
   安装 ``requirements.txt``（依赖仍以该文件为唯一来源）；
2. 依赖就绪后把 ``app.py`` 当作模块加载并启动，使 Flask 进程保持在前台
   （不能用 ``execv`` 替换进程，否则平台无法跟踪 PID）；
3. 任何失败都把**原因**打印出来并返回明确的退出码，避免只剩一句「进程意外退出」。

用法
----
    python boot.py            # 等价于 python app.py，但带依赖自检
    FLASK_PORT=30114 python boot.py
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REQUIREMENTS = ROOT / "requirements.txt"
APP = ROOT / "app.py"

#: 运行预览服务所需的最小导入集合（与 requirements.txt 保持一致）
REQUIRED_MODULES = ("flask", "pydantic", "yaml")


def _missing_modules() -> list[str]:
    missing: list[str] = []
    for name in REQUIRED_MODULES:
        if importlib.util.find_spec(name) is None:
            missing.append(name)
    return missing


def _install_requirements() -> tuple[bool, str]:
    """使用**当前解释器**安装依赖，保证装进的是平台指定的虚拟环境。"""
    if not REQUIREMENTS.is_file():
        return False, f"未找到依赖清单: {REQUIREMENTS}"
    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--timeout",
        "20",
        "--retries",
        "1",
        "-r",
        str(REQUIREMENTS),
    ]
    print(f"[boot] 依赖缺失，尝试安装: {' '.join(command)}", flush=True)
    try:
        completed = subprocess.run(  # noqa: S603 - 命令由本文件固定构造，不含外部输入
            command,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "pip install 超时（240s）"
    except OSError as exc:  # 找不到 pip 等
        return False, f"无法执行 pip: {exc}"

    if completed.stdout.strip():
        print(completed.stdout.strip()[-2000:], flush=True)
    if completed.returncode != 0:
        print(completed.stderr.strip()[-2000:], flush=True)
        return False, f"pip install 退出码 {completed.returncode}"
    return True, "安装完成"


def _load_app():  # noqa: ANN202 - 返回 Flask app，避免在此引入 flask 类型依赖
    spec = importlib.util.spec_from_file_location("openkb_preview_app", APP)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {APP}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)  # 执行 app.py 的模块级代码（含 sys.path 引导）
    return module.app


def main() -> int:
    missing = _missing_modules()
    if missing:
        print(f"[boot] 缺少模块: {missing}", flush=True)
        ok, message = _install_requirements()
        print(f"[boot] {message}", flush=True)
        if not ok:
            print(
                "[boot] 依赖安装失败：预览环境无法访问 PyPI 时，请预置依赖或改用已装依赖的解释器。",
                file=sys.stderr,
                flush=True,
            )
            return 1
        still_missing = _missing_modules()
        if still_missing:
            print(f"[boot] 安装后仍缺少模块: {still_missing}", file=sys.stderr, flush=True)
            return 1

    if not APP.is_file():
        print(f"[boot] 缺少入口文件: {APP}", file=sys.stderr, flush=True)
        return 1

    flask_app = _load_app()
    port = int(os.environ.get("FLASK_PORT", "8000"))
    print(f"[boot] 启动预览服务: 0.0.0.0:{port}", flush=True)
    # 保持进程在前台：平台依赖该进程的存活状态
    flask_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
