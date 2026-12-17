"""S2 输入检查记录（新增产物，不修改 S1 的 s1_report）。

定位：S1/S2 联调反馈。只记录输入检查结果，不预先定义 S3/S4 的退回流程。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RECORDS_FILENAME = "s2_input_check.records.jsonl"
SUMMARY_FILENAME = "s2_input_check.summary.json"

COUNTS_NOTES = (
    "scanned=seed_queue.jsonl 总行数（含无法解析的行）",
    "applicable=target_datasets 含本次 dataset_id 且结构可解析的种子数（含出错者）",
    "skipped=合法但不适用本次 dataset_id 的种子数（数据本身无错）",
    "error=种子级数据错误数 + corpus 级错误条目数",
    "valid=通过全部检查的种子数",
    "selected=valid 按文件顺序取前 max_seeds 个，仅此部分交给后续生成；"
    "max_seeds 是联调输入规模上限，不是候选产出配额",
    "complete=True 仅表示 S1 输入检查完成（无歧义/无损坏行）；"
    "不代表候选生成、Schema 校验或内容质量已通过，complete=False 表示批次存在歧义或损坏",
)


class SeedCheckRecord(BaseModel):
    """逐条检查记录；无法解析 seed_id 时 seed_id=None 并保留文件名与行号。"""

    model_config = ConfigDict(extra="forbid")

    batch_id: str
    seed_id: str | None = None
    chunk_id: str | None = None
    status: Literal["ok", "skip", "error"]
    code: str | None = None  # error 时为 InputErrorCode 值；skip 时为 SkipReason 值
    field: str | None = None
    message: str
    source_file: str
    line_no: int = Field(ge=1)


class BatchCheckSummary(BaseModel):
    """批次汇总，附各计数口径说明。"""

    model_config = ConfigDict(extra="forbid")

    batch_id: str
    dataset_id: str
    checked_at: datetime
    scanned: int = Field(ge=0)
    applicable: int = Field(ge=0)
    skipped: int = Field(ge=0)
    error: int = Field(ge=0)
    valid: int = Field(ge=0)
    selected: int = Field(ge=0)
    max_seeds: int = Field(gt=0)
    quota: dict[str, object] = Field(default_factory=dict)
    error_code_counts: dict[str, int] = Field(default_factory=dict)
    skip_reason_counts: dict[str, int] = Field(default_factory=dict)
    complete: bool
    counts_notes: list[str] = Field(default_factory=lambda: list(COUNTS_NOTES))


def write_check_report(
    records: list[SeedCheckRecord],
    summary: BatchCheckSummary,
    out_dir: Path,
) -> tuple[Path, Path]:
    """落盘检查记录与汇总；文件名与 S1 产物（s1_report.json 等）严格分离。"""

    out_dir.mkdir(parents=True, exist_ok=True)
    records_path = out_dir / RECORDS_FILENAME
    with records_path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(record.model_dump_json() + "\n")
    summary_path = out_dir / SUMMARY_FILENAME
    summary_path.write_text(
        json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return records_path, summary_path


__all__ = [
    "BatchCheckSummary",
    "COUNTS_NOTES",
    "RECORDS_FILENAME",
    "SUMMARY_FILENAME",
    "SeedCheckRecord",
    "write_check_report",
]
