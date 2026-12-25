"""防泄漏隔离：装载前题目/gold 与被测语料哈希交叉比对，命中即中止。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EvaluationArtifact:
    """隔离仓中的完整评测记录/独立gold文档，不是检索gold_doc_ids指向的源文档。"""

    document_id: str
    content_sha256: str


@dataclass(frozen=True)
class IndexInventory:
    document_ids: frozenset[str]
    content_sha256: frozenset[str]
    complete: bool
    source_ref: str


class IndexLeakDetected(ValueError):
    """An evaluation artifact is already present in the tested index."""


def check_index_isolation(
    artifacts: Iterable[EvaluationArtifact], inventory: IndexInventory
) -> None:
    if inventory.complete is not True or not inventory.source_ref.strip():
        raise ValueError("被测索引清单不完整或缺来源，不能宣称隔离检查通过")
    if any(
        not isinstance(h, str) or re.fullmatch(r"[0-9a-f]{64}", h) is None
        for h in inventory.content_sha256
    ):
        raise ValueError("被测索引全文指纹格式错误")
    for artifact in artifacts:
        if (
            not artifact.document_id.strip()
            or re.fullmatch(r"[0-9a-f]{64}", artifact.content_sha256) is None
        ):
            raise ValueError("隔离仓文档ID或全文指纹无效")
        if (
            artifact.document_id in inventory.document_ids
            or artifact.content_sha256 in inventory.content_sha256
        ):
            raise IndexLeakDetected("题目或独立金标准记录已进入被测索引，中止本轮装载")


def make_isolation_check(
    records: Mapping[tuple[str, str], tuple[EvaluationArtifact, ...]],
    inventory_provider: Callable[[], IndexInventory],
) -> Callable[[Any], None]:
    """记录键为(dataset_id,case_id)。清单由上游探针/装载服务提供，不旁路直连被测数据库。"""

    def check(plan: Any) -> None:
        selected: list[EvaluationArtifact] = []
        for dataset in plan.datasets:
            for case in dataset.cases:
                artifacts = records.get((dataset.dataset_id, case.case_id))
                if not artifacts:
                    raise ValueError("所选评测记录缺隔离仓ID及全文指纹")
                selected.extend(artifacts)
        check_index_isolation(selected, inventory_provider())

    return check
