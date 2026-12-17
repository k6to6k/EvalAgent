"""测试辅助：构造全合成 S1 文档，不连接网络或真实系统。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from openkb_eval.datasets.builder.io import write_jsonl_atomic
from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)


def synthetic_document(
    number: int,
    *,
    scenario: str = "same_domain",
    text: str | None = None,
    license_verified: bool = True,
    license_name: str = "INTERNAL",
    kind: SourceKind = SourceKind.AUTHORIZED_SNAPSHOT,
    track: Track = Track.PRIVATE,
    target_datasets: list[str] | None = None,
) -> SourceDocument:
    """生成带有效摘要的合成文档；敏感字符串也全部是测试虚构值。"""
    content = text or (
        "synthetic policy "
        + " ".join(f"rule{number}_{index}" for index in range(140))
        + " synthetic@example.com 13912345678"
    )
    provenance = SourceProvenance(
        kind=kind,
        source_url=f"synthetic://authorized/{number}",
        license=license_name,
        license_verified=license_verified,
        snapshot_at="2026-10-26T00:00:00Z",
        authorization_ref="SYNTHETIC-DEMO-ONLY",
        classification="synthetic",
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )
    return SourceDocument(
        doc_id=f"synthetic-doc-{number:03d}",
        text=content,
        domain="synthetic",
        lang="en",
        track=track,
        scenario=scenario,
        target_datasets=target_datasets or ["QA-D1"],
        entity_list=[f"rule{number}"],
        provenance=provenance,
    )


def write_demo_documents(path: Path, count: int = 10) -> list[SourceDocument]:
    """按 5:2:1:2 场景构造十篇输入；只用于合成样例和测试。"""
    if not 1 <= count <= 10:
        raise ValueError("demo 文档数量必须在 1 到 10 之间")
    scenarios = ["same_domain"] * 5 + ["cross_domain"] * 2 + ["multi_hop"] + ["aggregation"] * 2
    documents: list[SourceDocument] = []
    for number, scenario in enumerate(scenarios[:count], start=1):
        if scenario == "cross_domain":
            # 合成内容不得冒充 BEIR 原生（来源标注硬规矩 §3.1）：
            # 场景是 cross_domain 不代表来源是 BEIR。合成样例标 authorized_snapshot + INTERNAL。
            # 注意：私有快照必须归 PRIVATE，合成 demo 不应指向 PUBLIC 的 QA-D2，
            # 故目标改为私有集 QA-D3（仅作场景演示，不代表真实出题目标）。
            document = synthetic_document(
                number,
                scenario=scenario,
                kind=SourceKind.AUTHORIZED_SNAPSHOT,
                track=Track.PRIVATE,
                license_name="INTERNAL",
                target_datasets=["QA-D3"],
            )
        else:
            targets = ["QA-D1"] if scenario == "same_domain" else ["QA-D3"]
            document = synthetic_document(number, scenario=scenario, target_datasets=targets)
        documents.append(document)
    write_jsonl_atomic(path, documents)
    return documents
