"""受信任的脱敏材料按批次追加版本。报告引用版本，不改变审批或评测状态。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from .inputs import records, unique
from .narrative import facts, supported

Row = dict[str, Any]
FIELDS = {
    "root_causes",
    "suggestions",
    "change_request_refs",
    "judge_health",
    "verification_plan",
    "verification_result",
    "weeks",
}


def encode(value: Row) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate(run: Row, material: Row) -> None:
    if not run.get("finished_at") or material.get("batch_id") != run["batch_id"]:
        raise ValueError("缺少匹配的已结束批次")
    task = run["scope"]["task_id"]
    if material.get("task_id", task) != task:
        raise ValueError("批次和任务不匹配")
    if not FIELDS.intersection(material) or material.keys() - FIELDS - {"task_id", "batch_id"}:
        raise ValueError("智能体材料为空或含未约定字段")
    for key in ("verification_plan", "verification_result"):
        if material.get(key) is not None and not isinstance(material[key], dict):
            raise ValueError("复测计划和结果须为对象")
    weeks = material.get("weeks", 2)
    if type(weeks) is not int or not 1 <= weeks <= 52:
        raise ValueError("连续周数须为1至52")
    if "judge_health" in material and not present(material["judge_health"]):
        raise ValueError("裁判状态需为非空字符串")
    for key in ("suggestions", "root_causes", "change_request_refs"):
        if not isinstance(material.get(key, []), list):
            raise ValueError(f"{key} 必须为数组")
    seen = set()
    for ref in material.get("change_request_refs", []):
        if (
            not isinstance(ref, dict)
            or not present(ref.get("id"))
            or not present(ref.get("status"))
            or ref["id"] in seen
        ):
            raise ValueError("进化提案缺编号、审议状态或编号重复")
        seen.add(ref["id"])
    refs = [
        dict(kind="evidence", id=i)
        for r in run["results"]
        for k in ("evidence_refs", "scoring_evidence_refs")
        for i in r.get(k, [])
    ]
    data = facts(run["results"])
    for root in material.get("root_causes", []):
        if (
            not isinstance(root, dict)
            or not present(root.get("category"))
            or not present(root.get("explanation"))
            or not isinstance(root.get("evidence"), list)
            or not root["evidence"]
            or any(x not in refs for x in root["evidence"])
        ):
            raise ValueError("归因须引用本批次有效证据")
        if not supported(root["explanation"], data):
            raise ValueError("归因含未核实数字")
    for suggestion in material.get("suggestions", []):
        text = suggestion.get("content") if isinstance(suggestion, dict) else suggestion
        if not isinstance(text, str) or not text.strip() or not supported(text, data):
            raise ValueError("缺少有效叙述或含未核实数字")


def sync(
    store: Any, runs: list[Row], manual: Row | None = None, *, directory: bool = True
) -> dict[str, Row]:
    """先校验再按批次写入。同一目录文件未更新时不会覆盖后续手工补录。"""
    files = unique(records("batches"), ("batch_id",)) if directory else {}
    pending = []
    if manual is not None and len(runs) != 1:
        raise ValueError("单份导入必须指定唯一批次")
    for run in runs:
        for source, obj in (("directory", files.get((run["batch_id"],))), ("manual", manual)):
            if obj is not None:
                validate(run, obj)
                pending.append((source, run, obj, hashlib.sha256(encode(obj).encode()).hexdigest()))
    result = {}
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE" if pending else "BEGIN")
        for source, run, obj, digest in pending:
            bid = run["batch_id"]
            task = run["scope"]["task_id"]
            if not db.execute(
                "SELECT 1 FROM eval_batches WHERE batch_id=? AND task_id=?", (bid, task)
            ).fetchone():
                raise ValueError("批次和任务不匹配")
            old = db.execute(
                "SELECT revision,payload FROM report_agent_inputs WHERE batch_id=? ORDER BY revision DESC LIMIT 1",
                (bid,),
            ).fetchone()
            if source == "directory":
                last = db.execute(
                    "SELECT digest FROM report_agent_directory WHERE batch_id=?",
                    (bid,),
                ).fetchone()
                if last and last[0] == digest:
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO report_agent_directory(batch_id,digest) VALUES(?,?)",
                    (bid, digest),
                )
            merged = {**(json.loads(old[1]) if old else {}), **obj, "task_id": task}
            payload = encode(merged)
            if old and old[1] == payload:
                continue
            db.execute(
                "INSERT INTO report_agent_inputs VALUES(?,?,?,?,?,?,?,?)",
                (
                    bid,
                    old[0] + 1 if old else 1,
                    task,
                    datetime.now(UTC).isoformat(),
                    source,
                    digest,
                    payload,
                    encode(obj),
                ),
            )
        for run in runs:
            bid = run["batch_id"]
            row = db.execute(
                "SELECT revision,payload FROM report_agent_inputs WHERE batch_id=? ORDER BY revision DESC LIMIT 1",
                (bid,),
            ).fetchone()
            if row:
                result[bid] = dict(revision=row[0], material=json.loads(row[1]))
    return result


def history(store: Any, batch_id: str) -> list[Row]:
    """仅供受信任的后台按批次查阅，禁止作为外发报告内容。"""
    with store.connect() as db:
        return [
            dict(
                revision=r,
                imported_at=t,
                source=s,
                material=json.loads(p),
                submission=json.loads(raw),
            )
            for r, t, s, p, raw in db.execute(
                "SELECT revision,imported_at,source,payload,submission FROM report_agent_inputs WHERE batch_id=? ORDER BY revision",
                (batch_id,),
            )
        ]
