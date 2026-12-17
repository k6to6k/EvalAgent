"""通用 Markdown/纯文本语料 → S1 SourceDocument 适配器（域配置驱动）。

保险适配器（insurance_adapter）的一次推广：五域入池（企业管理/工业制造/医院/IT/教育/出行/电商）
各自重复实现了"读取 → 清洗 → 指纹 → doc_id → provenance"链条；本模块把公共逻辑固化，
域差异（源 URL 前缀、domain、授权依据、文档扩展名）收敛为 DomainProfile 配置。

不改动 insurance_adapter 的既有行为（保险域 doc_id 历史口径保持不变，见 B-2026-11-25_r1 补件二）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.insurance_adapter import (
    _clean_text,
    _stable_doc_id,
)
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

SCENARIO = "same_domain"
TARGET_DATASETS = ["QA-D1", "QA-D3", "QA-D5"]


@dataclass(frozen=True)
class DomainProfile:
    """一个语料域的接入配置；新增域只需加一条配置，不再复制适配器。"""

    domain: str
    source_url_prefix: str
    authorization_ref: str
    extensions: tuple[str, ...] = (".md",)
    source_dataset_prefix: str = "company"
    lang: str = "zh"


def default_profiles() -> dict[str, DomainProfile]:
    """现行八个已入池域的配置（2026-11-21 语料池总账口径）。"""
    return {
        "enterprise_mgmt": DomainProfile(
            domain="enterprise_mgmt",
            source_url_prefix="company://corpus/enterprise_mgmt/",
            authorization_ref="著作权法第五条（法定不适用）+ 国家机关公开发布",
        ),
        "manufacturing": DomainProfile(
            domain="manufacturing",
            source_url_prefix="company://corpus/manufacturing/",
            authorization_ref="著作权法第五条（法定不适用）+ 国家机关公开发布",
        ),
        "healthcare": DomainProfile(
            domain="healthcare",
            source_url_prefix="company://corpus/healthcare/",
            authorization_ref="著作权法第五条第一项（行政性质文件）",
            extensions=(".txt",),
        ),
        "it": DomainProfile(
            domain="it",
            source_url_prefix="company://corpus/it/",
            authorization_ref="开源许可（Apache-2.0/CC-BY 系，逐篇登记）；PRIVATE 内部出题",
        ),
        "education": DomainProfile(
            domain="education",
            source_url_prefix="company://corpus/education/",
            authorization_ref="著作权法第五条；统计类按第五条第二项收窄",
        ),
        "mobility": DomainProfile(
            domain="mobility",
            source_url_prefix="company://corpus/mobility/",
            authorization_ref="著作权法第五条第一项（行政性质文件）",
        ),
        "ecommerce": DomainProfile(
            domain="ecommerce",
            source_url_prefix="company://corpus/ecommerce/",
            authorization_ref="著作权法第五条第一项（行政性质文件）",
        ),
    }


def convert_domain(
    root: Path,
    profile: DomainProfile,
    *,
    snapshot_at: datetime,
) -> tuple[list[SourceDocument], list[ClassificationResult]]:
    """把目录内指定扩展名的 A 类语料转换为 S1 SourceDocument。

    分类沿用 insurance_classifier（敏感/质量规则通用）；仅 A 类进入转换，
    B/C 类以 ClassificationResult 返回，由调用方登记处理。
    """
    results = classify_corpus(root)
    documents: list[SourceDocument] = []
    for result in results:
        if result.category != "A":
            continue
        raw = result.path.read_text(encoding="utf-8", errors="replace")
        cleaned = _clean_text(raw)
        content_sha256 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        doc_id = _stable_doc_id(f"{profile.domain}/{result.relative_path}", content_sha256)
        documents.append(
            SourceDocument(
                doc_id=doc_id,
                text=cleaned,
                domain=profile.domain,
                lang=profile.lang,
                track=Track.PRIVATE,
                scenario=SCENARIO,
                target_datasets=list(TARGET_DATASETS),
                entity_list=[],
                provenance=SourceProvenance(
                    kind=SourceKind.AUTHORIZED_SNAPSHOT,
                    source_url=f"{profile.source_url_prefix}{result.relative_path}",
                    license="INTERNAL",
                    license_verified=True,
                    snapshot_at=snapshot_at,
                    authorization_ref=profile.authorization_ref,
                    classification="internal",
                    content_sha256=content_sha256,
                    source_dataset=f"{profile.source_dataset_prefix}-{profile.domain}",
                    native_id=result.relative_path,
                ),
            )
        )
    return documents, results


def write_authorized_jsonl(documents: list[SourceDocument], dest_path: Path) -> int:
    """按行写入 S1 授权 JSONL，返回写入数量（与 insurance_adapter 同约定）。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("w", encoding="utf-8") as handle:
        for document in documents:
            handle.write(json.dumps(document.model_dump(mode="json"), ensure_ascii=False) + "\n")
    return len(documents)
