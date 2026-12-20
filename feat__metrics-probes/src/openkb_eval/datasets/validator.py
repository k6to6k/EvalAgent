"""入库前校验：Schema 严格、引用完整性、唯一性、一致性交叉、载荷脱敏、判据材料完整性。"""

from __future__ import annotations

# TODO(M1): 实现 validate(dataset) -> ValidationReport，失败整批拒收并逐条返回原因（评测集规范 §3.7）。
