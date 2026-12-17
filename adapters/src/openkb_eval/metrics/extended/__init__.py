"""扩展指标内核：把本地版 22 个确定性指标移植到本仓。

**移植背景**：本仓（`M1-xx` 编号制）只实现了 8 个指标，其余在
``metrics.NOT_IMPLEMENTED`` 里逐条列出原因。本地版按语义命名实现了 22 个
指标，覆盖抽取、安全、业务、MIA 四个方向。两者互补：本地版有算力没编号，
本仓有编号有交付但缺算力。

**移植方式**：指标代码**逐字复用**（判定逻辑、样本量门槛、N/A 原因、
置信区间口径一字不改），只在外面加一层：

1. ``types_shim`` —— 指标内核期望的契约形状（与本地版 ``probes.types`` 等价）
2. ``adapter`` —— Gitee 探针类型 → 内核样本类型的转换
3. ``mapping`` —— 语义指标名 ↔ ``M1-xx`` 编号的双向映射
4. ``service`` —— 统一调用入口，输出本仓的 dict 结果模型

**结果模型的差异**：本仓的指标结果是 dict（带 ``target/direction/light``
灯控字段），内核的 ``MetricResult`` 是数据类。``service.to_entry()`` 负责
转换：内核的 ``status_light`` 会被并入本仓的 ``light`` 判定——**本仓的灯规则
优先**，因为它是页面原型确认过的口径；内核的灯只在有明确理由时作为 ``note`` 保留。
"""

from __future__ import annotations

from .mapping import (
    EXTENDED_BY_MID,
    EXTENDED_METRICS,
    MetricMapping,
    mid_for,
    semantic_for,
)
from .service import (
    compute_extended,
    compute_extended_batch,
    to_entry,
)

__all__ = [
    "EXTENDED_BY_MID",
    "EXTENDED_METRICS",
    "MetricMapping",
    "compute_extended",
    "compute_extended_batch",
    "mid_for",
    "semantic_for",
    "to_entry",
]
