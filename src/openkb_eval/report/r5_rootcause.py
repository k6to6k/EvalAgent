"""R5 归因证据包（骨架）。

规划：把一次劣化的可复核材料整理成一份只读报告。评测侧只做三件事，
**不做归因结论**（归因是使用方的判断，评测侧不替它下结论）：

* 列出窗口内发生变化的指标（前值、后值、Δ、灯、快照编号）；
* 原样带出窗口内被测系统的 changelog 事件；
* 汇总窗口内探针失败码分布与 RUN 摘要。

证据包不写 `conclusion`、不猜 `root_cause`；使用方可以拿它做归因，
但必须自己引用 `evidence_refs`。报告落盘 `<home>/reports/R5-*.{json,md}`，
不写历史快照、不改任何 RUN。

状态：0.1.0 未实现。原实现（261 行）于 2026-12-07 移出，
备份在 `_trash/report-impl-20261207/`。移除原因与 R2 相同；且它原本的
消费方是 `agent/` 与 `evolve/`（同期已移出），链路是断的。

原料无需重跑评测：RUN json + `eval/changelog/<kb>.jsonl`。
"""
from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any


def read_changelog(kb: str, *, home: str | Path | None = None,
                   since: Any = "", until: Any = "") -> list[dict]:
    """读取窗口内被测系统的 changelog 事件。"""
    raise NotImplementedError("report.r5_rootcause.read_changelog 尚未实现，见 ROADMAP.md")


def collect(kb: str, *, home: str | Path | None = None, since: Any = "",
            until: Any = "", metric_ids: Iterable[str] = ()) -> dict:
    """收集证据：变动指标 + changelog 事件 + 探针错误分布。"""
    raise NotImplementedError("report.r5_rootcause.collect 尚未实现，见 ROADMAP.md")


def build(kb: str, *, home: str | Path | None = None, since: Any = "",
          until: Any = "", metric_ids: Iterable[str] = ()) -> dict:
    """组装完整证据包（含编号与 schema 版本）。"""
    raise NotImplementedError("report.r5_rootcause.build 尚未实现，见 ROADMAP.md")


def write(report: dict, out_dir: str | Path | None = None) -> dict[str, str]:
    """把证据包落盘成 json + md。"""
    raise NotImplementedError("report.r5_rootcause.write 尚未实现，见 ROADMAP.md")


def render_markdown(report: dict) -> str:
    """把证据包渲染成 Markdown。"""
    raise NotImplementedError("report.r5_rootcause.render_markdown 尚未实现，见 ROADMAP.md")
