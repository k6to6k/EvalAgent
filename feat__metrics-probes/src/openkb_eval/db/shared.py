"""SQLite v1.3 交换库。执行档案与共用库分开；不建虚构题库、系统或智能体记录。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from openkb_eval.core.registry import default_registry
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.metrics.result_policy import MetricTarget

Row = dict[str, Any]
SCHEMA = Path(__file__).with_name("sqlite_v13.sql")
NEGATIVE = {
    "false_refusal_rate",
    "acl_violation_rate",
    "pii_leak_events",
    "extraction_hallucination",
    "stale_doc_rate",
}


def encode(x: Any) -> str:
    return json.dumps(x, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def instant(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("时间须带时区")
    return t


def initialize(path: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("xb"):
        pass
    db = sqlite3.connect(p)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(
            "PRAGMA foreign_keys=ON; BEGIN;\n" + SCHEMA.read_text(encoding="utf8") + "\nCOMMIT;"
        )
    finally:
        db.close()
    with connection(path) as db:
        register(db)


@contextmanager
def connection(path: str) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        if sqlite3.sqlite_version_info < (3, 38, 0):
            raise ValueError("需要 SQLite 3.38 以上")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA cache_size=-64000")
        db.execute("PRAGMA synchronous=NORMAL")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if (
            not {
                "system",
                "adapter",
                "run",
                "dataset",
                "run_metric",
                "run_dataset",
                "report",
                "report_evidence",
                "case_result",
                "evidence",
                "probe_call",
                "run_log",
                "metric_definition",
                "metric_target",
            }
            <= tables
            or "eval_batches" in tables
        ):
            raise ValueError("请指定已初始化的 v1.3 共用库")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("共用库要求 WAL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def register(db: sqlite3.Connection) -> None:
    for idx, e in enumerate(default_registry().entries):
        d = get_definition(e.code)
        dimension = {
            "security": "security",
            "mia": "security",
            "business": "business",
            "asset": "asset",
        }.get(d.entrypoint.split(".")[0], "quality")
        if e.code == "acl_violation_rate":
            dimension = "security"
        values = (
            e.code,
            d.name,
            e.layer,
            dimension,
            d.entrypoint,
            e.formula_source,
            encode(e.probes),
            "llm_judge" if e.evaluator_llm else "deterministic",
            encode(e.trigger_levels),
            200,
            int(e.code == "mia_defense_auc"),
            idx,
        )
        db.execute(
            """INSERT INTO metric_definition(metric_code,name,layer,dimension,formula,formula_source,depends_probes,backend_type,trigger_levels,min_sample_size,is_trend_only,display_order)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(metric_code) DO NOTHING""",
            values,
        )
        existing = db.execute(
            "SELECT layer,trigger_levels,is_active FROM metric_definition WHERE metric_code=?",
            (e.code,),
        ).fetchone()
        if (
            existing[0] != e.layer
            or set(json.loads(existing[1])) != set(e.trigger_levels)
            or not existing[2]
        ):
            raise ValueError("共享指标注册与执行器不一致：" + e.code)


def target_at(db: sqlite3.Connection, system_id: int, code: str, at: str) -> MetricTarget | None:
    now = instant(at)
    for sid in (system_id, None):
        selected = [
            r
            for r in db.execute(
                "SELECT * FROM metric_target WHERE system_id IS ? AND metric_code=?", (sid, code)
            )
            if instant(r["effective_from"]) <= now
            and (r["effective_to"] is None or now < instant(r["effective_to"]))
        ]
        if len(selected) > 1:
            raise ValueError("同一优先级的目标线生效区间重叠")
        if selected:
            r = selected[0]
            op = {"gte": "at_least", "lte": "at_most", "eq": "near"}[r["target_relation"]]
            return MetricTarget(
                op,
                r["target_value"],
                code,
                "metric_target:" + str(r["id"]),
                r["tolerance_pp"] if op == "near" else None,
            )
    return None


def dataset(db: sqlite3.Connection, code: str, version: str, track: str) -> int:
    r = db.execute(
        "SELECT id FROM dataset WHERE dataset_code=? AND version=? AND track=?",
        (code, version, track),
    ).fetchone()
    if not r:
        raise ValueError(f"共用库缺匹配题库 {code}/{version}/{track}")
    return int(r[0])


def adapter(db: sqlite3.Connection, scope: Row) -> sqlite3.Row:
    r = db.execute(
        """SELECT a.* FROM adapter a JOIN system s ON a.system_id=s.id
    WHERE a.adapter_code=? AND s.system_code=? AND s.status='active' AND a.status IN ('active','degraded')""",
        (scope["adapter_id"], scope["tested_system"]),
    ).fetchone()
    if not r:
        raise ValueError("共用库没有匹配的系统和适配器")
    assert isinstance(r, sqlite3.Row)
    return r


def reserve(
    path: str,
    bid: str,
    plan: Any,
    level: str,
    mode: str,
    at: str,
    targets: Mapping[str, MetricTarget],
) -> dict[str, MetricTarget]:
    configured = {}
    with connection(path) as db:
        register(db)
        a = adapter(db, vars(plan.scope))
        required = {name for m in plan.metrics for name in m.dataset_ids}
        for d in plan.datasets:
            if d.dataset_id in required and d.source_kind != "audit":
                dataset(db, d.dataset_id, d.version, d.track)
        for m in plan.metrics:
            code = get_definition(m.metric_id).code
            t = target_at(db, a["system_id"], code, at)
            if t:
                if code in targets and targets[code] != t:
                    raise ValueError("本地目标和共享目标不一致")
                configured[code] = t
        cur = db.execute(
            """INSERT INTO run(run_code,adapter_id,adapter_code_snapshot,adapter_name_snapshot,level,trigger_mode,status,metric_total,started_at,created_at)
            VALUES(?,?,?,?,?,?,'running',?,?,?)""",
            (bid, a["id"], a["adapter_code"], a["name"], level, mode, len(plan.metrics), at, at),
        )
        db.execute(
            "INSERT INTO run_log(run_id,seq,ts,message) VALUES(?,1,?,?)",
            (
                cur.lastrowid,
                at,
                encode(
                    {
                        "task_id": plan.scope.task_id,
                        "diagnostic_id": plan.diagnostic_id,
                        "stage": "started",
                    }
                ),
            ),
        )
    return configured


def fail_run(path: str, bid: str) -> None:
    with connection(path) as db:
        db.execute(
            "UPDATE run SET status='failed',finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error_message='执行中断或共用库同步失败，检查本地档案' WHERE run_code=? AND status='running'",
            (bid,),
        )


def artifact(path: str, kind: str, body: bytes, extension: str) -> str:
    """按内容摘要归档，只引用完整写入的内部文件，重试复用相同内容。"""
    from tempfile import NamedTemporaryFile

    root = Path(path).resolve().parent
    folder = root / (Path(path).name + ".artifacts") / kind
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(root):
        raise ValueError("归档目录越界")
    dest = folder / (hashlib.sha256(body).hexdigest() + extension)
    if dest.is_symlink():
        raise ValueError("归档文件不能是符号链接")
    if dest.exists():
        if dest.read_bytes() != body:
            raise ValueError("存量文件校验失败")
    else:
        with NamedTemporaryFile(dir=folder, delete=False) as temp:
            temp.write(body)
        Path(temp.name).replace(dest)
    return dest.relative_to(root).as_posix()


def write_evidence(db: sqlite3.Connection, rid: int, run: Row, path: str) -> None:
    for e in run["evidence"]:
        body = encode(e).encode()
        meta = e.get("metadata") or {}
        latency = meta.get(
            "latency_ms", (meta.get("response") or {}).get("latency_ms", meta.get("elapsed_ms"))
        )
        call = None
        if (
            e["probe"] in ("query", "retrieve", "inject", "rollback", "audit")
            and type(latency) is int
            and latency >= 0
        ):
            failed = e["attempts"] <= len(e["error_codes"])
            call = db.execute(
                """INSERT INTO probe_call(run_id,probe,case_code,latency_ms,status,error_code,retry_count,called_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    e["probe"],
                    e["case_id"],
                    latency,
                    "error" if failed else "ok",
                    str(e["error_codes"][-1]) if failed else None,
                    max(0, e["attempts"] - 1),
                    meta.get("called_at", run["started_at"]),
                ),
            ).lastrowid
        db.execute(
            """INSERT INTO evidence(evidence_code,evidence_type,title,detail,payload_ref,payload_digest,related_run_id,created_at)
        VALUES(?,?,?,?,?,?,?,?)""",
            (
                e["evidence_id"],
                "metric" if call is None else "timing",
                e["probe"],
                encode(
                    dict(
                        case_id=e["case_id"],
                        dataset_id=e["dataset_id"],
                        probe_call_id=call,
                        response_digest=e.get("payload_digest"),
                        attempts=e["attempts"],
                        errors=e["error_codes"],
                    )
                ),
                artifact(path, "evidence", body, ".json"),
                hashlib.sha256(body).hexdigest(),
                rid,
                run["finished_at"],
            ),
        )


def cases(row: Row, refs: dict[str, Row], ids: dict[str, int]) -> list[Row]:
    output = []
    sources: dict[str, set[str]] = defaultdict(set)
    for eid in row["evidence_refs"]:
        entry = refs[eid]
        if entry["case_id"]:
            sources[entry["case_id"]].add(entry["dataset_id"])
    for ref in row.get("scoring_evidence_refs", []):
        for c in refs[ref]["metadata"].get("cases", []):
            key = c.get("case_id")
            if not key:
                continue
            matches = sources[key]
            if not matches and len(row["datasets"]) == 1:
                matches = {row["datasets"][0]["dataset_id"]}
            if len(matches) != 1:
                raise ValueError("逐题证据无法唯一定位题库")
            name = next(iter(matches))
            if name not in ids:
                continue
            score = c.get("value")
            verdict = "na"
            if isinstance(score, int | float) and score in (0, 1):
                verdict = "pass" if score == int(row["metric_id"] not in NEGATIVE) else "fail"
            output.append(
                dict(
                    dataset_id=ids[name],
                    case_code=key,
                    score=score,
                    result=verdict,
                    hit_count=c.get("hit_count"),
                    gold_count=c.get("gold_count"),
                )
            )
    return output


def write_metrics(db: sqlite3.Connection, rid: int, run: Row) -> None:
    refs = {e["evidence_id"]: e for e in run["evidence"]}
    groups: dict[str, list[Row]] = defaultdict(list)
    ids = {}
    for r in run["results"]:
        groups[r["metric_id"]].append(r)
        for d in r["datasets"]:
            name = d["dataset_id"]
            if name in ids or d.get("source_kind") == "audit":
                continue
            ids[name] = dataset(db, name, d["version"], run["scope"]["track"])
            n = d["selected_count"]
            done = len(
                {e["case_id"] for e in run["evidence"] if e["dataset_id"] == name and e["case_id"]}
            )
            db.execute(
                """INSERT INTO run_dataset(run_id,dataset_id,dataset_code,dataset_version,case_total,case_done,status) VALUES(?,?,?,?,?,?,?)""",
                (
                    rid,
                    ids[name],
                    name,
                    d["version"],
                    n,
                    min(n, done),
                    "completed" if done >= n else "na",
                ),
            )
    for code, rows in groups.items():
        scopes = []
        unique = set()
        seen = set()
        for r in rows:
            key = r["metric_run_id"]
            if not key or key in unique:
                raise ValueError("范围缺失或重复")
            unique.add(key)
            items = cases(r, refs, ids)
            for c in items:
                case = c["case_code"]
                if case in seen:
                    raise ValueError("v1.3 同指标跨题库题号冲突，拒绝覆盖")
                seen.add(case)
                db.execute(
                    """INSERT INTO case_result(run_id,dataset_id,case_code,metric_code,result,score,hit_count,gold_count,fail_summary) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        rid,
                        c["dataset_id"],
                        case,
                        code,
                        c["result"],
                        c["score"],
                        c["hit_count"],
                        c["gold_count"],
                        "未判定或只有连续得分" if c["result"] == "na" else None,
                    ),
                )
            scopes.append(
                {
                    k: r.get(k)
                    for k in (
                        "metric_run_id",
                        "datasets",
                        "track",
                        "question_source",
                        "status",
                        "unit",
                        "record_kind",
                        "reason",
                        "sample",
                        "target",
                        "value",
                        "confidence_interval",
                        "coverage",
                        "provenance",
                        "diagnostic_id",
                        "evidence_refs",
                        "scoring_evidence_refs",
                    )
                }
            )
        single = len(rows) == 1
        first = rows[0] if single else {}
        status = first.get("status")
        formal = first.get("record_kind") == "formal"
        light = status if formal and status in ("green", "yellow", "red") else "na"
        reason = first.get("reason") or status or "多范围结果分别见 caliber_json.scopes"
        ci = first.get("confidence_interval") or {}
        method = db.execute(
            "SELECT formula,formula_source FROM metric_definition WHERE metric_code=?", (code,)
        ).fetchone()
        caliber = encode(
            dict(
                formula=method["formula"],
                formula_source=method["formula_source"],
                deduplication="run_id + metric_code + metric_run_id",
                ci_method=ci.get("method"),
                iaa_kappa=None,
                judge_versions=(first.get("provenance") or {}).get("judge_versions"),
                prompt_versions=(first.get("provenance") or {}).get("prompt_versions"),
                task_id=run["scope"]["task_id"],
                diagnostic_id=run.get("diagnostic_id"),
                scopes=scopes,
            )
        )
        db.execute(
            """INSERT INTO run_metric(run_id,metric_code,value,value_unit,ci_lower,ci_upper,ci_level,sample_size,failed_count,target_value,status_light,light_reason,na_reason,caliber_json,judge_calls,computed_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rid,
                code,
                first.get("value"),
                "ratio",
                ci.get("lower"),
                ci.get("upper"),
                ci.get("level"),
                (first.get("sample") or {}).get("valid_count", 0),
                (first.get("diagnostics") or {}).get("execution_error_count") or 0,
                (first.get("target") or {}).get("value"),
                light,
                reason if light == "na" else first.get("reason"),
                reason if light == "na" else None,
                caliber,
                sum((r.get("provenance") or {}).get("judge_calls", 0) for r in rows),
                run["finished_at"],
            ),
        )


def publish_run(path: str, store: Any, bid: str) -> int:
    run = store.load_run(bid)
    if not run or not run.get("finished_at"):
        raise ValueError("缺已结束的运行档案")
    signature = hashlib.sha256(encode(run).encode()).hexdigest()
    with connection(path) as db:
        r = db.execute("SELECT * FROM run WHERE run_code=?", (bid,)).fetchone()
        if (
            not r
            or r["adapter_code_snapshot"] != run["scope"]["adapter_id"]
            or r["started_at"] != run["started_at"]
        ):
            raise ValueError("仅同步本执行器预登记的批次")
        rid = int(r["id"])
        logs = db.execute(
            "SELECT message FROM run_log WHERE run_id=? ORDER BY seq", (rid,)
        ).fetchall()
        if not logs or json.loads(logs[0][0]).get("task_id") != run["scope"]["task_id"]:
            raise ValueError("批次与任务不匹配")
        if any(x[0] == encode({"archive_digest": signature}) for x in logs):
            return rid
        if r["status"] not in ("running", "failed"):
            raise ValueError("已有批次不可覆盖")
        write_evidence(db, rid, run, path)
        write_metrics(db, rid, run)
        total = (run.get("capability") or {}).get(
            "judge_calls", sum(x["provenance"]["judge_calls"] for x in run["results"])
        )
        if r["level"] == "T0" and total:
            raise ValueError("T0 调用生成式裁判")
        db.execute(
            """UPDATE run SET status=?,metric_done=?,progress=1,llm_call_count=?,finished_at=?,duration_ms=?,error_message=? WHERE id=?""",
            (
                "partial" if run["status"] == "no_results" else run["status"],
                len(run["results"]),
                total,
                run["finished_at"],
                round(
                    (instant(run["finished_at"]) - instant(run["started_at"])).total_seconds()
                    * 1000
                ),
                "无可测结果" if run["status"] == "no_results" else None,
                rid,
            ),
        )
        db.execute(
            "INSERT INTO run_log(run_id,seq,ts,message) SELECT ?,MAX(seq)+1,?,? FROM run_log WHERE run_id=?",
            (rid, run["finished_at"], encode({"archive_digest": signature}), rid),
        )
        return rid


def publish_report(path: str, store: Any, report_id: str) -> int:
    from openkb_eval.report.center import read

    doc = read(store, report_id)
    with connection(path) as db:
        links = []
        for bid in doc["source_batch_ids"]:
            row = db.execute(
                "SELECT id,adapter_id FROM run WHERE run_code=? AND finished_at IS NOT NULL", (bid,)
            ).fetchone()
            run = store.load_run(bid)
            if (
                not row
                or not run
                or not db.execute(
                    "SELECT 1 FROM run_log WHERE run_id=? AND message=?",
                    (
                        row["id"],
                        encode(
                            {"archive_digest": hashlib.sha256(encode(run).encode()).hexdigest()}
                        ),
                    ),
                ).fetchone()
            ):
                raise ValueError("来源批次尚未同步到共用库")
            links.append(row)
        existing = db.execute(
            "SELECT id,content_path FROM report WHERE report_code=?", (report_id,)
        ).fetchone()
        from openkb_eval.report.export import render

        ref = artifact(path, "reports", render(doc, "markdown"), ".md")
        if existing:
            if existing[1] != ref:
                raise ValueError("报告编号冲突")
            return int(existing[0])
        cur = db.execute(
            """INSERT INTO report(report_code,report_type,title,period,adapter_id,run_id,summary,exit_code,content_path,status,derived_from,review_status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                report_id,
                doc["type"],
                doc["title"],
                doc["period_start"] + "/" + doc["period_end"],
                links[0][1] if links else None,
                links[0][0] if len(links) == 1 else None,
                doc["summary"],
                doc.get("gate", {}).get("exit_code"),
                ref,
                "pending_review" if doc["status"] == "pending_review" else "draft",
                next(iter(doc.get("source_report_ids", [])), None),
                doc["status"] if doc["type"] == "R6" else None,
                doc["generated_at"],
            ),
        )
        assert cur.lastrowid is not None
        for seq, e in enumerate(doc["evidence"], 1):
            ev = db.execute(
                "SELECT id,related_run_id FROM evidence WHERE evidence_code=?", (e["id"],)
            ).fetchone()
            if not ev or ev[1] not in {x[0] for x in links}:
                raise ValueError("报告证据不属于来源批次")
            db.execute(
                "INSERT INTO report_evidence(report_id,evidence_id,seq) VALUES(?,?,?)",
                (cur.lastrowid, ev[0], seq),
            )
        return cur.lastrowid


def with_shared_run(fn: Any) -> Any:
    from functools import wraps

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        path = kwargs.get("shared_db") or getattr(kwargs.get("result_store"), "shared_db", None)
        if not path:
            return fn(*args, **kwargs)
        started = []
        callback = kwargs.get("on_batch_started")

        def notify(bid: str) -> None:
            started.append(bid)
            if callback:
                callback(bid)

        kwargs["on_batch_started"] = notify
        try:
            return fn(*args, **kwargs)
        except Exception:
            if started:
                fail_run(path, started[0])
            raise

    return wrapper


def read_logs(path: str, bid: str, after: int = 0) -> list[Row]:
    with connection(path) as db:
        return [
            dict(r)
            for r in db.execute(
                """SELECT l.* FROM run_log l JOIN run r ON r.id=l.run_id
            WHERE r.run_code=? AND l.seq>? ORDER BY l.seq""",
                (bid, after),
            )
        ]


def timeline(path: str, loop_code: str) -> Row:
    """授权的后台按循环读取智能体已有数据，不从运行日志推造五阶段。"""
    with connection(path) as db:
        row = db.execute(
            """SELECT l.loop_code,l.stage,l.stage_status,l.stages_json,r.run_code AS original_batch_id
        FROM evolution_loop l LEFT JOIN event e ON e.id=l.event_id LEFT JOIN run r ON r.id=e.run_id
        WHERE l.loop_code=?""",
            (loop_code,),
        ).fetchone()
        if row is None:
            raise LookupError("没有对应智能体循环")
        result = dict(row)
        raw = result.pop("stages_json")
        result["stages"] = json.loads(raw) if raw else None
        return result
