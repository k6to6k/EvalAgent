"""S1 站会日报生成：从批次状态机与各批次报告汇总可核验数据。

对应方案 §15.3「站会前自动推送昨日批次数据，杜绝凭感觉汇报」。
只读 batch_state.json 与各批次 s1_report.json，不写任何外部系统，不含语料原文。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class BatchDigest:
    """单个批次的日报行。"""

    batch_id: str
    status: str
    mode: str
    input_documents: int
    corpus_chunks: int
    sampled_seeds: int
    license_distribution: dict[str, int]
    updated_at: str


@dataclass
class DailyDigest:
    """一次日报的全部数据。"""

    generated_at: str
    total_batches: int
    total_documents: int
    total_chunks: int
    total_seeds: int
    license_distribution: dict[str, int] = field(default_factory=dict)
    batches: list[BatchDigest] = field(default_factory=list)


def _load_report(batch_dir: Path) -> dict[str, object] | None:
    report = batch_dir / "s1_report.json"
    if not report.is_file():
        return None
    try:
        data: dict[str, object] = json.loads(report.read_text(encoding="utf-8"))
        return data
    except (OSError, ValueError):
        return None


def collect_digest(data_root: Path, *, generated_at: datetime | None = None) -> DailyDigest:
    """遍历批次状态机，汇总各批次的实际产出与许可分布。"""
    state_path = data_root / "_meta" / "batch_state.json"
    batches: list[BatchDigest] = []
    license_distribution: dict[str, int] = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        batch_ids = list(state.get("batches", {}).keys())
    else:
        batch_ids = []
    for batch_id in batch_ids:
        report = _load_report(data_root / "corpus_pool" / batch_id)
        if report is None:
            continue
        counts = report.get("counts", {})
        lic = report.get("license_distribution", {})
        if not isinstance(counts, dict) or not isinstance(lic, dict):
            continue
        for key, value in lic.items():
            if isinstance(value, int):
                license_distribution[key] = license_distribution.get(key, 0) + value
        batches.append(
            BatchDigest(
                batch_id=batch_id,
                status=str(report.get("status", "")),
                mode=str(report.get("mode", "")),
                input_documents=int(counts.get("input_documents", 0)),
                corpus_chunks=int(counts.get("corpus_chunks", 0)),
                sampled_seeds=int(counts.get("sampled_seeds", 0)),
                license_distribution={str(k): int(v) for k, v in lic.items()},
                updated_at=str(report.get("generated_at", "")),
            )
        )
    timestamp = (generated_at or datetime.now()).isoformat()
    return DailyDigest(
        generated_at=timestamp,
        total_batches=len(batches),
        total_documents=sum(b.input_documents for b in batches),
        total_chunks=sum(b.corpus_chunks for b in batches),
        total_seeds=sum(b.sampled_seeds for b in batches),
        license_distribution=license_distribution,
        batches=batches,
    )


def render_markdown(digest: DailyDigest) -> str:
    """把汇总数据渲染成站会可读的 Markdown 日报。"""
    lines = [
        "# S1 站会日报",
        "",
        f"- 生成时间：{digest.generated_at}",
        f"- 批次数：{digest.total_batches}｜入池文档：{digest.total_documents}｜切片：{digest.total_chunks}｜种子：{digest.total_seeds}",
        "",
        "## 许可分布",
        "",
    ]
    if digest.license_distribution:
        for key, value in sorted(digest.license_distribution.items()):
            lines.append(f"- {key}：{value}")
    else:
        lines.append("- 无")
    lines += [
        "",
        "## 批次明细",
        "",
        "| 批次 | 状态 | 模式 | 文档 | 切片 | 种子 |",
        "|---|---|---|---|---|---|",
    ]
    for b in digest.batches:
        lines.append(
            f"| {b.batch_id} | {b.status} | {b.mode} | {b.input_documents} | {b.corpus_chunks} | {b.sampled_seeds} |"
        )
    lines += [
        "",
        "> 数据来自 batch_state.json 与各批次 s1_report.json，未凭感觉填报。",
        "",
    ]
    return "\n".join(lines)


def write_daily_report(data_root: Path, out_path: Path, *, generated_at: datetime | None = None) -> DailyDigest:
    """汇总并写出 Markdown 日报到指定路径。"""
    digest = collect_digest(data_root, generated_at=generated_at)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(digest), encoding="utf-8")
    return digest
