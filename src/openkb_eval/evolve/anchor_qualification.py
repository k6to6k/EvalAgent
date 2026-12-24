"""Formal-eligibility checks for a shared-library anchor batch.

The formal entry may only execute against a historical batch whose *evidence
chain* is reproducible: metric value -> scoring evidence -> per-case scores ->
retrieval evidence -> same RUN -> same target / adapter / dataset versions and
corpus snapshot.  A batch name prefix or a non-zero evidence count is never
enough: the 2026-12-21 A-side demo seeded three ``FORMAL-*`` batches that carry
copied caliber templates but zero evidence, and they must not enter formal
execution, approval, benefit accounting or archive.

The module is read-only.  It opens the shared library with ``mode=ro`` and
never writes to it.  ``assess_formal_anchor`` returns a structured assessment
instead of raising so callers can expose precise diagnostic reasons.
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

#: Current formal FastGPT snapshot (2026-12-23, per evaluator reply
#: ``01_评测侧对接_回复_20261223.md`` L27/L49/L55).  The frozen 12-21 copy
#: ``c6390efdbf7851de`` remains in ``data/fastgpt_e2e/input_freeze.json`` and
#: in ``PERIOD_SNAPSHOTS`` for historical/trend replay only.
FASTGPT_CORPUS_FINGERPRINT = "ec7d57363c7795cb"
FASTGPT_QA_VERSION = "ed723a175597a21a"
FASTGPT_DATASETS = ("QA-D1", "QA-D2", "QA-D3")
FORMAL_SNAPSHOT_REQUIREMENTS: dict[str, dict[str, Any]] = {
    "fastgpt": {
        "corpus": FASTGPT_CORPUS_FINGERPRINT,
        "dataset_version": FASTGPT_QA_VERSION,
        "datasets": FASTGPT_DATASETS,
        "min_docs": 1618,
    },
}

#: A recall metric in these rule packages is expected to count the complete
#: selected cohort; excluded/partial samples are not a formal basis.
_FORMAL_RECORD_KINDS = frozenset({"formal"})
_LIGHT_STATUSES = frozenset({"green", "yellow", "red"})


@dataclass
class AnchorAssessment:
    run_code: str
    target_id: str | None = None
    adapter_code: str | None = None
    run_status: str | None = None
    kind: str = "unknown"  # real | constructed | unverified | unknown
    eligible: bool = False
    reasons: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)
    metrics: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: int = 0
    scoring_refs: int = 0
    retrieve_refs: int = 0
    total_cases: int = 0
    expected: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_code": self.run_code,
            "target_id": self.target_id,
            "adapter_code": self.adapter_code,
            "run_status": self.run_status,
            "kind": self.kind,
            "eligible": self.eligible,
            "reasons": list(self.reasons),
            "datasets": list(self.datasets),
            "metrics": list(self.metrics),
            "evidence_refs": self.evidence_refs,
            "scoring_refs": self.scoring_refs,
            "retrieve_refs": self.retrieve_refs,
            "total_cases": self.total_cases,
            "expected": dict(self.expected),
        }


def expected_snapshot_for(target_id: str) -> dict[str, Any]:
    """Return the frozen snapshot expectation for a formal target, if any."""
    return dict(FORMAL_SNAPSHOT_REQUIREMENTS.get(str(target_id), {}))


def _close(a: float, b: float, *, rel: float = 1e-9, abs_: float = 1e-6) -> bool:
    return math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_)


def _resolve_evidence(
    db: sqlite3.Connection, refs: Iterable[str], run_id: int,
) -> tuple[list[sqlite3.Row], list[str]]:
    rows: list[sqlite3.Row] = []
    problems: list[str] = []
    for ref in refs:
        row = db.execute("SELECT * FROM evidence WHERE evidence_code = ?", (ref,)).fetchone()
        if row is None:
            problems.append(f"证据引用不存在：{ref}")
            continue
        if int(row["related_run_id"] or -1) != run_id:
            problems.append(f"证据引用不属于当前锚点 RUN：{ref}")
            continue
        rows.append(row)
    return rows, problems


def _metric_scopes(caliber: Mapping[str, Any]) -> list[dict[str, Any]]:
    scopes = caliber.get("scopes")
    if not isinstance(scopes, list):
        return []
    return [item for item in scopes if isinstance(item, dict)]


def _mean(values: Iterable[float]) -> float:
    items = [float(item) for item in values]
    return sum(items) / len(items) if items else float("nan")


def _check_scoring(
    metric_code: str,
    scope: Mapping[str, Any],
    value: float,
    sample_size: int,
    score_rows: list[sqlite3.Row],
    db: sqlite3.Connection,
    run_id: int,
    reasons: list[str],
    metric_out: dict[str, Any],
) -> int:
    """Verify per-case scores against the stored metric value.

    Two persisted shapes exist in the shared v1.3 library:
    * FastGPT/T0/T2: a ``metric/scoring`` evidence payload with ``cases``;
    * Wiki live library: ``case_result`` rows plus a compact scoring marker.

    Returns the recomputed case count (0 when no valid scoring source exists).
    """
    cases_from_payload: list[dict[str, Any]] | None = None
    for row in score_rows:
        try:
            payload = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            reasons.append("评分证据 detail 不是有效 JSON")
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("cases") is not None:
            cases_from_payload = payload.get("cases")
            got_metric = payload.get("metric_id")
            if got_metric is not None and str(got_metric) != metric_code:
                reasons.append(f"评分证据 metric_id 不符：{got_metric} != {metric_code}")
            break

    if cases_from_payload is not None:
        if not isinstance(cases_from_payload, list) or not cases_from_payload:
            reasons.append("评分证据 cases 为空")
            return 0
        case_ids: list[str] = []
        values: list[float] = []
        hits = 0
        for case in cases_from_payload:
            if not isinstance(case, dict):
                reasons.append("评分证据 cases 元素不是对象")
                return 0
            case_id = str(case.get("case_id") or "").strip()
            if not case_id:
                reasons.append("评分证据存在缺 case_id 的题目")
                return 0
            try:
                score = float(case.get("value"))
            except (TypeError, ValueError):
                reasons.append(f"评分证据题目 {case_id} 缺少数值 value")
                return 0
            if not (0.0 <= score <= 1.0):
                reasons.append(f"评分证据题目 {case_id} value 超出 [0,1]")
                return 0
            case_ids.append(case_id)
            values.append(score)
            if score > 0:
                hits += 1
            gold = case.get("gold_count")
            hit = case.get("hit_count")
            if gold is not None and int(gold) <= 0:
                reasons.append(f"评分证据题目 {case_id} gold_count 非正")
                return 0
            if hit is not None and gold is not None and int(hit) > int(gold):
                reasons.append(f"评分证据题目 {case_id} hit_count 超过 gold_count")
                return 0
            k = case.get("k")
            if k is not None and int(k) <= 0:
                reasons.append(f"评分证据题目 {case_id} k 非正")
                return 0
        if len(set(case_ids)) != len(case_ids):
            reasons.append("评分证据 case_id 存在重复")
            return 0
        if len(cases_from_payload) != sample_size:
            reasons.append(
                f"评分证据题数 {len(cases_from_payload)} 与样本量 {sample_size} 不一致"
            )
            return 0
        recomputed = _mean(values)
        metric_out["recomputed_value"] = recomputed
        metric_out["recomputed_hits"] = hits
        metric_out["recomputed_cases"] = len(case_ids)
        metric_out["scoring_source"] = "evidence.cases"
        if not _close(recomputed, value):
            reasons.append(
                f"评分证据重算值 {recomputed:.12f} 与 run_metric.value {value:.12f} 不一致"
            )
        return len(case_ids)

    # Legacy compact scoring marker + normalized case_result table.
    try:
        rows = db.execute(
            "SELECT case_code, score, hit_count, gold_count, result FROM case_result "
            "WHERE run_id = ? AND metric_code = ?",
            (run_id, metric_code),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    if not rows:
        reasons.append("锚点批次缺少可重算的逐题评分记录（无 scoring.cases，也无 case_result）")
        return 0
    case_codes = [str(row["case_code"]) for row in rows]
    if len(set(case_codes)) != len(case_codes):
        reasons.append("case_result 存在重复 case_code")
        return 0
    if len(rows) != sample_size:
        reasons.append(f"case_result 题数 {len(rows)} 与样本量 {sample_size} 不一致")
        return 0
    values = []
    hits = 0
    for row in rows:
        try:
            score = float(row["score"])
        except (TypeError, ValueError):
            reasons.append(f"case_result {row['case_code']} 缺少数值 score")
            return 0
        if not (0.0 <= score <= 1.0):
            reasons.append(f"case_result {row['case_code']} score 超出 [0,1]")
            return 0
        values.append(score)
        if score > 0:
            hits += 1
        if row["gold_count"] is not None and int(row["gold_count"]) <= 0:
            reasons.append(f"case_result {row['case_code']} gold_count 非正")
            return 0
        if (
            row["hit_count"] is not None and row["gold_count"] is not None
            and int(row["hit_count"]) > int(row["gold_count"])
        ):
            reasons.append(f"case_result {row['case_code']} hit_count 超过 gold_count")
            return 0
    recomputed = _mean(values)
    metric_out["recomputed_value"] = recomputed
    metric_out["recomputed_hits"] = hits
    metric_out["recomputed_cases"] = len(rows)
    metric_out["scoring_source"] = "case_result"
    if not _close(recomputed, value):
        reasons.append(
            f"case_result 重算值 {recomputed:.12f} 与 run_metric.value {value:.12f} 不一致"
        )
    # Every per-case result must have a persisted probe call for the same run.
    try:
        calls = {
            str(row["case_code"])
            for row in db.execute(
                "SELECT case_code FROM probe_call WHERE run_id = ? AND probe = 'retrieve'",
                (run_id,),
            )
        }
    except sqlite3.Error:
        calls = set()
    missing_calls = sorted(set(case_codes) - calls)
    if missing_calls:
        reasons.append(f"case_result 有 {len(missing_calls)} 题缺少同 RUN 的 retrieve 调用记录")
    return len(rows)


def _looks_constructed(scopes: list[dict[str, Any]], reasons: list[str]) -> bool:
    """Evidence-poor batch: no evidence at all (the A demo-seed signature)."""
    total = 0
    for scope in scopes:
        for key in ("evidence_refs", "scoring_evidence_refs"):
            listed = scope.get(key)
            if isinstance(listed, list):
                total += len([ref for ref in listed if isinstance(ref, str) and ref.strip()])
    return total == 0


def assess_formal_anchor(
    shared_path: str | Path,
    run_code: str,
    *,
    target_id: str,
    adapter_code: str | None = None,
    rules_path: str | Path | None = None,
    expected: Mapping[str, Any] | None = None,
) -> AnchorAssessment:
    """Assess whether ``run_code`` may drive a formal run.

    Returns an :class:`AnchorAssessment`; never writes the shared DB.
    """
    run_code = str(run_code or "").strip()
    assessment = AnchorAssessment(run_code=run_code, target_id=target_id)
    shared = Path(shared_path)
    attempt_reasons: list[str] = []
    if not shared.is_file():
        assessment.kind = "unknown"
        assessment.reasons = [f"共享输入库不存在：{shared}"]
        return assessment
    try:
        db = sqlite3.connect(shared.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        assessment.kind = "unknown"
        assessment.reasons = [f"共享输入库无法只读打开：{type(exc).__name__}"]
        return assessment
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        anchor = db.execute(
            """
            SELECT r.id, r.run_code, r.status, r.operator, r.adapter_code_snapshot,
                   r.started_at, r.finished_at, a.adapter_code, s.system_code
            FROM run r
            JOIN adapter a ON a.id = r.adapter_id
            JOIN system s ON s.id = a.system_id
            WHERE r.run_code = ? AND r.adapter_code_snapshot = a.adapter_code
            """,
            (run_code,),
        ).fetchone()
        if anchor is None:
            assessment.kind = "unknown"
            assessment.reasons = ["共享库找不到该锚点批次，或适配器快照与目录不一致"]
            return assessment
        run_id = int(anchor["id"])
        assessment.target_id = str(anchor["system_code"] or "")
        assessment.adapter_code = str(anchor["adapter_code"] or "")
        assessment.run_status = str(anchor["status"] or "")
        expected = dict(expected or expected_snapshot_for(target_id))
        assessment.expected = expected

        if assessment.target_id != str(target_id):
            attempt_reasons.append(
                f"锚点目标不一致：锚点 {assessment.target_id} != 正式配置 {target_id}"
            )
        if adapter_code and assessment.adapter_code != str(adapter_code):
            attempt_reasons.append(
                f"锚点适配器不一致：锚点 {assessment.adapter_code} != 正式配置 {adapter_code}"
            )
        if anchor["operator"] in {"mock", "demo", "fixture", "offline"}:
            attempt_reasons.append("锚点为模拟/演示/离线操作者批次")
        if not anchor["started_at"] or not anchor["finished_at"]:
            attempt_reasons.append("锚点批次缺少开始或结束时间")

        rule_metrics: set[str] = set()
        if rules_path is not None:
            try:
                from openkb_eval.evolve.rules import load_ruleset

                ruleset = load_ruleset(Path(rules_path))
                for rule in ruleset.rules:
                    if rule.enabled:
                        rule_metrics.update(str(item) for item in rule.applies_to.metric_ids)
            except Exception as exc:  # noqa: BLE001 - a missing rules file is an explicit block
                attempt_reasons.append(f"规则集不可用，无法核验指标范围：{type(exc).__name__}")
        else:
            attempt_reasons.append("未提供规则集，无法核验锚点指标范围")

        metric_rows = db.execute(
            "SELECT * FROM run_metric WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        if not metric_rows:
            attempt_reasons.append("锚点批次没有任何指标记录")
            return _finish(assessment, attempt_reasons, [], [])

        dataset_codes: set[str] = set()
        all_scopes: list[dict[str, Any]] = []
        for row in metric_rows:
            metric_code = str(row["metric_code"])
            if rule_metrics and metric_code not in rule_metrics:
                continue
            try:
                caliber = json.loads(row["caliber_json"] or "{}")
            except (TypeError, ValueError):
                attempt_reasons.append(f"指标 {metric_code} caliber_json 不是有效 JSON")
                continue
            scopes = _metric_scopes(caliber)
            if not scopes:
                attempt_reasons.append(f"指标 {metric_code} 缺少 scope")
                continue
            all_scopes.extend(scopes)
            metric_out: dict[str, Any] = {
                "metric": metric_code,
                "stored_value": row["value"],
                "stored_sample_size": row["sample_size"],
                "status_light": row["status_light"],
                "target_value": row["target_value"],
            }
            metric_reasons: list[str] = []
            if row["sample_size"] is None or int(row["sample_size"]) <= 0:
                metric_reasons.append("run_metric.sample_size 非正")
            if row["value"] is None:
                metric_reasons.append("run_metric.value 为空")
            elif not (0.0 <= float(row["value"]) <= 1.0):
                metric_reasons.append("run_metric.value 超出 [0,1]")
            if str(row["status_light"] or "") not in _LIGHT_STATUSES:
                metric_reasons.append(f"run_metric.status_light 不能用于正式判断：{row['status_light']}")
            stated_total = int(row["sample_size"] or 0)
            value = float(row["value"] or 0.0)

            scope_reports: list[dict[str, Any]] = []
            for scope in scopes:
                scope_reasons: list[str] = []
                raw_datasets = scope.get("datasets")
                codes: list[str] = []
                if isinstance(raw_datasets, list):
                    for item in raw_datasets:
                        if isinstance(item, dict) and item.get("dataset_id"):
                            codes.append(str(item["dataset_id"]))
                        elif isinstance(item, str) and item.strip():
                            codes.append(item.strip())
                if not codes:
                    scope_reasons.append("scope 缺少数据集")
                dataset_codes.update(codes)

                # Provenance / versions / fingerprints.
                provenance = scope.get("provenance") if isinstance(scope.get("provenance"), Mapping) else {}
                versions = provenance.get("dataset_versions") or {}
                stamps = provenance.get("fingerprints") or {}
                for code in codes:
                    version = versions.get(code) if isinstance(versions, Mapping) else None
                    if not version or str(version).upper() in {"UNVERIFIED", "UNKNOWN", "NULL", "NONE", "N/A"}:
                        scope_reasons.append(f"数据集 {code} 缺少可核验版本")
                    fingerprint = stamps.get(code) if isinstance(stamps, Mapping) else None
                    if not isinstance(fingerprint, Mapping):
                        scope_reasons.append(f"数据集 {code} 缺少语料/题集指纹")
                        fingerprint = {}
                    corpus = str(fingerprint.get("corpus") or "")
                    dataset_fp = str(fingerprint.get("dataset") or "")
                    if not corpus or not dataset_fp:
                        scope_reasons.append(f"数据集 {code} 语料或题集指纹为空")
                    if expected:
                        if expected.get("corpus") and corpus != expected["corpus"]:
                            scope_reasons.append(
                                f"数据集 {code} 语料指纹 {corpus or '空'} != 正式快照 {expected['corpus']}"
                            )
                        if expected.get("dataset_version") and str(version or "") != expected["dataset_version"]:
                            scope_reasons.append(
                                f"数据集 {code} 题卷版本 {version or '空'} != 冻结版本 {expected['dataset_version']}"
                            )
                    # run_dataset version must agree with the scope statement.
                    rds = db.execute(
                        "SELECT DISTINCT dataset_version FROM run_dataset WHERE run_id = ? AND dataset_code = ?",
                        (run_id, code),
                    ).fetchall()
                    rd_versions = {str(item[0]) for item in rds if item[0]}
                    if rd_versions and str(version) not in rd_versions:
                        scope_reasons.append(
                            f"数据集 {code} 的 run_dataset 版本 {sorted(rd_versions)} 与 scope {version} 不一致"
                        )
                    elif not rd_versions:
                        scope_reasons.append(f"数据集 {code} 缺少 run_dataset 记录")

                # Sample / coverage consistency.
                sample = scope.get("sample") if isinstance(scope.get("sample"), Mapping) else {}
                valid = sample.get("valid_count")
                total = sample.get("total_count")
                excluded = sample.get("excluded_count")
                if valid is None or int(valid) != stated_total:
                    scope_reasons.append(f"valid_count {valid} 与 sample_size {stated_total} 不一致")
                if total is None or int(total) != int(valid or -1):
                    scope_reasons.append(f"total_count {total} 不等于有效样本数 {valid}")
                if excluded not in (None, 0):
                    scope_reasons.append(f"存在被排除样本：{excluded}")
                coverage = scope.get("coverage") if isinstance(scope.get("coverage"), Mapping) else {}
                if coverage.get("complete") is not True:
                    scope_reasons.append("coverage.complete 不为 true")
                for key in ("selected_count", "successful_probe_count", "counted_count"):
                    got = coverage.get(key)
                    if got is None or int(got) != stated_total:
                        scope_reasons.append(f"coverage.{key}={got} 与样本量 {stated_total} 不一致")

                # Record-kind / qualification flags.
                record_kind = str(scope.get("record_kind") or "")
                if record_kind not in _FORMAL_RECORD_KINDS:
                    scope_reasons.append(f"record_kind 不是 formal：{record_kind or '空'}")
                if str(scope.get("status") or "") not in _LIGHT_STATUSES:
                    scope_reasons.append(f"scope.status 不能用于正式判断：{scope.get('status')}")
                diagnostic_id = scope.get("diagnostic_id") or caliber.get("diagnostic_id")
                if diagnostic_id:
                    scope_reasons.append(f"锚点批次是诊断/复测来源：diagnostic_id={diagnostic_id}")
                qualification = scope.get("qualification") if isinstance(scope.get("qualification"), Mapping) else {}
                if qualification.get("reportable") is False:
                    scope_reasons.append("上游标记 reportable=false")
                presentation = scope.get("presentation") if isinstance(scope.get("presentation"), Mapping) else {}
                if presentation.get("eligible_by_sample_size") is False:
                    scope_reasons.append("上游标记样本量不满足出灯资格")
                material = str(provenance.get("material_origin") or "")
                if material.startswith("synthetic"):
                    scope_reasons.append(f"材料来源为合成：{material}")
                for key in ("probe_version", "scoring_version", "registry_version"):
                    if not provenance.get(key):
                        scope_reasons.append(f"缺少口径版本 {key}")

                # Evidence refs.
                ev_refs = [ref for ref in (scope.get("evidence_refs") or []) if isinstance(ref, str) and ref.strip()]
                sc_refs = [
                    ref for ref in (scope.get("scoring_evidence_refs") or [])
                    if isinstance(ref, str) and ref.strip()
                ]
                scope_reports.append({
                    "metric": metric_code,
                    "datasets": codes,
                    "evidence_refs": len(ev_refs),
                    "scoring_refs": len(sc_refs),
                })
                if not ev_refs:
                    scope_reasons.append("evidence_refs 为空，无法核验逐题证据")
                if not sc_refs:
                    scope_reasons.append("scoring_evidence_refs 为空，无法核验评分来源")
                if len(set(ev_refs)) != len(ev_refs):
                    scope_reasons.append("evidence_refs 存在重复引用")
                if len(set(sc_refs)) != len(sc_refs):
                    scope_reasons.append("scoring_evidence_refs 存在重复引用")

                ev_rows, ev_problems = _resolve_evidence(db, ev_refs, run_id)
                sc_rows, sc_problems = _resolve_evidence(db, sc_refs, run_id)
                scope_reasons.extend(ev_problems)
                scope_reasons.extend(sc_problems)

                # Retrieval evidence must exist for every counted case.
                retrieve_rows = [
                    row for row in ev_rows
                    if str(row["evidence_type"]) == "timing" and str(row["title"]) == "retrieve"
                ]
                if len(retrieve_rows) < stated_total:
                    scope_reasons.append(
                        f"同 RUN 检索证据 {len(retrieve_rows)} 条少于样本量 {stated_total}"
                    )
                for row in retrieve_rows:
                    try:
                        payload = json.loads(row["detail"] or "{}")
                    except (TypeError, ValueError):
                        scope_reasons.append("检索证据 detail 不是有效 JSON")
                        break
                    if not isinstance(payload, dict):
                        scope_reasons.append("检索证据 detail 不是对象")
                        break
                    response = payload.get("response")
                    if isinstance(response, dict):
                        chunks = response.get("chunks")
                        if not isinstance(chunks, list) or not chunks:
                            scope_reasons.append("检索证据缺少返回分块")
                            break
                    else:
                        # Wiki live evidence: probe_call_id + response_digest.
                        probe_call_id = payload.get("probe_call_id")
                        digest = payload.get("response_digest")
                        if probe_call_id is None or not digest:
                            scope_reasons.append("检索证据既无 chunks 也无 probe_call_id/response_digest")
                            break
                        pc = db.execute(
                            "SELECT run_id, probe, case_code FROM probe_call WHERE id = ?",
                            (int(probe_call_id),),
                        ).fetchone()
                        if pc is None or int(pc["run_id"]) != run_id or str(pc["probe"]) != "retrieve":
                            scope_reasons.append(f"检索证据引用的 probe_call {probe_call_id} 不属于当前 RUN")
                            break

                # Recompute score.
                cases = _check_scoring(
                    metric_code, scope, value, stated_total, sc_rows, db, run_id,
                    scope_reasons, metric_out,
                )
                if cases:
                    metric_out.setdefault("cases", cases)

                if scope_reasons:
                    metric_reasons.extend(scope_reasons)
                    metric_out.setdefault("scope_errors", []).append(len(scope_reasons))
                    for reason in scope_reasons[:12]:
                        metric_out.setdefault("scope_reason_samples", []).append(reason)

            # Persist one consolidated metric record.
            metric_out.setdefault("scope_count", len(scopes))
            metric_out["ok"] = not metric_reasons
            if metric_reasons:
                metric_out["reasons"] = list(dict.fromkeys(metric_reasons))[:16]
            assessment.metrics.append(metric_out)
            attempt_reasons.extend(f"{metric_code}: {item}" for item in metric_reasons)

        if not assessment.metrics and rule_metrics:
            attempt_reasons.append("锚点批次不含规则适用的指标（或缺失有效指标记录）")
        assessment.datasets = sorted(dataset_codes)

        if expected.get("datasets"):
            want = set(expected["datasets"])
            if set(assessment.datasets) != want:
                attempt_reasons.append(
                    f"锚点数据集范围 {sorted(assessment.datasets)} 与正式快照 {sorted(want)} 不一致"
                )
        # Anchor-level totals used by the UI/response.
        for scope in all_scopes:
            ev = scope.get("evidence_refs")
            sc = scope.get("scoring_evidence_refs")
            if isinstance(ev, list):
                assessment.evidence_refs += len([ref for ref in ev if isinstance(ref, str) and ref.strip()])
            if isinstance(sc, list):
                assessment.scoring_refs += len([ref for ref in sc if isinstance(ref, str) and ref.strip()])
        for metric in assessment.metrics:
            assessment.total_cases += int(metric.get("recomputed_cases") or 0)

        if _looks_constructed(all_scopes, []) or (
            assessment.evidence_refs == 0 and assessment.scoring_refs == 0
        ):
            assessment.kind = "constructed"
        elif attempt_reasons:
            assessment.kind = "unverified"
        else:
            assessment.kind = "real"
        return _finish(assessment, attempt_reasons, all_scopes, metric_rows)
    except sqlite3.Error as exc:
        assessment.kind = "unknown"
        assessment.reasons = [f"共享库读取失败：{type(exc).__name__}: {str(exc)[:160]}"]
        return assessment
    finally:
        db.close()


def _finish(
    assessment: AnchorAssessment,
    reasons: list[str],
    all_scopes: list[Mapping[str, Any]],
    metric_rows: list[sqlite3.Row],
) -> AnchorAssessment:
    assessment.reasons = list(dict.fromkeys(reason for reason in reasons if reason))
    assessment.eligible = (
        not assessment.reasons
        and assessment.kind == "real"
        and bool(assessment.metrics)
        and all(metric.get("ok") for metric in assessment.metrics)
    )
    if not assessment.eligible and assessment.kind == "real":
        assessment.kind = "unverified"
    if not assessment.eligible:
        # Constructed/unverified batches must never become eligible by accident.
        assessment.eligible = False
    return assessment
