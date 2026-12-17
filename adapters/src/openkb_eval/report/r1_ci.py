"""R1 置信区间报告（骨架）。

规划：输入一份 RUN（`eval/runs/RUN-*.json`）与其逐题观测
（`RUN-*.cases.jsonl`），输出点估计 + 95% 区间 + 逐题明细，JSON 与 Markdown 双份。

原料已经齐备，无需重跑评测：

* 聚合值、区间、灯 —— 来自 RUN 的 `metrics`
* 逐题明细 —— 来自 `RUN-*.cases.jsonl`（qid/gold/docs/citations/abstained）

状态：0.1.0 未实现。原实现（111 行）绑在已下线的 `bench` 子命令上，只吃
`datasets/benchmark.evaluate()` 的结果、吃不了 RUN，故于 2026-12-07 移出，
备份在 `_trash/report-impl-20261207/`。等按 RUN + cases 重写时接回来。
"""
from __future__ import annotations

from pathlib import Path


def write_report(result: dict, out_dir: str | Path, *, label: str = "") -> dict[str, str]:
    """把一份报告结果写成 `<label>.json` 与 `<label>.md`。"""
    raise NotImplementedError("report.r1_ci.write_report 尚未实现，见 ROADMAP.md")


def render_markdown(result: dict) -> str:
    """把报告结果渲染成 Markdown。"""
    raise NotImplementedError("report.r1_ci.render_markdown 尚未实现，见 ROADMAP.md")
