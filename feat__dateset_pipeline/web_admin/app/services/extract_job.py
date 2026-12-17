"""出题异步任务状态机（对齐《接口设计说明书》§7.9 语料提取题目）。

骨架阶段仅定义状态与 job 快照结构；真实管线（种子采样→LLM 生成→
反向验证→人工核实）由 S1/S2 出题管线接入后驱动状态流转。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class ExtractJobStatus(str, Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


@dataclass
class ExtractJob:
    """提取题目任务快照（落库走 extract_job 表，迁移阶段建表）。"""

    job_id: str  # 例 JOB-EX-0042
    corpus_id: str
    target_dataset_id: str
    count: int
    strategy: str
    status: ExtractJobStatus
    pipeline: list[str]  # ["种子采样","LLM 生成","反向验证","人工核实"]
    created_at: datetime
    updated_at: datetime
