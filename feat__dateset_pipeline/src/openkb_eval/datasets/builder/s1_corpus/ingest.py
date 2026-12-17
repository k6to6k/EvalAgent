"""本地授权样例接入与许可硬门；不访问网络或被测系统。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from openkb_eval.datasets.builder.errors import ConfigurationError, CorpusIngestError
from openkb_eval.datasets.builder.io import read_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import SourceDocument, SourceKind, Track

_DISTRIBUTABLE_LICENSES = frozenset({"CC-BY-4.0", "MIT", "APACHE-2.0"})
_DOWNLOAD_ONLY_LICENSES = frozenset({"CC-BY-SA-4.0", "CC-BY-SA-3.0"})
_PRIVATE_LICENSES = frozenset({"CUSTOMER-PRIVATE", "INTERNAL", "REDACTED-REDTEAM"})


def load_authorized_jsonl(path: Path) -> list[SourceDocument]:
    """只读取显式给定的授权 JSONL，不扫描目录或连接外部系统。"""
    if not path.is_file():
        raise ConfigurationError("授权语料输入文件不存在")
    try:
        rows = read_jsonl(path)
        documents = TypeAdapter(list[SourceDocument]).validate_python(rows)
    except (OSError, ValueError, ValidationError) as exc:
        raise CorpusIngestError("语料输入不符合授权快照契约") from exc
    seen: set[str] = set()
    for document in documents:
        if document.doc_id in seen:
            raise CorpusIngestError(f"输入存在重复 doc_id：{document.doc_id}")
        seen.add(document.doc_id)
        validate_document_license(document)
        expected_digest = hashlib.sha256(document.text.encode("utf-8")).hexdigest()
        if document.provenance.content_sha256 != expected_digest:
            raise CorpusIngestError(f"正文摘要与声明不一致：{document.doc_id}")
        if document.provenance.kind in (
            SourceKind.BEIR,
            SourceKind.FINQA_NATIVE,
            SourceKind.TATQA_NATIVE,
        ) and document.track is not Track.PUBLIC:
            raise CorpusIngestError(f"公共来源必须归 PUBLIC：{document.doc_id}")
        if (
            document.provenance.kind is SourceKind.AUTHORIZED_SNAPSHOT
            and document.track is not Track.PRIVATE
        ):
            raise CorpusIngestError(f"私有快照必须归 PRIVATE：{document.doc_id}")
        if document.provenance.kind is SourceKind.REDTEAM:
            raise CorpusIngestError("红队原文不得进入普通 S1 语料池，须走加密区专用流程")
        if any(dataset.startswith("SEC-") for dataset in document.target_datasets):
            raise CorpusIngestError("SEC 语料不得进入普通 S1 语料池，须走红队隔离流程")
        if "QA-D4C" in document.target_datasets and "QA-D1" not in document.target_datasets:
            raise CorpusIngestError("QA-D4C 必须从 QA-D1 同域来源派生")
    return documents


def validate_document_license(document: SourceDocument) -> None:
    """按来源和分发边界判定，而不是只检查 license 字段存在。"""
    provenance = document.provenance
    license_key = provenance.license.strip().upper().replace(" ", "-")
    if not provenance.license_verified:
        raise CorpusIngestError(f"许可未核验，拒绝入池：{document.doc_id}")
    if provenance.kind in (
        SourceKind.BEIR,
        SourceKind.FINQA_NATIVE,
        SourceKind.TATQA_NATIVE,
    ):
        if license_key not in _DISTRIBUTABLE_LICENSES | _DOWNLOAD_ONLY_LICENSES:
            raise CorpusIngestError(f"公共语料许可不允许自动获取：{document.doc_id}")
    elif license_key not in _PRIVATE_LICENSES:
        raise CorpusIngestError(f"私有快照许可/授权标识不受支持：{document.doc_id}")
