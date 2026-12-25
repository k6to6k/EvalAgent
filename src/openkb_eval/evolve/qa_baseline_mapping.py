"""QA ↔ baseline evidence/corpus mapping guard (read-only).

A report-store batch can be perfectly formal/reportable while the configured
retest QA belongs to another target (the Wiki-220 vs FastGPT-gold case).  The
metadata qualification checks alone cannot see that mismatch: case ids and
dataset id can match while every gold document/chunk lives in a different
identifier space.

This module is deliberately independent of a particular target.  It reads the
frozen QA rows and the selected baseline batch's retrieve/audit evidence (no
writes, no network) and checks:

* QA rows are readable, non-empty and have unique case ids;
* every QA case is covered by a baseline retrieve evidence row;
* the gold document/chunk identifiers actually map to the baseline corpus /
  evidence identifier space (no empty mapping, no unknown identifier space);
* a returned gold chunk is owned by a gold document (no ownership violation).

It complements, not replaces, ``fastgpt_comparability`` and
``baseline_qualification``: snapshot fingerprints, target identity, versions,
scoring recomputation and sample-size gates stay in their existing layers.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA = "openkb-qa-baseline-mapping/v1"


def _load_qa(qa_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    problems: list[str] = []
    if not qa_path.is_file():
        return [], [f"QA_FILE_MISSING:{qa_path}"]
    rows: list[dict[str, Any]] = []
    try:
        lines = qa_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        return [], [f"QA_FILE_UNREADABLE:{type(exc).__name__}"]
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            problems.append(f"QA_ROW_INVALID_JSON:line {number}")
            continue
        if not isinstance(row, dict):
            problems.append(f"QA_ROW_NOT_OBJECT:line {number}")
            continue
        rows.append(row)
    if not rows:
        problems.append("QA_EMPTY")
    return rows, problems


def _gold(row: Mapping[str, Any], key: str) -> set[str]:
    value = row.get(key)
    if not isinstance(value, (list, tuple)):
        return set()
    return {str(item).strip() for item in value if str(item).strip()}


def _iter_payloads(store: Path, *, batch_id: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    problems: list[str] = []
    if not store.is_file():
        return [], [f"BASELINE_STORE_MISSING:{store}"]
    try:
        conn = sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return [], [f"BASELINE_STORE_UNREADABLE:{type(exc).__name__}"]
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        payloads: list[dict[str, Any]] = []
        if batch_id:
            # 精确到基线批次：eval_batches.payload.evidence 只含该批次的检索/审计证据，
            # 不会把其它批次（含历史 wiki 残留）的 case 混进比对。
            row = conn.execute(
                "SELECT payload FROM eval_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return [], [f"BASELINE_BATCH_MISSING:{batch_id}"]
            try:
                envelope = json.loads(row[0])
            except (TypeError, ValueError):
                return [], ["BASELINE_EVIDENCE_INVALID_JSON"]
            evidence = envelope.get("evidence") if isinstance(envelope, dict) else None
            if isinstance(evidence, list):
                return [e for e in evidence if isinstance(e, dict)], problems
            # 批次未内嵌 evidence（旧格式/单测）→ 回退到证据中心表。
        # 未指定批次或批次无内嵌 evidence 时回退到证据中心（历史兼容/单测路径）。
        if "eval_evidence" not in tables:
            return [], ["BASELINE_EVIDENCE_TABLE_MISSING"]
        for (raw,) in conn.execute("SELECT payload FROM eval_evidence"):
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                problems.append("BASELINE_EVIDENCE_INVALID_JSON")
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        return payloads, problems
    except sqlite3.Error as exc:
        return [], [f"BASELINE_STORE_UNREADABLE:{type(exc).__name__}"]
    finally:
        conn.close()


def assess_qa_baseline_mapping(
    qa_path: str | Path,
    baseline_store: str | Path,
    *,
    dataset_id: str = "",
    task_id: str = "",
    batch_id: str = "",
    require_gold: bool = True,
    require_evidence: bool = True,
) -> dict[str, Any]:
    """Return a structured mapping assessment (never raises on bad input)."""
    qa_file = Path(qa_path)
    store = Path(baseline_store)
    reasons: list[str] = []
    rows, qa_problems = _load_qa(qa_file)
    if dataset_id:
        # 复测配置通常指向合并题卷（LOCAL-2026-EXPANDED 751 题）；只取本数据集的题参与比对，
        # 不改原始 QA 文件、不改版本指纹（指纹仍按整卷 sha256 计算）。
        rows = [r for r in rows if str(r.get("dataset_id") or "").strip() == dataset_id]
    reasons.extend(qa_problems)
    checks: dict[str, bool] = {"qa_readable": not qa_problems}

    cases: dict[str, Mapping[str, Any]] = {}
    duplicate_cases: list[str] = []
    for row in rows:
        cid = str(row.get("case_id") or row.get("qid") or "").strip()
        if not cid:
            reasons.append("QA_CASE_ID_MISSING")
            continue
        if cid in cases:
            duplicate_cases.append(cid)
            continue
        cases[cid] = row
    if duplicate_cases:
        reasons.append(f"QA_CASE_ID_DUPLICATE:{len(duplicate_cases)}")
    if rows and not cases:
        reasons.append("QA_CASE_IDS_EMPTY")

    gold_docs: set[str] = set()
    gold_chunks: set[str] = set()
    empty_gold_cases: list[str] = []
    for cid, row in cases.items():
        docs = _gold(row, "gold_doc_ids")
        chunks = _gold(row, "gold_chunk_ids")
        gold_docs.update(docs)
        gold_chunks.update(chunks)
        answerable = row.get("answerable", True) is not False
        if answerable and not docs and not chunks:
            empty_gold_cases.append(cid)
    if empty_gold_cases and require_gold:
        reasons.append(f"QA_GOLD_IDS_MISSING:{len(empty_gold_cases)}")
    if require_gold and not gold_docs and not gold_chunks:
        reasons.append("QA_GOLD_COVERAGE_EMPTY")

    # A QA-only unit fixture (many provider tests use ``{"case_id":"c1"}``)
    # has nothing to map.  Retest scoring calls with require_gold=False and
    # skips the mapping guard rather than rejecting such fixtures; production
    # precheck uses require_gold=True and rejects empty gold coverage.
    if not gold_docs and not gold_chunks and not require_gold:
        result = {
            "schema": SCHEMA,
            "ok": True,
            "skipped": True,
            "reason": "QA has no gold identifiers; mapping guard skipped in non-precheck mode",
            "reasons": [],
            "checks": checks,
            "counts": {
                "qa_cases": len(cases), "empty_gold_cases": len(empty_gold_cases),
                "baseline_cases": 0, "baseline_docs": 0, "baseline_chunks": 0,
                "gold_docs": 0, "gold_chunks": 0,
                "mapped_gold_docs": 0, "mapped_gold_chunks": 0,
                "mapped_cases": 0, "unmapped_cases": len(cases),
            },
        }
        return result

    payloads, store_problems = _iter_payloads(store, batch_id=batch_id)
    if store_problems and "BASELINE_EVIDENCE_TABLE_MISSING" in store_problems and not require_evidence:
        # Legacy/unit baseline stores may contain only eval_batches.  Precheck
        # (require_evidence=True) still rejects them as empty coverage; a
        # retest-scoring caller may skip this guard for such synthetic stores,
        # while any store that does carry evidence is always checked.
        return {
            "schema": SCHEMA,
            "ok": True,
            "skipped": True,
            "reason": "baseline store has no eval_evidence table; evidence mapping guard skipped",
            "reasons": [],
            "checks": {**checks, "baseline_evidence_readable": False},
            "counts": {
                "qa_cases": len(cases), "empty_gold_cases": len(empty_gold_cases),
                "baseline_cases": 0, "baseline_docs": 0, "baseline_chunks": 0,
                "gold_docs": len(gold_docs), "gold_chunks": len(gold_chunks),
                "mapped_gold_docs": 0, "mapped_gold_chunks": 0,
                "mapped_cases": 0, "unmapped_cases": len(cases),
            },
            "dataset_id": dataset_id, "task_id": task_id, "batch_id": batch_id,
        }
    reasons.extend(store_problems)
    checks["baseline_evidence_readable"] = not store_problems

    evidence_cases: set[str] = set()
    evidence_docs: set[str] = set()
    evidence_chunks: set[str] = set()
    corpus_docs: set[str] = set()
    chunk_owner: dict[str, str] = {}
    retrieve_rows = 0
    audit_rows = 0
    for payload in payloads:
        probe = str(payload.get("probe") or "").strip().lower()
        payload_dataset = str(payload.get("dataset_id") or "").strip()
        if dataset_id and payload_dataset and payload_dataset != dataset_id:
            # An evidence row from another dataset is not allowed to rescue
            # this QA mapping; ignore it for the mapping universe.
            continue
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
        response = metadata.get("response") if isinstance(metadata, Mapping) else {}
        if not isinstance(response, Mapping):
            response = {}
        if probe == "retrieve":
            retrieve_rows += 1
            cid = str(payload.get("case_id") or "").strip()
            if cid:
                evidence_cases.add(cid)
            for chunk in response.get("chunks") or []:
                if not isinstance(chunk, Mapping):
                    continue
                doc_id = str(chunk.get("doc_id") or "").strip()
                chunk_id = str(chunk.get("chunk_id") or "").strip()
                if doc_id:
                    evidence_docs.add(doc_id)
                    if chunk_id:
                        chunk_owner.setdefault(chunk_id, doc_id)
                if chunk_id:
                    evidence_chunks.add(chunk_id)
        elif probe == "audit":
            audit_rows += 1
            corpus = response.get("corpus_stats")
            if isinstance(corpus, Mapping):
                for item in corpus.get("document_meta") or []:
                    if isinstance(item, Mapping) and item.get("doc_id"):
                        corpus_docs.add(str(item["doc_id"]))
                # Some audit adapters include an explicit chunk inventory;
                # accept it when present without requiring it.
                for key in ("chunk_meta", "chunks"):
                    for item in corpus.get(key) or []:
                        if isinstance(item, Mapping):
                            chunk_id = str(item.get("chunk_id") or item.get("id") or "").strip()
                            if chunk_id:
                                evidence_chunks.add(chunk_id)
                                doc_id = str(item.get("doc_id") or "").strip()
                                if doc_id:
                                    chunk_owner.setdefault(chunk_id, doc_id)
    # A baseline corpus can be represented by its audit snapshot (preferred)
    # or, when no audit page was stored, by the documents actually returned for
    # this batch.  Chunks are only known from retrieve evidence unless audit
    # supplied an inventory.
    universe_docs = corpus_docs or evidence_docs
    universe_chunks = evidence_chunks
    if not evidence_cases:
        reasons.append("BASELINE_RETRIEVE_EVIDENCE_MISSING")
    if not universe_docs:
        reasons.append("BASELINE_CORPUS_DOCS_EMPTY")
    if not universe_chunks:
        reasons.append("BASELINE_CORPUS_CHUNKS_EMPTY")

    qa_case_ids = set(cases)
    missing_cases = sorted(qa_case_ids - evidence_cases)
    extra_cases = sorted(evidence_cases - qa_case_ids)
    if missing_cases:
        reasons.append(f"QA_CASES_NOT_IN_BASELINE:{len(missing_cases)}")
    if extra_cases:
        reasons.append(f"BASELINE_CASES_NOT_IN_QA:{len(extra_cases)}")

    mapped_docs = gold_docs & universe_docs
    mapped_chunks = gold_chunks & universe_chunks
    mapped_cases = 0
    unmapped_case_ids: list[str] = []
    for cid, row in cases.items():
        docs = _gold(row, "gold_doc_ids")
        chunks = _gold(row, "gold_chunk_ids")
        if (docs & universe_docs) or (chunks & universe_chunks):
            mapped_cases += 1
        elif docs or chunks:
            unmapped_case_ids.append(cid)
    ownership_violations: list[dict[str, str]] = []
    for chunk_id in sorted(gold_chunks & universe_chunks):
        owner = chunk_owner.get(chunk_id)
        if owner and not any(owner in _gold(row, "gold_doc_ids") for row in cases.values()):
            ownership_violations.append({"chunk_id": chunk_id, "doc_id": owner})
    if gold_docs and not mapped_docs:
        reasons.append("QA_GOLD_DOCS_NOT_IN_BASELINE_CORPUS")
    if gold_chunks and not mapped_chunks:
        reasons.append("QA_GOLD_CHUNKS_NOT_IN_BASELINE_CORPUS")
    if (gold_docs or gold_chunks) and not mapped_cases:
        reasons.append("QA_GOLD_MAPPING_EMPTY")
    if ownership_violations:
        reasons.append(f"QA_GOLD_CHUNK_OWNERSHIP_VIOLATION:{len(ownership_violations)}")

    result = {
        "schema": SCHEMA,
        "ok": not reasons,
        "skipped": False,
        "reasons": list(dict.fromkeys(reasons)),
        "checks": {
            **checks,
            "case_coverage": not missing_cases and bool(evidence_cases),
            "gold_mapping": bool(mapped_docs or mapped_chunks),
            "chunk_ownership": not ownership_violations,
        },
        "counts": {
            "qa_cases": len(cases),
            "qa_case_ids": len(qa_case_ids),
            "empty_gold_cases": len(empty_gold_cases),
            "baseline_cases": len(evidence_cases),
            "baseline_retrieve_rows": retrieve_rows,
            "baseline_audit_rows": audit_rows,
            "baseline_docs": len(evidence_docs),
            "baseline_chunks": len(evidence_chunks),
            "corpus_docs": len(corpus_docs),
            "gold_docs": len(gold_docs),
            "gold_chunks": len(gold_chunks),
            "mapped_gold_docs": len(mapped_docs),
            "mapped_gold_chunks": len(mapped_chunks),
            "mapped_cases": mapped_cases,
            "unmapped_cases": len(unmapped_case_ids),
            "unmapped_case_samples": unmapped_case_ids[:5],
            "missing_qa_cases": missing_cases[:5],
            "ownership_violations": ownership_violations[:5],
            "mapping_basis": "audit_corpus_docs" if corpus_docs else "retrieve_evidence_docs",
        },
        "dataset_id": dataset_id,
        "task_id": task_id,
        "batch_id": batch_id,
    }
    return result


__all__ = ["SCHEMA", "assess_qa_baseline_mapping"]
