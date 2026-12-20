"""只读运行档案，生成可追溯、不可覆盖的报告快照。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from openkb_eval.core.registry import default_registry
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.metrics.result_policy import compare_results
from openkb_eval.report.agent_inputs import FIELDS, sync
from openkb_eval.report.inputs import collect, performance
from openkb_eval.report.narrative import facts, summarize, supported

Row = dict[str, Any]
ZONE = timezone(timedelta(hours=8))
TITLES = {
    "R1": "CI 门禁报告",
    "R2": "周报",
    "R3": "月报",
    "R4": "季度报",
    "R5": "异常归因报告",
    "R6": "对外汇报包",
}
TERMS = {
    "recall_in_domain": "域内知识命中准确度",
    "recall_cross_domain": "知识覆盖准确度（新领域）",
    "recall_multi_hop": "复杂问题推理覆盖率",
    "faithfulness": "回答可信度",
    "refusal_accuracy": "边界诚实度",
    "self_solve_rate": "自助解决率",
}
WEEKLY = [*list(TERMS)[:3], "recall_summary", "refusal_accuracy", "faithfulness"]
SUMMARY = [
    "id",
    "type",
    "title",
    "tested_system",
    "adapter_id",
    "period_start",
    "period_end",
    "generated_at",
    "status",
    "summary",
    "source_task_ids",
    "source_run_ids",
    "related",
]


def instant(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("时间必须含时区")
    return t.astimezone(ZONE)


def window(at: datetime, kind: str) -> tuple[datetime, datetime]:
    day = at.astimezone(ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    if kind in ("R2", "R5"):
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=7)
    step = 3 if kind == "R4" else 1
    start = day.replace(day=1, month=(day.month - 1) // step * step + 1)
    n = start.month - 1 + step
    return start, start.replace(year=start.year + n // 12, month=n % 12 + 1)


def encode(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, allow_nan=False)


def archive(store: Any, doc: Row) -> Row:
    key = hashlib.sha256(encode(doc).encode()).hexdigest()
    rid = doc["type"] + "-" + key[:24]
    doc = dict(doc, id=rid, generated_at=datetime.now(ZONE).isoformat(), snapshot_hash=key)
    with store.connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO report_snapshots VALUES (?,?,?)",
            (rid, doc["generated_at"], encode(doc)),
        )
    if getattr(store, "shared_db", None):
        from openkb_eval.db.shared import publish_report

        publish_report(store.shared_db, store, rid)
    return read(store, rid)


def read(store: Any, rid: str) -> Row:
    with store.connect() as db:
        row = db.execute("SELECT payload FROM report_snapshots WHERE id=?", (rid,)).fetchone()
    if not row:
        raise LookupError("报告不存在")
    return attach_run_refs(store, dict(json.loads(row[0])))


def _collect_batch_ids(value: Any, found: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "batch_id" and isinstance(item, str):
                found.add(item)
            elif key in {"input_batches"} or key.endswith("_batch_ids"):
                if isinstance(item, list):
                    found.update(str(x) for x in item if x)
            else:
                _collect_batch_ids(item, found)
    elif isinstance(value, list):
        for item in value:
            _collect_batch_ids(item, found)


def attach_run_refs(store: Any, doc: Row) -> Row:
    """给报告补上可读的 RUN 来源；原始批次 ID 仍保留在 JSON 里供审计。

    旧报告没有保存 RUN 关系，因此读取时按批次映射补；这个字段不写回快照。
    """
    lookup = getattr(store, "batch_run_ids", None)
    if not callable(lookup):
        return doc
    found: set[str] = set()
    _collect_batch_ids(doc, found)
    mapping = lookup(found)
    if not mapping:
        return doc
    doc["batch_run_ids"] = mapping
    source = [
        mapping[batch_id]
        for batch_id in (doc.get("source_batch_ids") or [])
        if batch_id in mapping
    ]
    doc["source_run_ids"] = list(dict.fromkeys(source))
    return doc


def reports(store: Any, params: Row) -> list[Row]:
    kind = params.get("type")
    if kind is not None and kind not in TITLES:
        raise ValueError("未知报告类型")
    lo, hi = (instant(params[k]) if k in params else None for k in ("start_at", "end_at"))
    if lo and hi and lo > hi:
        raise ValueError("时间范围反向")
    with store.connect() as db:
        items = [
            json.loads(r[0])
            for r in db.execute("SELECT payload FROM report_snapshots ORDER BY created DESC,id")
        ]
    return [
        attach_run_refs(store, d)
        for d in items
        if (not kind or d["type"] == kind)
        and (not params.get("tested_system") or d["tested_system"] == params["tested_system"])
        and (not lo or instant(d["generated_at"]) >= lo)
        and (not hi or instant(d["generated_at"]) <= hi)
    ]


def brief(doc: Row) -> Row:
    return {k: doc.get(k) for k in SUMMARY}


def dimension(code: str) -> str:
    entry = get_definition(code).entrypoint
    if entry.startswith("business."):
        return "business"
    if entry.startswith(("security.", "mia.")) or code == "acl_violation_rate":
        return "security"
    return "quality"


def scope(run: Row) -> tuple[Any, ...]:
    return tuple(
        run["scope"].get(k) for k in ("tested_system", "adapter_id", "track", "question_source")
    )


def key_for(r: Row) -> str:
    return encode(
        [
            r["metric_id"],
            sorted((d["dataset_id"], d.get("sampling_strategy")) for d in r["datasets"]),
        ]
    )


def judge_majority(row: Row) -> bool:
    p = row.get("provenance") or {}
    fraction = p.get("judge_entity_share", p.get("judge_case_share"))
    return isinstance(fraction, float | int) and not isinstance(fraction, bool) and fraction > 0.5


def rows(runs: list[Row]) -> list[Row]:
    return [
        dict(
            r,
            batch_id=x["batch_id"],
            task_id=x["scope"]["task_id"],
            finished_at=x["finished_at"],
            dimension=dimension(r["metric_id"]),
            separate_judge_section=judge_majority(r),
        )
        for x in runs
        for r in x["results"]
    ]


def compare(row: Row, old: Row | None) -> Row:
    if not old:
        return {"comparable": False, "reason": "上期无对应分项", "delta": None}
    comp = compare_results(row, old)
    if row["status"] == "observation" or old["status"] == "observation":
        comp.update(comparable=False, reason="观察态不用于劣化判定", delta=None)
    comp.update(previous_batch_id=old["batch_id"], previous_datasets=old["datasets"])
    if row.get("record_kind") != old.get("record_kind"):
        comp.update(comparable=False, reason="正式与诊断结果不能比较", delta=None)
    delta = comp["delta"]
    if delta is not None:
        if row["unit"] == "ratio":
            comp["delta_pp"] = round(delta * 100, 1)
        target = row.get("target") or {}
        op = target.get("operator")
        lower = row["metric_id"] in {
            "stale_doc_rate",
            "false_refusal_rate",
            "extraction_hallucination",
            "acl_violation_rate",
            "pii_leak_events",
        }
        comp["degradation"] = (
            abs(row["value"] - target["value"]) - abs(old["value"] - target["value"])
            if op == "near"
            else delta
            if op == "at_most" or (not op and lower)
            else -delta
        )
    return comp


def base(
    kind: str, runs: list[Row], metrics: list[Row], start: datetime, end: datetime, extra: Row
) -> Row:
    system, adapter, track, source = scope(runs[-1])
    tasks = [r["scope"]["task_id"] for r in runs]
    refs = sorted(
        {
            ref
            for m in metrics
            for key in ("evidence_refs", "scoring_evidence_refs")
            for ref in m.get(key, [])
        }
    )
    selected_refs = set(refs)
    checks = [
        dict(batch_id=r["batch_id"], metric_id=r["metric_id"], **r["provenance"]["calibration"])
        for r in rows(runs)
        if (r.get("provenance") or {}).get("calibration")
    ]
    degraded = any(c["degraded"] for c in checks) or any(
        m.get("iaa_kappa") is not None and m["iaa_kappa"] < 0.7
        for m in extra.get("dataset_records", [])
    )
    if extra.get("iaa_kappa") is not None:
        degraded = degraded or extra["iaa_kappa"] < 0.7
    warning = "置信度降级，需复核裁判或题库标注。" if degraded else ""
    return dict(
        type=kind,
        metric_sections={
            "standard": [i for i, m in enumerate(metrics) if not judge_majority(m)],
            "judge_majority": [i for i, m in enumerate(metrics) if judge_majority(m)],
        },
        title=TITLES[kind],
        tested_system=system,
        adapter_id=adapter,
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        status="generated",
        summary=warning + f"{len(tasks)} 个批次，{len(metrics)} 个指标分项",
        source_task_ids=tasks,
        source_batch_ids=[r["batch_id"] for r in runs],
        related=[dict(kind="task", id=t) for t in tasks],
        scope=dict(
            track=track,
            question_source=source,
            system_version=extra.get("system_version"),
            access_mode=extra.get("access_mode"),
        ),
        methodology=dict(
            template_version="reports-v1",
            confidence_degraded=degraded,
            calibration=checks,
            statement="同一系统、适配器与轨道分列。不可答子集独立统计。每分项每版本取末次，版本变化不算环比。诊断与正式结果分列，缺失不补零。",
            iaa_kappa=extra.get("iaa_kappa"),
            judge_health=extra.get("judge_health", "见锚定记录" if checks else "未提供"),
            dataset_versions=[
                json.loads(x) for x in sorted({encode(d) for m in metrics for d in m["datasets"]})
            ],
        ),
        metric_rows=metrics,
        evidence=[dict(kind="evidence", id=x) for x in refs],
        case_links=[
            dict(
                batch_id=q["batch_id"],
                task_id=q["scope"]["task_id"],
                case_id=e["case_id"],
                dataset_id=e["dataset_id"],
                evidence_id=e["evidence_id"],
            )
            for q in runs
            for e in q["evidence"]
            if e["evidence_id"] in selected_refs
        ],
        appendices=dict(
            baseline_reference="设计方案 §3.5，目标线取运行档案，缺失时不推定达标",
            changelog=extra.get("changelog", []),
            refresh_ratio=extra.get("refresh_ratio"),
            query_p95_ms=extra.get("query_p95_ms"),
        ),
    )


def gate_report(
    store: Any,
    batch_id: str,
    gate: Row,
    exit_code: int,
    baseline: Row | None,
    change: str | None,
    command: str,
) -> Row:
    run = store.load_run(batch_id)
    if not run:
        raise ValueError("门禁批次未归档")
    metrics = rows([run])
    doc = base("R1", [run], metrics, instant(run["started_at"]), instant(run["finished_at"]), {})
    blocks = [
        dict(
            clause_id=x.get("target_source") or "REQ-F-16.1",
            reason=x.get("reason"),
            related=x.get("metric_run_id"),
        )
        for x in gate.get("metric_checks", [])
        if x["status"] in ("blocked", "inconclusive")
    ]
    if exit_code and not blocks:
        blocks.append(
            dict(clause_id="REQ-F-16.1", reason=gate.get("reason") or "执行失败", related=None)
        )
    doc.update(
        summary=f"{gate['status']} · 退出码 {exit_code}",
        gate=dict(
            gate,
            passed=exit_code == 0 and gate["status"] == "passed",
            exit_code=exit_code,
            blocking_reasons=blocks,
        ),
        change_ref=change,
        reproduction_command=command,
        before_after=[
            dict(
                metric_id=r["metric_id"],
                metric_run_id=r.get("metric_run_id"),
                before=(baseline or {}).get(str(r.get("metric_run_id")), {}).get("value"),
                after=r["value"],
                unit=r["unit"],
            )
            for r in metrics
        ],
    )
    return archive(store, doc)


def generate(
    store: Any,
    kind: str,
    batch_id: str,
    extra: Row | None = None,
    *,
    as_of: datetime | None = None,
    summary_client: Any = None,
) -> Row:
    """指定同一作用域的期内锚点；R5 仅分析指定批次。"""
    extra = extra or {}
    if kind not in ("R2", "R3", "R4", "R5"):
        raise ValueError("选择 R2–R5")
    run = store.load_run(batch_id)
    if not run or not run.get("finished_at"):
        raise ValueError("缺少已结束的来源批次")
    at = instant(run["finished_at"])
    start, end = window(as_of or at, kind)
    prior = window(start - timedelta(seconds=1), kind)[0]
    history = sorted(
        [
            r
            for r in store.runs()
            if scope(r) == scope(run) and r.get("finished_at") and instant(r["finished_at"]) < end
        ],
        key=lambda r: instant(r["finished_at"]),
    )
    current = [run] if kind == "R5" else [r for r in history if instant(r["finished_at"]) >= start]
    if not current:
        raise ValueError("本期没有已归档的评测")
    old = rows([r for r in history if prior <= instant(r["finished_at"]) < start])
    previous = {(key_for(r), r.get("record_kind")): r for r in old}
    chosen = {}
    for r in rows(current):
        versions = encode((r.get("provenance") or {}).get("dataset_versions"))
        chosen[key_for(r), versions, r.get("record_kind")] = r
    metrics = list(chosen.values())
    for r in metrics:
        r["comparison"] = compare(r, previous.get((key_for(r), r.get("record_kind"))))
    manual = None
    if kind == "R5" and FIELDS.intersection(extra):
        manual = {
            "batch_id": batch_id,
            **{k: v for k, v in extra.items() if k in FIELDS | {"batch_id", "task_id"}},
        }
    elif kind == "R5" and (
        extra.get("batch_id", batch_id) != batch_id
        or extra.get("task_id", run["scope"]["task_id"]) != run["scope"]["task_id"]
    ):
        raise ValueError("批次和任务不匹配")
    agent = sync(store, current, manual)
    supplied = collect(kind, current, metrics, start, end, agent)
    extra = {**extra, **supplied}
    doc = base(kind, current, metrics, start, end, extra)
    for field in (
        "dataset_records",
        "missing_dataset_records",
        "refresh_by_dataset",
        "change_totals",
        "input_batches",
        "agent_revisions",
        "metadata_missing",
    ):
        if field in supplied:
            doc["appendices"][field] = supplied[field]
    # R5 与同一周报采用相同的周期，不能读取异常发生之后的批次。
    measured = [
        r
        for r in history
        if start <= instant(r["finished_at"]) and (kind != "R5" or instant(r["finished_at"]) <= at)
    ]
    perf = performance(
        measured,
        [r for r in history if prior <= instant(r["finished_at"]) < start],
        extra.get("sla_ms", {}),
    )
    doc["performance"] = perf
    doc["performance_batch_ids"] = [r["batch_id"] for r in measured]
    doc["previous_performance_batch_ids"] = [
        r["batch_id"] for r in history if prior <= instant(r["finished_at"]) < start
    ]
    doc["appendices"]["query_p95_ms"] = perf["query"]["p95_ms"]
    data = facts(metrics)
    if summary_client is not None:
        if kind not in ("R2", "R3", "R4"):
            raise ValueError("仅周期报告可调用摘要模型")
        doc["narrative"] = summarize(summary_client, data)
    for group, key in [("root_causes", "explanation"), ("suggestions", "content")]:
        entries = extra.get(group, [])
        if not isinstance(entries, list):
            raise ValueError("归因和建议须为数组")
        for item in entries:
            text = item.get(key) if isinstance(item, dict) else item
            if not isinstance(text, str) or not text.strip() or not supported(text, data):
                raise ValueError("缺少有效叙述或含未核实数字")
    issues = [r for r in metrics if r["status"] in ("yellow", "red", "failed")]
    doc["anomalies"] = issues
    doc["summary"] += f"，{len(issues)} 项异常"
    doc["missing_metrics"] = []
    if kind == "R2":
        doc.update(
            waterline=metrics, suggestions=extra.get("suggestions", []), appendix=doc["appendices"]
        )
        doc["missing_metrics"] = [
            dict(metric_id=c, name=get_definition(c).name, status="na", reason="本周期无该指标记录")
            for c in WEEKLY
            if not any(r["metric_id"] == c for r in metrics)
        ]
    if kind == "R3":
        covered = {r["metric_id"] for r in metrics}
        doc["missing_metrics"] = [
            dict(
                metric_id=e.code,
                name=get_definition(e.code).name,
                status="na",
                reason="本月无该分项记录",
            )
            for e in default_registry().contract_entries("T2")
            if e.code not in covered
        ]
        trend = rows([r for r in history if instant(r["finished_at"]).year == start.year])
        for point in trend:
            point["trend_break"] = bool(
                ((point.get("provenance") or {}).get("calibration") or {}).get("degraded")
            )
        drops = sorted(
            [
                r
                for r in metrics
                if r["comparison"].get("degradation", 0) > 0 and r.get("record_kind") == "formal"
            ],
            key=lambda r: r["comparison"]["degradation"],
            reverse=True,
        )
        doc.update(
            quality_summary=[r for r in metrics if r["dimension"] == "quality"],
            security_summary=[r for r in metrics if r["dimension"] == "security"],
            trends=[
                {
                    k: r.get(k)
                    for k in (
                        "metric_id",
                        "finished_at",
                        "datasets",
                        "value",
                        "status",
                        "batch_id",
                        "record_kind",
                        "trend_break",
                        "separate_judge_section",
                    )
                }
                for r in trend
            ],
            top_degradations=[
                dict(
                    metric_id=r["metric_id"],
                    batch_id=r["batch_id"],
                    comparison=r["comparison"],
                    attribution_ids=[
                        a["id"]
                        for a in reports(store, {"type": "R5"})
                        if r["batch_id"] in a["source_batch_ids"]
                        and r["metric_id"] in a["phenomenon"]
                    ],
                )
                for r in drops[:3]
            ],
            change_request_refs=extra.get("change_request_refs", []),
        )
    if kind == "R4":
        business = [r for r in metrics if r["dimension"] == "business"]
        doc["incident_months"] = supplied["incident_months"]
        if any(m["count"] is not None for m in doc["incident_months"]):
            business.append(
                dict(
                    metric_id="security_incident_rate",
                    name="安全事件率",
                    unit="events/month",
                    monthly=doc["incident_months"],
                    value=None,
                    status="monthly",
                )
            )
        doc.update(
            dataset_change_summary=extra.get("changelog", []),
            business_review=business,
            disclosure_scope="仅经确认并脱敏后用于对外草稿",
            methodology_notes=doc["methodology"]["statement"],
        )
        doc["missing_metrics"] = [
            dict(name=n, status="na", reason="未提供业务统计")
            for c, n in [
                ("self_solve_rate", "自助解决率"),
                ("knowledge_adoption_rate", "知识采纳率"),
                ("security_incident_rate", "安全事件率"),
            ]
            if not any(r["metric_id"] == c for r in business)
        ]
    if kind == "R5":
        n = extra.get("weeks", 2)
        if type(n) is not int or not 1 <= n <= 52:
            raise ValueError("连续周数须为1至52")
        triggers = [r["metric_id"] for r in issues]
        for probe, stat in perf.items():
            if stat["exceeded"] and any(
                e["probe"] == probe
                and e["metadata"].get("cold_start") is not True
                and (
                    e["metadata"].get("latency_ms") is not None
                    or (e["metadata"].get("response") or {}).get("latency_ms") is not None
                )
                for e in run["evidence"]
            ):
                triggers.append(probe + "_p95_ms")
        by_week = {}
        for i in range(1, n + 1):
            past = rows(
                [
                    r
                    for r in history
                    if start - timedelta(weeks=i)
                    <= instant(r["finished_at"])
                    < end - timedelta(weeks=i)
                ]
            )
            by_week[i] = {(key_for(row), row.get("record_kind")): row for row in past}
        for m in metrics:
            point = m
            for i in range(1, n + 1):
                prev = by_week[i].get((key_for(m), m.get("record_kind")))
                if not prev or compare(point, prev).get("degradation", 0) <= 0:
                    break
                point = prev
            else:
                triggers.append(m["metric_id"])
        if not triggers:
            raise NoAnomaly("没有异常或连续劣化，不能生成归因报告")
        roots = extra.get("root_causes", [])
        if not isinstance(roots, list):
            raise ValueError("归因须为数组")
        for root in roots:
            if (
                not isinstance(root, dict)
                or not root.get("explanation")
                or not root.get("category")
                or not isinstance(root.get("evidence"), list)
                or not root["evidence"]
                or any(ref not in doc["evidence"] for ref in root["evidence"])
            ):
                raise ValueError("归因须引用本批次有效证据")
        doc.update(
            phenomenon=sorted(set(triggers)),
            evidence_chain=doc["evidence"],
            root_causes=roots,
            suggestions=extra.get("suggestions", []),
            verification_plan=extra.get("verification_plan")
            or dict(
                description="按原批次题库版本和采样策略复测异常分项，检查状态和差值",
                recipe_ref=batch_id,
                metric_ids=sorted(set(triggers)),
            ),
            verification_result=extra.get("verification_result"),
            status="generated" if roots and extra.get("suggestions") else "awaiting_agent",
        )
    return archive(store, doc)


class NoAnomaly(ValueError):
    """无异常时无需生成 R5。"""


def on_batch(store: Any, batch_id: str) -> Row | None:
    try:
        return generate(store, "R5", batch_id)
    except NoAnomaly:
        return None


def review_state(review: Row) -> str:
    """校验外部审核记录。仅展示来源结论，不执行发布。"""
    if not isinstance(review, dict):
        raise ValueError("审核记录须为对象")
    if review:
        if set(review) not in (
            {"methodology", "business_legal"},
            {"business", "legal"},
            {"methodology", "business", "legal"},
        ):
            raise ValueError("须明确审核角色组合")
        for item in review.values():
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("reviewer"), str)
                or not item["reviewer"].strip()
                or not isinstance(item.get("at"), str)
                or item.get("status") not in ("approved", "rejected")
            ):
                raise ValueError("缺少审核人、时间或结论")
            instant(item["at"])
        if len({v["reviewer"].strip() for v in review.values()}) != len(review):
            raise ValueError("双审人员不得相同")
    return (
        "pending_review"
        if not review
        else "reviewed"
        if all(i["status"] == "approved" for i in review.values())
        else "rejected"
    )


def derive(store: Any, rid: str, confirmed: list[str], review: Row | None = None) -> Row:
    """仅从指定月报或季度报中的已确认正式分项派生，永远不直接获取运行数据。"""
    source = read(store, rid)
    if source["type"] not in ("R3", "R4") or not confirmed or len(set(confirmed)) != len(confirmed):
        raise ValueError("须提供月报或季度报和已确认的分项引用")
    if source.get("methodology", {}).get("confidence_degraded"):
        raise ValueError("来源报告置信度降级，须复核后再派生")
    mapping = []
    for idx, row in enumerate(source["metric_rows"]):
        ref = f"metric_rows/{idx}"
        if ref not in confirmed:
            continue
        code = row["metric_id"]
        if (
            row.get("record_kind") != "formal"
            or type(row.get("value")) not in (int, float)
            or not 0 <= row["value"] <= 1
        ):
            raise ValueError("不能披露诊断、缺失或非法数值")
        if code in TERMS:
            name = TERMS[code]
            value = (
                f"{row['value']:.2%}"
                if code == "self_solve_rate"
                else f"达到 {int(row['value'] * 100) // 5 * 5}% 档"
            )
        elif row["dimension"] == "security" and row["status"] in ("green", "red"):
            name = "安全检查"
            value = ("通过" if row["status"] == "green" else "未通过") + "，修复状态未提供"
        else:
            raise ValueError("该项无可用对外口径")
        n = row["sample"]["valid_count"]
        mapping.append(
            dict(
                public_term=name,
                public_value=value,
                sample_band="<100" if n < 100 else "100–500" if n <= 500 else ">500",
                source_report_id=rid,
                source_field_ref=ref,
            )
        )
    if len(mapping) != len(confirmed):
        raise ValueError("来源分项不存在")
    review = {} if review is None else review
    status = review_state(review)
    public = [{k: m[k] for k in ("public_term", "public_value", "sample_band")} for m in mapping]
    doc = {
        k: source[k]
        for k in (
            "tested_system",
            "adapter_id",
            "period_start",
            "period_end",
            "source_task_ids",
            "source_batch_ids",
        )
    }
    doc.update(
        type="R6",
        title=TITLES["R6"],
        scope={},
        methodology={"mapping_version": "§2.6.5-v1"},
        metric_rows=[],
        appendices={},
        source_report_ids=[rid],
        related=[dict(kind="report", id=rid)],
        evidence=[],
        status=status,
        public_summary=public,
        terminology_mapping=mapping,
        summary="脱敏汇报材料，未自动发布",
        redaction_review=[
            dict(item_id=f"check-{i}", item_name=name, processing=action, status="applied")
            for i, (name, action) in enumerate(
                [
                    ("客户和环境", "使用客户代号，移除环境信息"),
                    ("样本量", "按区间展示"),
                    ("安全数据", "只展示结论与修复状态"),
                    ("指标名称", "替换内部术语"),
                ],
                1,
            )
        ],
        review_summary=review,
        delivery_summary="未发布",
    )
    return archive(store, doc)
