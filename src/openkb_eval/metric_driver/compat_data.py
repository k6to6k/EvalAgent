"""看板要的两张表：哪些编号引擎能算、不能算的给什么理由。

旧 ``metrics/__init__.py`` 里有 ``ENGINE_SUPPORT`` / ``NOT_IMPLEMENTED`` 两个常量，
指标实现换成组员那份后它们不存在了；而看板的"算法说明/能力矩阵"两个端点要用。
这里按**引擎的实际能力现算**，不维护第二份手写清单——手写清单一定会和代码走散。
"""

from __future__ import annotations

from ..metrics.catalog import DEFINITIONS
from .mapping import EXTENDED_METRICS

#: 引擎（组员那份）真实提供实现的 code
_ENGINE_CODES = frozenset(d.code for d in DEFINITIONS)


def _mid_supported(mid: str) -> bool:
    """该编号下至少有一个语义在引擎里有实现。"""
    return any(m.semantic in _ENGINE_CODES for m in EXTENDED_METRICS if m.mid == mid)


_ALL_MIDS = tuple(sorted({m.mid for m in EXTENDED_METRICS}))

#: 引擎能算的编号
ENGINE_SUPPORT: frozenset[str] = frozenset(m for m in _ALL_MIDS if _mid_supported(m))

#: 引擎没有对应实现的编号 → 理由。这些是本仓自加的语义（引擎清单里没有）
NOT_IMPLEMENTED: dict[str, str] = {
    m: "本仓自加项：引擎清单无对应实现"
    for m in _ALL_MIDS
    if m not in ENGINE_SUPPORT
}

__all__ = ["ENGINE_SUPPORT", "NOT_IMPLEMENTED"]
