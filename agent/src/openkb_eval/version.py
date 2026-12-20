"""版本号单一来源（工程规划 §2.1：``version.py`` 独立存放，供打包与报告引用）。"""

from __future__ import annotations

VERSION = "0.2.0"

#: 兼容入口：``from openkb_eval import __version__`` 与 ``from openkb_eval.version import VERSION``
#: 共用同一常量，避免两处独立维护（dev/EvalAgent 导读 P-16 的修复方式）。
__version__ = VERSION

__all__ = ["VERSION", "__version__"]
