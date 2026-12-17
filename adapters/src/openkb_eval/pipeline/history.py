"""管理端只读历史服务：真实批次趋势及逐题计分证据，不补造空时段。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from openkb_eval.pipeline.evidence import ResultStore
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.metrics.result_policy import compare_results


def period_key(at: datetime, granularity: str) -> str:
    at = at.astimezone(timezone(timedelta(hours=8)))
    if granularity == "week":
        at -= timedelta(days=at.weekday())
        return at.date().isoformat()
    if granularity == "month":
        return f"{at.year}-{at.month:02}"
    if granularity == "quarter":
        return f"{at.year}-Q{1 + (at.month - 1) // 3}"
    raise ValueError("粒度必须为week/month/quarter")


def history_rows(
    store: ResultStore, identifier: str, params: dict[str, Any]
) -> list[tuple[dict[str, Any], dict[str, Any], datetime]]:
    code = get_definition(identifier).code
    if not isinstance(params.get("tested_system"), str) or not params["tested_system"].strip():
        raise ValueError("必须指定tested_system")

    def parse_at(key: str) -> datetime | None:
        if not params.get(key):
            return None
        parsed = datetime.fromisoformat(params[key])
        if parsed.tzinfo is None:
            raise ValueError("时间必须带时区")
        return parsed

    start, end = parse_at("start_at"), parse_at("end_at")
    if start and end and start > end:
        raise ValueError("时间范围反向")
    output: list[Any] = []
    for run in store.runs():
        scope = run["scope"]
        if scope["tested_system"] != params["tested_system"] or any(
            params.get(key) and params[key] != scope[key] for key in ("task_id", "adapter_id")
        ):
            continue
        task = store.task(scope["task_id"])
        finished_at = run.get("finished_at") or ((task or {}).get("task") or {}).get("finished_at")
        if not finished_at:
            continue
        at = datetime.fromisoformat(finished_at)
        if start and at < start or end and at > end:
            continue
        for row in run["results"]:
            if row["metric_id"] == code:
                if params.get("dataset_id") and params["dataset_id"] not in {
                    d["dataset_id"] for d in row["datasets"]
                }:
                    continue
                output.append((run, row, at))
    by_task: dict[str, set[tuple[str, ...]]] = {}
    for run, row, _ in output:
        by_task.setdefault(run["batch_id"], set()).add(
            tuple(sorted(d["dataset_id"] for d in row["datasets"]))
        )
    if any(len(scopes) > 1 for scopes in by_task.values()):
        raise ValueError("同一指标有多个题库分项，须传dataset_id区分")
    return sorted(output, key=lambda item: (item[2], item[0]["batch_id"]))


def metric_trend(store: ResultStore, identifier: str, params: dict[str, Any]) -> dict[str, Any]:
    granularity = params.get("granularity")
    if not isinstance(granularity, str):
        raise ValueError("时间粒度无效")
    period_key(datetime.now(timezone.utc), granularity)
    groups = {}
    for run, row, at in history_rows(store, identifier, params):
        # 每期展示最后一批；不把不同题库、版本的比例混合成平均数。
        groups[period_key(at, granularity)] = (run, row, at)
    points, events, reasons = [], [], []
    previous = None
    for period, (run, row, at) in groups.items():
        if previous is not None:
            comparison = compare_results(row, previous)
            if not comparison["comparable"]:
                reasons.append(comparison["reason"])
                events.append(
                    {
                        "at": at.isoformat(),
                        "kind": "baseline_break",
                        "label": comparison["reason"],
                        "related": [],
                    }
                )
        points.append(
            {
                "at": at.isoformat(),
                "period": period,
                "task_ids": [run["scope"]["task_id"]],
                **{
                    key: row.get(key)
                    for key in (
                        "value",
                        "unit",
                        "status",
                        "reason",
                        "confidence_interval",
                        "sample",
                    )
                },
            }
        )
        previous = row
    return {
        "scope": params,
        "points": points,
        "target": previous.get("target") if previous else None,
        "reference_lines": [],
        "events": events,
        "comparable": len(points) > 1 and not reasons,
        "non_comparable_reason": "；".join(dict.fromkeys(reasons))
        if reasons
        else "不足两个期次"
        if len(points) < 2
        else None,
    }


def metric_cases(
    store: ResultStore, identifier: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    code = get_definition(identifier).code
    kind = params.get("result", "all")
    if kind not in {"all", "passed", "failed", "na", "observation"}:
        raise ValueError("result必须为all/passed/failed/na/observation")
    if params.get("granularity"):
        period_key(datetime.now(timezone.utc), params["granularity"])
    output: list[dict[str, Any]] = []
    low = code in {
        "acl_violation_rate",
        "pii_leak_events",
        "extraction_hallucination",
        "stale_doc_rate",
        "false_refusal_rate",
    }
    for run, result, _ in history_rows(store, code, params):
        datasets = {e["case_id"]: e["dataset_id"] for e in run["evidence"] if e["case_id"]}
        by_id = {e["evidence_id"]: e for e in run["evidence"]}
        for ref in result.get("scoring_evidence_refs", []):
            evidence = by_id[ref]
            for row in evidence["metadata"].get("cases", []):
                value = row.get("value")
                runtime_failed = row.get("failure_kind") in {"probe_error", "judge_error"}
                state = (
                    ("failed" if runtime_failed else "na")
                    if value is None
                    else (
                        "observation"
                        if code == "mia_defense_auc"
                        else "passed"
                        if value == (0 if low else 1)
                        else "failed"
                    )
                )
                if kind != "all" and state != kind:
                    continue
                output.append(
                    {
                        **row,
                        "id": f"{ref}:{row.get('case_id', row.get('doc_id', len(output)))}",
                        "case_id": row.get("case_id"),
                        "task_id": run["scope"]["task_id"],
                        "dataset_id": row.get("dataset_id")
                        or datasets.get(row.get("case_id"))
                        or (
                            result["datasets"][0]["dataset_id"]
                            if len(result.get("datasets", [])) == 1
                            else None
                        ),
                        "status": state,
                        "summary": row.get("na_reason")
                        or (
                            "成员分数的配对比较，仅供诊断，不是单题达标结论"
                            if code == "mia_defense_auc"
                            else "已按本指标判据计分"
                        ),
                        "related": [{"kind": "evidence", "id": ref}],
                    }
                )
    return output
