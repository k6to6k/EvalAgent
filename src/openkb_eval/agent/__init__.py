"""智能体接口层的**路径约定**（其余部分已于 2026-12-07 移出）。

保留下来的只有 `paths.py`：报告层（r2 / r5 / snapshot）与 CLI 需要同一套
目录约定与 JSONL 读写工具，这些与“是否有智能体”无关。

已移出的部分：`contract.py`（契约清单）、`schemas.py`（JSON Schema）、
`status.py`（现状自检）、整个 `evolve/`（提案与案例）。
落盘目录约定保持不变（`eval/` 下，可用 `OPENKB_AGENT_DIR` 覆盖），
所以历史上的 `eval/proposals/`、`eval/cases/`、`eval/snapshots/` 仍能被读。
"""
from __future__ import annotations

from . import paths

__all__ = ["paths"]
