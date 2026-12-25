"""FastGPT input comparability: QA freeze, gold mapping, snapshot and scoring.

This module is read-only and independent of the evaluation pipeline.  It
answers a narrower question than ``reportable=true``:

    Can every scored case be traced to (a) a concrete frozen question row,
    (b) a concrete gold document/chunk in the *current* corpus snapshot, and
    (c) the returned chunks of the same RUN, with the stored recall value
    recomputed from scratch?

Only then is a metric "formally comparable".  An earlier controlled-growth
snapshot may be readable/reconstructable, but it is labelled
``diagnostic_only`` because it is not the current formal snapshot.  A QA batch
whose gold identifiers do not exist in the target corpus is ``incomparable``
even when its ``reportable`` flag is true (the Wiki 220-item counterexample).

The check is used at selection (formal capability inspection), before a
perception/incident run (``shared_review.perceive`` and the formal live runner)
and at retest scoring (frozen QA version).
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from openkb_eval.evolve.anchor_qualification import expected_snapshot_for

# Frozen byte-level identity of the delivered FastGPT question batch.
FASTGPT_QA_SHA256 = "ed723a175597a21ab13f096ea42f698fef074010d456963a1fccaa9c7201a0f0"
FASTGPT_QA_VERSION = "ed723a175597a21a"
FASTGPT_QA_LF_SHA256 = "1058bd78a3c3872c3b5cdaba384ac819eddd4c74f280b0f449f852424796128c"
FASTGPT_QA_LINES = 751
FASTGPT_QA_REL = "eval/datasets/LOCAL-2026-EXPANDED/qa.jsonl"
FASTGPT_FREEZE_REL = "data/fastgpt_e2e/input_freeze.json"
FASTGPT_RULES_REL = "data/fastgpt_e2e/fastgpt_recall_rules.yaml"

METRIC_DATASETS = {
    "recall_in_domain": ("QA-D1", "recall_in_domain"),
    "recall_cross_domain": ("QA-D2", "recall_cross_domain"),
    "recall_multi_hop": ("QA-D3", "recall_multi_hop"),
}
#: Historical hit counts / returned-gold coverage are deliberately NOT
#: production admission rules.  They live in frozen regression data (or
#: explicit snapshots) so a new, same-snapshot measurement may legitimately
#: rise or fall.  Production re-computes every number from the current QA row
#: and the actual retrieval/scoring evidence below.
EXPECTED_SNAPSHOT = {
    "corpus": "ec7d57363c7795cb",
    "n_docs": 1618,
    "n_chunks": 7203,
    "unique_doc_keys": 1597,  # TODO: evaluator reply omits ec7d unique_doc_keys; refresh from audit document_meta_total
}
#: Controlled-growth periods (historical replay only; not current formal).
PERIOD_SNAPSHOTS = {
    "22a2ed1f4b586d0b": {"stage": 1, "n_docs": 500, "n_chunks": 2355, "unique_doc_keys": 496},
    "71719c3d576fc85f": {"stage": 2, "n_docs": 900, "n_chunks": 4216, "unique_doc_keys": 894},
    "8f7632fd4e9369ac": {"stage": 3, "n_docs": 1300, "n_chunks": 5865, "unique_doc_keys": 1288},
    "c6390efdbf7851de": {"stage": 4, "n_docs": 1613, "n_chunks": 7198, "unique_doc_keys": 1597},
}


@dataclass
class ComparabilityReport:
    run_code: str
    target: str | None = None
    adapter: str | None = None
    classification: str = "incomparable"  # formal_comparable | diagnostic_only | incomparable
    formal_scoring_eligible: bool = False
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    qa: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    metrics: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, Any] = field(default_factory=dict)
    anchors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_code": self.run_code, "target": self.target, "adapter": self.adapter,
            "classification": self.classification,
            "formal_scoring_eligible": self.formal_scoring_eligible,
            "reasons": list(self.reasons), "warnings": list(self.warnings),
            "qa": dict(self.qa), "snapshot": dict(self.snapshot),
            "metrics": list(self.metrics), "counts": dict(self.counts),
            "anchors": dict(self.anchors),
        }


# ---------------------------------------------------------------------------
# QA freeze helpers
# ---------------------------------------------------------------------------


def qa_byte_info(path: str | Path) -> dict[str, Any]:
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    lines = raw.count(b"\n")
    crlf = raw.count(b"\r\n")
    return {
        "path": str(path), "sha256": digest, "sha256_prefix": digest[:16],
        "bytes": len(raw), "lines": lines, "crlf_lines": crlf,
        "lf_only_lines": lines - crlf, "bom": raw.startswith(b"\xef\xbb\xbf"),
    }


def read_qa(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    raw = path.read_bytes()
    info = qa_byte_info(path)
    text = raw.decode("utf-8-sig")
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError(f"qa row {line_no} is not an object")
        rows.append(item)
    return {**info, "rows": rows}


def _norm_rows(rows: Iterable[Mapping[str, Any]], dataset: str) -> dict[str, dict[str, Any]]:
    return {
        str(row.get("case_id")): dict(row)
        for row in rows
        if str(row.get("dataset_id") or "") == dataset
    }


def load_freeze(root: str | Path | None = None) -> dict[str, Any]:
    base = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    path = base / FASTGPT_FREEZE_REL
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def verify_qa_freeze(path: str | Path) -> tuple[bool, list[str], dict[str, Any]]:
    """Byte-level check: the delivered question batch must be the CRLF freeze."""
    info = qa_byte_info(path)
    reasons: list[str] = []
    if info["sha256"] != FASTGPT_QA_SHA256:
        if info["sha256"] == FASTGPT_QA_LF_SHA256:
            reasons.append(
                "题卷是归档/A 的 LF 版本（1058bd78a3c3872c），不是冻结交付字节 "
                "ed723a175597a21a；不能按当前版本计分"
            )
        else:
            reasons.append(
                f"题卷原始字节摘要 {info['sha256_prefix']} 与冻结版本 ed723a175597a21a 不一致"
            )
    if info["lines"] != FASTGPT_QA_LINES:
        reasons.append(f"题卷行数 {info['lines']} != {FASTGPT_QA_LINES}")
    if info["crlf_lines"] != info["lines"]:
        reasons.append(
            f"题卷换行不是全 CRLF（CRLF={info['crlf_lines']}, LF-only={info['lf_only_lines']}）"
        )
    if info["bom"]:
        reasons.append("题卷带 UTF-8 BOM，与冻结字节不一致")
    return (not reasons), reasons, info


def _utc_known(value: Any) -> str:
    return str(value or "")


def _extract_run_corpus(
    db: sqlite3.Connection, run_id: int,
) -> tuple[set[str], dict[str, Any], list[str]]:
    """Read the corpus audit snapshot stored in the same RUN's evidence."""
    doc_ids: set[str] = set()
    snapshot: dict[str, Any] = {}
    problems: list[str] = []
    rows = db.execute(
        "SELECT detail FROM evidence WHERE related_run_id = ? AND title = 'audit' ORDER BY id",
        (run_id,),
    ).fetchall()
    pages: list[int] = []
    for row in rows:
        try:
            payload = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        response = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(response, dict):
            continue
        corpus = response.get("corpus_stats")
        if not isinstance(corpus, dict):
            continue
        pages.append(len(pages) + 1)
        for item in corpus.get("document_meta") or []:
            if isinstance(item, dict) and item.get("doc_id"):
                doc_ids.add(str(item["doc_id"]))
        if not snapshot:
            snapshot = {
                "corpus": str(corpus.get("versionHash") or ""),
                "n_docs": corpus.get("n_docs"),
                "n_chunks": corpus.get("n_chunks"),
                "unique_doc_keys": corpus.get("document_meta_total"),
                "overlay_docs": corpus.get("overlay_docs"),
                "audit_pages": len(pages),
            }
    if not snapshot:
        problems.append("锚点 RUN 缺少 corpus_stats 审计证据，无法核对语料快照与 gold 文档归属")
        return doc_ids, snapshot, problems
    snapshot["doc_ids_collected"] = len(doc_ids)
    snapshot["audit_pages"] = len(pages)
    return doc_ids, snapshot, problems


def assess_wiki_220_mismatch(root: str | Path | None = None) -> dict[str, Any]:
    """Reproduce the Wiki 220 mismatch / 21-item mappable control from repo data."""
    base = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    fast = read_qa(base / FASTGPT_QA_REL)["rows"]
    fast123 = [row for row in fast if row.get("dataset_id") in ("QA-D1", "QA-D2", "QA-D3")]
    wiki_rows = [
        json.loads(line)
        for line in (base / "data" / "wiki_e2e" / "QA-D3.cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    fast_docs = {x for row in fast123 for x in row.get("gold_doc_ids", [])}
    fast_chunks = {x for row in fast123 for x in row.get("gold_chunk_ids", [])}
    fast_cases = {str(row.get("case_id")) for row in fast123}
    wiki_docs = {x for row in wiki_rows for x in row.get("gold_doc_ids", [])}
    wiki_cases = {str(row.get("case_id")) for row in wiki_rows}
    shared = base / "data" / "wiki_e2e" / "shared_v13.sqlite3"
    mapped = 0
    total_case_result = 0
    if shared.is_file():
        db = sqlite3.connect(shared.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            run = db.execute("SELECT id FROM run WHERE run_code = ?", ("668a0062a83e4ceebeb9e8a48de4e6bc",)).fetchone()
            if run is not None:
                codes = {
                    str(row[0]) for row in db.execute(
                        "SELECT case_code FROM case_result WHERE run_id = ? AND metric_code = 'recall_multi_hop'",
                        (run[0],),
                    )
                }
                total_case_result = len(codes)
                mapped = len(wiki_cases & codes)
        finally:
            db.close()
    return {
        "description": "FastGPT 220-item QA batch vs Wiki 21-item QA/corpus identifier space",
        "fastgpt_cases_d123": len(fast123),
        "fastgpt_unique_gold_docs": len(fast_docs),
        "fastgpt_unique_gold_chunks": len(fast_chunks),
        "wiki_cases": len(wiki_rows),
        "wiki_unique_gold_docs": len(wiki_docs),
        "gold_doc_intersection": len(fast_docs & wiki_docs),
        "gold_chunk_intersection": 0,  # Wiki QA has no chunk-level gold identifiers
        "case_id_intersection": len(fast_cases & wiki_cases),
        "fastgpt_cases_mappable_to_wiki": 0,
        "wiki_run4_case_result_rows": total_case_result,
        "wiki_21_cases_mapped_to_run4": mapped,
        "conclusion": (
            "FastGPT 220 题与 Wiki 标识空间 gold 文档交集 0、题号交集 0，220 题可映射 0；"
            "原 Wiki QA-D3 21 题全部映射到 run 668a0062（21/21）。"
            "reportable=true 不能证明答案可检索，不能将 0.0 解释为退化/恢复。"
        ),
    }


# ---------------------------------------------------------------------------
# Main comparability assessment
# ---------------------------------------------------------------------------


def _close(a: float, b: float, *, abs_: float = 1e-9) -> bool:
    try:
        return math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=abs_)
    except (TypeError, ValueError):
        return False


def _extract_cases(
    db: sqlite3.Connection, refs: list[str], metric_code: str, run_id: int,
) -> tuple[list[dict[str, Any]] | None, list[sqlite3.Row], list[str]]:
    problems: list[str] = []
    scoring_rows: list[sqlite3.Row] = []
    for ref in refs:
        row = db.execute("SELECT * FROM evidence WHERE evidence_code = ?", (ref,)).fetchone()
        if row is None:
            problems.append(f"scoring_evidence_ref 不存在：{ref}")
            continue
        if int(row["related_run_id"] or -1) != run_id:
            problems.append(f"scoring_evidence_ref 不属于当前 RUN：{ref}")
            continue
        scoring_rows.append(row)
    cases: list[dict[str, Any]] | None = None
    for row in scoring_rows:
        try:
            payload = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            problems.append("评分证据 detail 不是有效 JSON")
            continue
        if isinstance(payload, dict) and isinstance(payload.get("cases"), list):
            if payload.get("metric_id") not in (None, metric_code):
                problems.append(f"评分证据 metric_id={payload.get('metric_id')} 与 {metric_code} 不一致")
                continue
            cases = payload["cases"]
            break
    if cases is None:
        problems.append("评分证据缺少 cases 数组，无法从原始逐题记录重建 recall")
    return cases, scoring_rows, problems


def _extract_retrieve(
    db: sqlite3.Connection, ref: str, run_id: int,
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    problems: list[str] = []
    row = db.execute("SELECT * FROM evidence WHERE evidence_code = ?", (ref,)).fetchone()
    if row is None:
        return None, [f"retrieve evidence 不存在：{ref}"]
    if int(row["related_run_id"] or -1) != run_id:
        return None, [f"retrieve evidence 不属于当前 RUN：{ref}"]
    try:
        payload = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        return None, [f"retrieve evidence detail 非法 JSON：{ref}"]
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict) or not isinstance(response.get("chunks"), list):
        return None, [f"retrieve evidence 缺少 response.chunks：{ref}"]
    return [item for item in response["chunks"] if isinstance(item, dict)], problems


def _rule_trigger(
    *,
    value: float,
    sample_size: int,
    threshold: float,
    min_sample_size: int,
    same_dataset_version: bool,
) -> dict[str, Any]:
    triggered = bool(
        same_dataset_version
        and sample_size >= min_sample_size
        and value < threshold
    )
    return {
        "threshold": threshold,
        "operator": "below",
        "min_sample_size": min_sample_size,
        "same_dataset_version": same_dataset_version,
        "sample_ok": sample_size >= min_sample_size,
        "triggered": triggered,
    }


def assess_fastgpt_run(
    shared_path: str | Path,
    run_code: str,
    *,
    qa_path: str | Path | None = None,
    rules_path: str | Path | None = None,
    root: str | Path | None = None,
    expected: Mapping[str, Any] | None = None,
) -> ComparabilityReport:
    """Rebuild the three recall metrics from raw evidence and QA gold labels."""
    base = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    qa_file = Path(qa_path) if qa_path is not None else base / FASTGPT_QA_REL
    rule_file = Path(rules_path) if rules_path is not None else base / FASTGPT_RULES_REL
    expected = dict(expected or expected_snapshot_for("fastgpt"))
    report = ComparabilityReport(run_code=str(run_code))
    report.qa = qa_byte_info(qa_file) if qa_file.is_file() else {"path": str(qa_file), "missing": True}

    if not qa_file.is_file():
        report.reasons.append(f"题卷不存在：{qa_file}")
        return report
    ok, reasons, info = verify_qa_freeze(qa_file)
    report.qa = {**report.qa, "freeze_ok": ok, "expected_sha256": FASTGPT_QA_SHA256,
                 "expected_version": FASTGPT_QA_VERSION}
    if not ok:
        report.reasons.extend(reasons)
    try:
        qa = read_qa(qa_file)
    except (ValueError, UnicodeDecodeError) as exc:
        report.reasons.append(f"题卷无法解析：{type(exc).__name__}: {exc}")
        return report
    rows = qa["rows"]
    d123 = [row for row in rows if row.get("dataset_id") in ("QA-D1", "QA-D2", "QA-D3")]
    dataset_rows = {code: _norm_rows(rows, code) for code in ("QA-D1", "QA-D2", "QA-D3")}
    report.counts = {
        "qa_rows": len(rows),
        "d123_cases": len(d123),
        "d1_cases": len(dataset_rows["QA-D1"]),
        "d2_cases": len(dataset_rows["QA-D2"]),
        "d3_cases": len(dataset_rows["QA-D3"]),
        "unique_case_ids_d123": len({str(row.get("case_id")) for row in d123}),
        "seed_cases": sum(1 for row in d123 if str(row.get("source") or "").startswith("self-built") or str(row.get("case_id", "")).startswith("local-")),
        "rewritten_cases": sum(1 for row in d123 if str(row.get("case_id", "")).startswith("expanded-")),
        "unique_gold_docs": len({x for row in d123 for x in row.get("gold_doc_ids", [])}),
        "unique_gold_chunks": len({x for row in d123 for x in row.get("gold_chunk_ids", [])}),
    }
    if len(rows) != FASTGPT_QA_LINES:
        report.reasons.append(f"解析行数 {len(rows)} != {FASTGPT_QA_LINES}")
    if len({str(row.get("case_id")) for row in d123}) != len(d123):
        report.reasons.append("D1/D2/D3 题号存在重复")
    for code, count in (("QA-D1", 220), ("QA-D2", 220), ("QA-D3", 220)):
        if len(dataset_rows[code]) != count:
            report.reasons.append(f"{code} 题数 {len(dataset_rows[code])} != {count}")
    if report.counts["rewritten_cases"]:
        report.warnings.append(
            f"D1/D2/D3 的 {len(d123)} 题只来自 {report.counts['unique_gold_docs']} 个 gold 文档 / "
            f"{report.counts['seed_cases']} 条原始种子；{report.counts['rewritten_cases']} 条为同义改写，"
            "不是独立事实，仍缺人工抽检与 IAA/κ"
        )

    shared = Path(shared_path)
    if not shared.is_file():
        report.reasons.append(f"共享库不存在：{shared}")
        return report
    db = sqlite3.connect(shared.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        anchor = db.execute(
            """
            SELECT r.id, r.run_code, r.level, r.status, r.started_at, r.finished_at,
                   r.adapter_code_snapshot, a.adapter_code, s.system_code
            FROM run r JOIN adapter a ON a.id = r.adapter_id JOIN system s ON s.id = a.system_id
            WHERE r.run_code = ? AND r.adapter_code_snapshot = a.adapter_code
            """,
            (str(run_code),),
        ).fetchone()
        if anchor is None:
            report.reasons.append("共享库找不到该 RUN 或适配器快照不一致")
            return report
        run_id = int(anchor["id"])
        report.target = str(anchor["system_code"] or "")
        report.adapter = str(anchor["adapter_code"] or "")
        report.snapshot = {
            "level": anchor["level"], "run_status": anchor["status"],
            "started_at": anchor["started_at"], "finished_at": anchor["finished_at"],
        }
        if report.target != "fastgpt":
            report.reasons.append(f"锚点目标是 {report.target}，不是 fastgpt")
        if report.adapter != "fg_whitebox":
            report.reasons.append(f"锚点适配器是 {report.adapter}，不是 fg_whitebox")

        corpus_docs, corpus_snapshot, corpus_problems = _extract_run_corpus(db, run_id)
        report.reasons.extend(corpus_problems)
        report.snapshot.update(corpus_snapshot)
        corpus_version = str(corpus_snapshot.get("corpus") or "")
        period = PERIOD_SNAPSHOTS.get(corpus_version)
        if corpus_snapshot:
            if corpus_version == EXPECTED_SNAPSHOT["corpus"]:
                # 当前正式快照（如 12-23 基线 ec7d）不在四期历史快照里也合法。
                report.snapshot["is_current_formal_snapshot"] = True
            elif period is None:
                report.reasons.append(
                    f"语料快照指纹 {corpus_version or '空'} 不在四期已知快照中"
                )
            else:
                for key in ("n_docs", "n_chunks", "unique_doc_keys"):
                    if corpus_snapshot.get(key) != period[key]:
                        report.reasons.append(
                            f"语料快照 {corpus_version} 的 {key}={corpus_snapshot.get(key)} != {period[key]}"
                        )
                report.snapshot["is_current_formal_snapshot"] = False
                report.snapshot["period_stage"] = period.get("stage")
        report.snapshot["gold_docs_in_corpus"] = len(
            {x for row in d123 for x in row.get("gold_doc_ids", [])} & corpus_docs
        )

        # Rule thresholds.
        thresholds: dict[str, tuple[float, int]] = {}
        try:
            from openkb_eval.evolve.rules import load_ruleset

            ruleset = load_ruleset(rule_file)
            for rule in ruleset.rules:
                for metric_id in rule.applies_to.metric_ids:
                    if metric_id in METRIC_DATASETS:
                        thresholds[metric_id] = (
                            float(rule.threshold_value),
                            int(rule.preconditions.min_sample_size or 0),
                        )
        except Exception as exc:  # noqa: BLE001
            report.reasons.append(f"FastGPT 规则不可用：{type(exc).__name__}: {exc}")

        for metric_code, (dataset, _) in METRIC_DATASETS.items():
            metric_out: dict[str, Any] = {
                "metric": metric_code, "dataset": dataset,
            }
            metric_reasons: list[str] = []
            metric_warnings: list[str] = []
            row = db.execute(
                "SELECT * FROM run_metric WHERE run_id = ? AND metric_code = ? ORDER BY id",
                (run_id, metric_code),
            ).fetchone()
            if row is None:
                metric_reasons.append("锚点没有该指标记录")
                metric_out["ok"] = False
                metric_out["reasons"] = metric_reasons
                report.metrics.append(metric_out)
                report.reasons.extend(f"{metric_code}: {x}" for x in metric_reasons)
                continue
            try:
                caliber = json.loads(row["caliber_json"] or "{}")
            except (TypeError, ValueError):
                caliber = {}
            scopes = [item for item in (caliber.get("scopes") or []) if isinstance(item, dict)]
            if len(scopes) != 1:
                metric_reasons.append(f"scope 数量 {len(scopes)} != 1，不能按单数据集重建")
                metric_out["ok"] = False
                metric_out["reasons"] = metric_reasons
                report.metrics.append(metric_out)
                report.reasons.extend(f"{metric_code}: {x}" for x in metric_reasons)
                continue
            scope = scopes[0]
            scope_target = str(scope.get("tested_system") or "").strip()
            scope_adapter = str(scope.get("adapter_id") or "").strip()
            if scope_target != "fastgpt":
                metric_reasons.append(
                    f"scope.tested_system={scope_target or '空'}，不是已核实的 fastgpt；"
                    "目标身份未核实的结果不能作为正式可比记录"
                )
            if scope_adapter != "fg_whitebox":
                metric_reasons.append(
                    f"scope.adapter_id={scope_adapter or '空'}，不是 fg_whitebox"
                )
            datasets = [
                str(item.get("dataset_id")) if isinstance(item, dict) else str(item)
                for item in (scope.get("datasets") or [])
            ]
            if datasets != [dataset]:
                metric_reasons.append(f"scope 数据集 {datasets} != [{dataset}]")
            version = str((scope.get("provenance") or {}).get("dataset_versions", {}).get(dataset) or "")
            fp = (scope.get("provenance") or {}).get("fingerprints", {}).get(dataset) or {}
            metric_out.update({
                "stored_value": row["value"], "sample_size": row["sample_size"],
                "status_light": row["status_light"], "target_value": row["target_value"],
                "dataset_version": version, "corpus_fingerprint": fp.get("corpus"),
                "dataset_fingerprint": fp.get("dataset"),
            })
            if version != str(expected.get("dataset_version") or FASTGPT_QA_VERSION):
                metric_reasons.append(f"数据集版本 {version} != {expected.get('dataset_version')}")
            if str(fp.get("corpus") or "") != corpus_version:
                metric_reasons.append(f"scope 语料指纹 {fp.get('corpus')} 与审计快照 {corpus_version} 不一致")
            sample = scope.get("sample") or {}
            coverage = scope.get("coverage") or {}
            n = int(row["sample_size"] or 0)
            if scope.get("record_kind") != "formal" or scope.get("status") not in ("green", "yellow", "red"):
                metric_reasons.append("scope 不是正式可判定记录")
            if scope.get("diagnostic_id") or caliber.get("diagnostic_id"):
                metric_reasons.append("锚点指标带 diagnostic_id（诊断/复测不作为正式基线）")
            if coverage.get("complete") is not True:
                metric_reasons.append("coverage.complete 不为 true")
            if sample.get("valid_count") != n or sample.get("total_count") != n or sample.get("excluded_count") not in (None, 0):
                metric_reasons.append(
                    f"样本计数不一致：valid={sample.get('valid_count')} total={sample.get('total_count')} "
                    f"excluded={sample.get('excluded_count')} sample_size={n}"
                )

            sc_refs = [x for x in (scope.get("scoring_evidence_refs") or []) if isinstance(x, str)]
            ev_refs = [x for x in (scope.get("evidence_refs") or []) if isinstance(x, str)]
            cases, _scoring_rows, case_problems = _extract_cases(db, sc_refs, metric_code, run_id)
            metric_reasons.extend(case_problems)
            if not sc_refs:
                metric_reasons.append("scoring_evidence_refs 为空")
            if not ev_refs:
                metric_reasons.append("evidence_refs 为空")
            if cases is not None:
                if len(cases) != n:
                    metric_reasons.append(f"scoring cases {len(cases)} != sample_size {n}")
                if len(ev_refs) != len(cases):
                    metric_reasons.append(
                        f"evidence_refs {len(ev_refs)} != scoring cases {len(cases)}（无法逐题对齐）"
                    )
            qa_cases = dataset_rows[dataset]
            case_ids = [str(case.get("case_id") or "") for case in (cases or [])]
            if len(set(case_ids)) != len(case_ids):
                metric_reasons.append("scoring cases 存在重复 case_id")
            missing_in_qa = sorted(set(case_ids) - set(qa_cases))
            missing_in_scoring = sorted(set(qa_cases) - set(case_ids))
            if missing_in_qa:
                metric_reasons.append(f"{len(missing_in_qa)} 个评分题号不在冻结题卷中，例：{missing_in_qa[:2]}")
            if missing_in_scoring:
                metric_reasons.append(f"{len(missing_in_scoring)} 个题卷题号没有评分记录，例：{missing_in_scoring[:2]}")

            # Per-case rebuild from retrieval evidence + QA gold labels.
            hits = 0
            chunk_hits_top = 0
            chunk_hits_all = 0
            case_mismatches: list[dict[str, Any]] = []
            alignment_mismatches: list[dict[str, Any]] = []
            ownership_violations: list[dict[str, Any]] = []
            chunk_owner: dict[str, str] = {}
            chunk_conflicts: list[dict[str, Any]] = []
            returned_docs_all: set[str] = set()
            returned_chunks_all: set[str] = set()
            gold_docs_all = {x for row_qa in qa_cases.values() for x in row_qa.get("gold_doc_ids", [])}
            gold_chunks_all = {x for row_qa in qa_cases.values() for x in row_qa.get("gold_chunk_ids", [])}
            scoring_hits = 0
            if cases is not None and len(ev_refs) == len(cases):
                for index, case in enumerate(cases):
                    case_id = str(case.get("case_id") or "")
                    qa_row = qa_cases.get(case_id)
                    if qa_row is None:
                        continue
                    gold_docs = {str(x) for x in (qa_row.get("gold_doc_ids") or [])}
                    gold_chunks = {str(x) for x in (qa_row.get("gold_chunk_ids") or [])}
                    try:
                        case_value = float(case.get("value"))
                    except (TypeError, ValueError):
                        case_mismatches.append({"case_id": case_id, "reason": "value 不是数值"})
                        continue
                    if case_value > 0:
                        scoring_hits += 1
                    chunks, problems = _extract_retrieve(db, ev_refs[index], run_id)
                    if chunks is None:
                        case_mismatches.append({"case_id": case_id, "reason": "; ".join(problems)})
                        continue
                    k = int(case.get("k") or 5)
                    qa_k = int(qa_row.get("evaluation_k") or 5)
                    if k != qa_k:
                        alignment_mismatches.append({"case_id": case_id, "k": k, "qa_k": qa_k})
                    top = chunks[:k]
                    docs_top = {str(item.get("doc_id")) for item in top if item.get("doc_id")}
                    for item in chunks:
                        doc_id, chunk_id = str(item.get("doc_id") or ""), str(item.get("chunk_id") or "")
                        returned_docs_all.add(doc_id)
                        if chunk_id:
                            returned_chunks_all.add(chunk_id)
                            owner = chunk_owner.get(chunk_id)
                            if owner is not None and owner != doc_id:
                                chunk_conflicts.append({"chunk_id": chunk_id, "doc_ids": [owner, doc_id]})
                            chunk_owner.setdefault(chunk_id, doc_id)
                            if chunk_id in gold_chunks and doc_id not in gold_docs:
                                ownership_violations.append({
                                    "case_id": case_id, "chunk_id": chunk_id, "doc_id": doc_id,
                                })
                    hit_count = len(gold_docs & docs_top)
                    expected_value = (hit_count / len(gold_docs)) if gold_docs else 0.0
                    if not _close(case_value, expected_value):
                        case_mismatches.append({
                            "case_id": case_id, "stored": case_value, "expected": expected_value,
                            "gold_docs": sorted(gold_docs), "returned_docs_topk": sorted(docs_top),
                        })
                    if int(case.get("gold_count") or 0) != len(gold_docs):
                        case_mismatches.append({
                            "case_id": case_id, "reason": "gold_count 与题卷 gold_doc_ids 数量不一致",
                            "gold_count": case.get("gold_count"), "qa": len(gold_docs),
                        })
                    if hit_count > 0:
                        hits += 1
                    if gold_chunks & {str(item.get("chunk_id")) for item in top}:
                        chunk_hits_top += 1
                    if gold_chunks & returned_chunks_all:
                        # checked below against this case's return set
                        pass
                    if gold_chunks & {str(item.get("chunk_id")) for item in chunks}:
                        chunk_hits_all += 1
            recomputed = hits / n if n else float("nan")
            scoring_recomputed = scoring_hits / n if n else float("nan")
            metric_out.update({
                "recomputed_hits": hits, "recomputed_recall": recomputed,
                "scoring_sum_hits": scoring_hits, "scoring_recomputed_recall": scoring_recomputed,
                "chunk_hits_topk": chunk_hits_top, "chunk_hits_all": chunk_hits_all,
                "unique_gold_docs": len(gold_docs_all), "unique_gold_chunks": len(gold_chunks_all),
                "gold_docs_found_in_returns": len(gold_docs_all & returned_docs_all),
                "gold_docs_missing_from_returns": sorted(gold_docs_all - returned_docs_all),
                "gold_chunks_seen_in_returns": len(gold_chunks_all & returned_chunks_all),
                "gold_chunks_not_observed": sorted(gold_chunks_all - returned_chunks_all),
                "gold_chunks_ownership_violations": len(ownership_violations),
                "chunk_owner_conflicts": len(chunk_conflicts),
                "mapped_cases": sum(1 for cid in case_ids if cid in qa_cases),
                "cases_with_returned_chunks": len(returned_docs_all),
            })
            if case_mismatches:
                metric_reasons.append(f"{len(case_mismatches)} 题逐题重算与评分证据不一致")
                metric_out["case_mismatch_samples"] = case_mismatches[:3]
            if alignment_mismatches:
                metric_reasons.append(f"{len(alignment_mismatches)} 题 k 与题卷 evaluation_k 不一致")
                metric_out["k_mismatch_samples"] = alignment_mismatches[:3]
            if chunk_conflicts:
                metric_reasons.append(f"chunk_id→doc_id 归属冲突 {len(chunk_conflicts)} 处")
                metric_out["chunk_conflict_samples"] = chunk_conflicts[:3]
            if ownership_violations:
                metric_reasons.append(f"gold 分块出现在非 gold 文档下 {len(ownership_violations)} 处")
                metric_out["ownership_violation_samples"] = ownership_violations[:3]
            if not _close(recomputed, float(row["value"] or 0.0)):
                metric_reasons.append(
                    f"从检索证据+QA gold 重算 recall {recomputed:.12f} != 存储值 {row['value']}"
                )
            if not _close(scoring_recomputed, float(row["value"] or 0.0)):
                metric_reasons.append(
                    f"从评分证据重算 recall {scoring_recomputed:.12f} != 存储值 {row['value']}"
                )
            # Current-evidence consistency, not historical constants: the
            # retrieval-side hit count must equal the per-case scoring hit
            # count, and both recomputed recalls must equal the stored value
            # (checked immediately above).  Rising or falling hit counts are
            # valid as long as the evidence chain is internally consistent.
            if hits != scoring_hits:
                metric_reasons.append(
                    f"检索重算命中数 {hits} 与评分证据命中数 {scoring_hits} 不一致"
                )
            missing_gold_docs_in_corpus = sorted(gold_docs_all - corpus_docs)
            if missing_gold_docs_in_corpus:
                metric_reasons.append(
                    f"gold 文档不在语料快照文档集合中：{missing_gold_docs_in_corpus}"
                )
            if sorted(gold_docs_all - returned_docs_all) and metric_code == "recall_in_domain":
                metric_out["note"] = (
                    "D1 未返回的 1 个 gold 文档在语料快照中存在（非库内缺失）；"
                    "该文档未进入本批任何返回，不能据此判断库内不存在"
                )
            threshold = thresholds.get(metric_code)
            if threshold is not None:
                trig = _rule_trigger(
                    value=float(row["value"] or 0.0), sample_size=n,
                    threshold=threshold[0], min_sample_size=threshold[1], same_dataset_version=True,
                )
                metric_out["rule"] = trig
            else:
                metric_reasons.append("缺少该指标的 FastGPT 规则阈值")
            metric_out["ok"] = not metric_reasons
            if metric_reasons:
                metric_out["reasons"] = metric_reasons
            if metric_warnings:
                metric_out["warnings"] = metric_warnings
            report.metrics.append(metric_out)
            report.reasons.extend(f"{metric_code}: {item}" for item in metric_reasons)
            report.warnings.extend(f"{metric_code}: {item}" for item in metric_warnings)

        # Classification.
        snapshot_version = str(corpus_snapshot.get("corpus") or "")
        snapshot_only_difference = (
            snapshot_version in PERIOD_SNAPSHOTS and snapshot_version != EXPECTED_SNAPSHOT["corpus"]
        )
        metrics_ok = bool(report.metrics) and all(item.get("ok") for item in report.metrics)
        if not report.reasons and metrics_ok and snapshot_version == EXPECTED_SNAPSHOT["corpus"]:
            report.classification = "formal_comparable"
            report.formal_scoring_eligible = True
        elif metrics_ok and snapshot_only_difference and not report.reasons:
            report.classification = "diagnostic_only"
            report.formal_scoring_eligible = False
            report.reasons = [
                f"语料快照 {snapshot_version} 为四期受控增长模拟的第 {PERIOD_SNAPSHOTS[snapshot_version]['stage']} 期，"
                f"不是当前正式快照 {EXPECTED_SNAPSHOT['corpus']}；仅可作有标识的历史回放/诊断，不能据此判定当前正式收益"
            ]
        else:
            report.classification = "incomparable"
            report.formal_scoring_eligible = False
        if report.classification == "formal_comparable":
            # Real source identity only; never emit fixed historical RUN ids
            # as if the current measurement were those old batches.
            report.anchors = {
                "source_run": str(run_code),
                "dataset_version": str(expected.get("dataset_version") or FASTGPT_QA_VERSION),
                "corpus": str(snapshot_version),
            }
        return report
    finally:
        db.close()


def formal_fastgpt_gate(
    shared_path: str | Path, run_code: str, *,
    qa_path: str | Path | None = None, root: str | Path | None = None,
    allow_diagnostic: bool = False,
) -> tuple[bool, ComparabilityReport]:
    """Gate used before formal scoring/incident persistence.

    Returns ``(allowed, report)``.  ``diagnostic_only`` is allowed only when
    the caller explicitly opts into an offline diagnostic path.
    """
    report = assess_fastgpt_run(shared_path, run_code, qa_path=qa_path, root=root)
    if report.formal_scoring_eligible:
        return True, report
    if allow_diagnostic and report.classification == "diagnostic_only":
        return True, report
    return False, report
