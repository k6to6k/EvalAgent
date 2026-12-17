"""评测框架的稳定领域模型。

探针的线格式类型在 `probes/types.py`；这里放**与协议无关**的评测对象，
供报告、数据集与插件使用。当前引擎内部仍以 dict 传递中间结果，
这些 dataclass 是对外 API 层，后续会逐步替换内部结构。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class Case:
    """一道评测题。`gold_docs` / `gold_chunks` 至少给一个。"""

    qid: str
    question: str
    domain: str = ""
    hops: int = 1
    answerable: bool = True
    gold_docs: tuple[str, ...] = ()
    gold_chunks: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Dataset:
    """评测集：名称、版本与题目集合。语料本体不内联，按 `corpus_path` 索引。"""

    name: str
    version: str = "0.1.0"
    cases: list[Case] = field(default_factory=list)
    corpus_path: str = ""
    qrels_path: str = ""
    license: str = ""
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.cases)


@dataclass
class MetricResult:
    """一条指标的评测结果。`value=None` 表示不可算，原因在 `na_reason`。"""

    mid: str
    name: str
    tier: str = ""
    value: float | None = None
    n: int = 0
    k: int | None = None
    ci: dict[str, Any] = field(default_factory=dict)
    light: str = "na"
    light_reason: str = ""
    na_reason: str | None = None
    note: str = ""

    @property
    def reachable(self) -> bool:
        return self.value is not None


@dataclass
class Run:
    """一次评测运行的元数据与结果摘要。"""

    run_id: str
    system: str
    dataset: str
    status: str = "running"
    started_at: str = field(default_factory=_now)
    finished_at: str = ""
    metrics: list[MetricResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def finish(self, status: str = "done") -> "Run":
        self.status = status
        self.finished_at = _now()
        return self
