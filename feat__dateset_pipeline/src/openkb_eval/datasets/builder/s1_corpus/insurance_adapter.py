"""保险语料 MD → S1 SourceDocument 适配器。

仅转换 A 类干净文档； PRIVATE 轨；不含公司机密，只含已授权的保险业务语料。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.insurance_classifier import (
    ClassificationResult,
    classify_corpus,
)
from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)

SOURCE_URL_PREFIX = "company://insurance-corpus/"
LICENSE_TAG = "INTERNAL"
AUTHORIZATION_REF = "company-2026-11 insurance corpus for OpenKB-Eval PRIVATE track"
SNAPSHOT_AT = datetime(2026, 11, 17, tzinfo=UTC)
SOURCE_DATASET = "company-insurance"
LANG = "zh"
SCENARIO = "same_domain"
TARGET_DATASETS = ["QA-D1", "QA-D3", "QA-D5"]
TRACK = Track.PRIVATE
CLASSIFICATION = "internal"


def _stable_doc_id(relative_path: str, content_sha256: str) -> str:
    """文件路径+摘要派生稳定 doc_id，同一路径/内容始终相同。"""
    digest = hashlib.sha256(f"{relative_path}:{content_sha256}".encode("utf-8")).hexdigest()
    return f"insurance-{digest[:24]}"


def _domain(relative_path: str) -> str:
    parts = relative_path.split("/")
    if len(parts) >= 3 and parts[0] == "20款产品":
        return parts[1]
    if len(parts) >= 2:
        return parts[0]
    return "insurance"


def _clean_text(text: str) -> str:
    """去掉 Markdown 源头信息（# 源文件/路径 前缀），保留正文与表格结构。"""
    cleaned_lines: list[str] = []
    skip_header = True
    for line in text.splitlines():
        if skip_header and (
            line.startswith("# 源文件:") or line.startswith("# 路径:") or not line.strip()
        ):
            continue
        skip_header = False
        cleaned_lines.append(line)
    cleaned = "\n".join(cleaned_lines).strip()
    if not cleaned:
        raise ValueError("清洗后正文为空")
    return cleaned


def convert_a_class(
    root: Path,
    *,
    snapshot_at: datetime | None = None,
) -> tuple[list[SourceDocument], list[ClassificationResult]]:
    """把语料目录里 A 类干净文件转换为 S1 SourceDocument。"""
    results = classify_corpus(root)
    documents: list[SourceDocument] = []
    snapshot = snapshot_at or SNAPSHOT_AT
    for result in results:
        if result.category != "A":
            continue
        path = result.path
        text = path.read_text(encoding="utf-8", errors="replace")
        cleaned = _clean_text(text)
        content_sha256 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        doc_id = _stable_doc_id(result.relative_path, content_sha256)
        provenance = SourceProvenance(
            kind=SourceKind.AUTHORIZED_SNAPSHOT,
            source_url=f"{SOURCE_URL_PREFIX}{result.relative_path}",
            license=LICENSE_TAG,
            license_verified=True,
            snapshot_at=snapshot,
            authorization_ref=AUTHORIZATION_REF,
            classification=CLASSIFICATION,
            content_sha256=content_sha256,
            source_dataset=SOURCE_DATASET,
            native_id=result.relative_path,
        )
        documents.append(
            SourceDocument(
                doc_id=doc_id,
                text=cleaned,
                domain=_domain(result.relative_path),
                lang=LANG,
                track=TRACK,
                scenario=SCENARIO,
                target_datasets=list(TARGET_DATASETS),
                entity_list=[],
                provenance=provenance,
            )
        )
    return documents, results


def write_authorized_jsonl(
    documents: list[SourceDocument],
    dest_path: Path,
) -> int:
    """按行写入 S1 授权 JSONL，返回写入数量。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(json.dumps(document.model_dump(mode="json"), ensure_ascii=False) + "\n")
    return len(documents)
