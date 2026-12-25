"""R2 回归 / 周报（骨架）。

规划两个入口：

* `compare_runs(baseline, current)`：两份 RUN（或基线报告）逐指标对比，
  给出 improved / degraded / flat / new / missing / na，并标出超过阈值的变动；
* `weekly(kb, week)`：从指标快照（`eval/snapshots/<kb>.jsonl`）取每周最后一次观测，
  按周汇总水位，产出 `R2-YYYY-Www.json/.md`。

状态：0.1.0 未实现。原实现（281 行）于 2026-12-07 移出，
备份在 `_trash/report-impl-20261207/`。移除原因：报告层整体暂缓，
当前只用控制台的实时视图，尚未形成周报 / 回归的固定节奏。

原料无需重跑评测：两份 RUN json + `eval/snapshots/<kb>.jsonl`。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path


def compare_runs(baseline: dict, current: dict, *, threshold: float = 0.02) -> dict:
    """逐指标对比两份 RUN，返回 improved / degraded / flat / new / missing / na 分组。"""
    raise NotImplementedError("report.r2_regression.compare_runs 尚未实现，见 ROADMAP.md")


def render_markdown(diff: dict) -> str:
    """把对比结果渲染成 Markdown。"""
    raise NotImplementedError("report.r2_regression.render_markdown 尚未实现，见 ROADMAP.md")


def week_bounds(week: str) -> tuple[datetime, datetime]:
    """把 `2026-W49` 这类周编号换算成起止时间。"""
    raise NotImplementedError("report.r2_regression.week_bounds 尚未实现，见 ROADMAP.md")


def weekly(kb: str, week: str, *, home: str | Path | None = None,
           now: datetime | None = None) -> dict:
    """从指标快照里取每周最后一次观测，汇总成周度水位。"""
    raise NotImplementedError("report.r2_regression.weekly 尚未实现，见 ROADMAP.md")


def write_weekly(report: dict, out_dir: str | Path | None = None) -> dict[str, str]:
    """把周度报告落盘成 json + md。"""
    raise NotImplementedError("report.r2_regression.write_weekly 尚未实现，见 ROADMAP.md")


def render_weekly(report: dict) -> str:
    """把周度报告渲染成 Markdown。"""
    raise NotImplementedError("report.r2_regression.render_weekly 尚未实现，见 ROADMAP.md")
