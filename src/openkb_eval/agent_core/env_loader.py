"""``.env`` 文件加载入口。

设计依据：
- EC-05「环境变量 + 配置文件两级覆盖」；``config.py`` 只读 ``os.environ``，本模块负责
  把本地 ``.env`` 注入 ``os.environ``，让真实接入无需每次手动 export。
- 安全边界：``.env`` 已在 ``.gitignore`` 中；密钥只在本机文件中，**不得**写入
  ``.env.example``、源码、文档或测试。

行为约定（刻意保守）：
- **不覆盖**已存在的环境变量：显式 export 的值优先，便于临时调试与 CI 注入。
- ``python-dotenv`` 未安装时静默跳过，不抛异常、不影响无 ``.env`` 的运行。
- ``.env`` 不存在时静默返回，交由 ``config.py`` 报缺失项。
"""

from __future__ import annotations

from pathlib import Path


def load_env_file(path: str | Path | None = None, *, override: bool = False) -> bool:
    """把 ``.env`` 中的键值注入进程环境变量。

    :param path: ``.env`` 路径；缺省为当前工作目录下的 ``.env``。
    :param override: 是否覆盖已存在的环境变量（默认 ``False``：已存在的优先）。
    :return: 是否成功读取到 ``.env`` 并注入。
    """
    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]
    except ImportError:
        return False

    env_path = Path(path) if path is not None else Path.cwd() / ".env"
    if not env_path.is_file():
        return False
    return bool(load_dotenv(dotenv_path=env_path, override=override))


def find_project_root(start: str | Path | None = None) -> Path:
    """从 ``start``（缺省为当前文件）向上查找含 ``pyproject.toml`` 的目录。"""
    current = Path(start) if start is not None else Path(__file__).resolve()
    if current.is_file():
        current = current.parent
    for parent in (current, *current.parents):
        if (parent / "pyproject.toml").is_file():
            return parent
    return current


__all__ = ["find_project_root", "load_env_file"]
