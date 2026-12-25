"""核验随 bhtbk 交付的公开基线与 QA-D1。题目和标注只在执行端读取。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any


def _rows(path: Path, digest: str, expected: int, key: str) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"{path.name} 与 manifest 的 SHA-256 不符")
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    ids = {x[key] for x in rows}
    if not expected or len(rows) != expected or len(ids) != expected or not all(ids):
        raise ValueError(f"{path.name} 数量或唯一标识不符")
    return rows


def verify_public_d1(benchmark: Path, dataset: Path) -> dict[str, Any]:
    """按原始字节核验两份 manifest，并逐题核对问题、文档和等级。只返回元数据。"""
    manifest = json.loads((benchmark / "manifest.json").read_bytes())
    qa = json.loads((dataset / "manifest.json").read_bytes())
    if (manifest["name"], manifest["version"], qa["name"]) != ("pub-zh-wiki-v1", "1.0.0", "QA-D1"):
        raise ValueError("公开基准或题库标识不匹配")
    hashes = manifest["sha256"]
    corpus = _rows(benchmark / "corpus.jsonl", hashes["corpus.jsonl"], manifest["doc_count"], "doc_id")
    queries = _rows(benchmark / "queries.jsonl", hashes["queries.jsonl"], manifest["query_count"], "query_id")
    qrels = _rows(benchmark / "qrels.jsonl", hashes["qrels.jsonl"], manifest["qrel_count"], "query_id")
    cases = _rows(dataset / "cases.jsonl", qa["sha256"], qa["n_cases"], "case_id")
    documents = {doc["doc_id"] for doc in corpus if doc["text"].strip()}
    labels = {row["query_id"]: (row["doc_id"], row["grade"]) for row in qrels}
    if set(labels) != {q["query_id"] for q in queries} or any(
        doc not in documents or type(grade) is not int or grade not in (2, 3)
        for doc, grade in labels.values()
    ):
        raise ValueError("公开题目未完整绑定到语料和相关性标注")
    expected = Counter((q["question"], *labels[q["query_id"]]) for q in queries)
    for case in cases:
        if case["dataset_id"] != "QA-D1" or case["evaluation_k"] != 5 or len(case["gold_doc_ids"]) != 1:
            raise ValueError("QA-D1 题目与公开基准口径不一致")
        doc = case["gold_doc_ids"][0]
        if set(case["relevance_grades"]) != {doc}:
            raise ValueError("QA-D1 文档与分级标注不一致")
        expected[(case["question"], doc, case["relevance_grades"][doc])] -= 1
    if any(expected.values()):
        raise ValueError("QA-D1 与公开问题、相关文档或标注不一致")
    return {
        "benchmark": manifest["name"], "version": manifest["version"], "license": manifest["license"],
        "sha256": {key: hashes[key] for key in ("corpus.jsonl", "queries.jsonl", "qrels.jsonl")},
        "documents": len(documents), "matched": len(cases),
        "catalog_item": {
            "dataset_id": "QA-D1", "name": "pub-zh-wiki-v1 / QA-D1",
            "version": "sha256:" + qa["sha256"], "case_count": len(cases),
            "track": "PUBLIC", "version_locked": True, "group": "retrieval_qa",
            "case_schema_ref": "local:pub-zh-wiki-v1:QA-D1", "case_schema_provisioned": False,
            "case_schema_fields": [],
            "sampling_constraints": {
                "strategies": ["all"], "max_sample_size": len(cases), "require_role": "operator",
            },
            "access_boundary": {"gold_visible_to": ["operator"], "raw_sample_channel": "execution-chain-only"},
        },
    }
