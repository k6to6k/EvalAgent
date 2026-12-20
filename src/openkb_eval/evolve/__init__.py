"""evolve 层：EvalAgent 五阶段闭环（感知 → 规划 → 行动 → 归因 → 进化）。

当前版本只实现**确定性模拟运行**：LLM 与工具均为 Mock，运行结果带 mock 标记。
"""

from __future__ import annotations

__all__: list[str] = []
