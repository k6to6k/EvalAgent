"""Bridge frozen S4 deliveries to the existing OpenKB S5 release CLI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import lock_scope
from ..domain.contracts import canonical_sha256
from ..models import Job, User
from ..models_handoff_v13 import V13Delivery, V13Handoff
from ..models_v13 import V13Assignment, V13Batch
from ..security import ApiError, require_role
from .content_store import ContentStore
from .handoffs_v13 import verify_package
from .workflow_v13 import get_import, hidden_import_ids

JOB = "S5_RELEASE"
OPERATIONS = {"prepare": None, "check": "prepare", "sign": "check", "submit": "sign"}
DELIVERABLES = frozenset({
    "questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl",
    "validation_report.json", "manifest.json",
})
SENT = {"HANDOFF_SENT", "S5_RECEIVED", "S5_PARTIAL_ACK", "S5_NACK", "S5_ACK", "S5_ACCEPTED"}


def json_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("absolute path required")
    return path.resolve()


@dataclass(frozen=True)
class Runtime:
    installation: Path
    python: Path
    source: Path
    assignments: Path
    receiver: str
    signers: dict[str, Path]
    pipeline_root: Path
    state_dir: Path
    evidence_dir: Path
    ledger_path: Path

    @classmethod
    def load(cls, settings: Settings) -> Runtime:
        if settings.s5_config is None:
            raise ApiError(503, "S5_DISABLED", "平台尚未配置 S5 入库。")
        try:
            config = json_object(settings.s5_config)
            installation = absolute(config["installation"])
            paths = json_object(installation)
            receiver = config["receiver"]
            if not isinstance(receiver, str) or not re.fullmatch(r"receiver:[A-Za-z0-9_.-]{1,150}", receiver):
                raise ValueError("receiver required")
            python = absolute(config["python"])
            source = absolute(config["source"])
            assignments = absolute(config["assignments"])
            pipeline_root = absolute(paths["pipeline_root"])
            if (not python.is_file() or not (source / "openkb_eval" / "cli" / "main.py").is_file()
                    or not assignments.is_dir() or not pipeline_root.is_dir()):
                raise ValueError("runtime files required")
            return cls(installation, python, source, assignments, receiver,
                       {person: absolute(path) for person, path in config.get("signers", {}).items()},
                       pipeline_root, absolute(paths["state_dir"]),
                       absolute(paths["evidence_dir"]), absolute(paths["ledger_path"]))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ApiError(503, "S5_CONFIGURATION_INVALID", "请运维核对受控的 S5 部署配置。") from exc

    async def command(self, action: str, plan: Path, *args: str) -> dict[str, Any]:
        env = {key: val for key, val in os.environ.items()
               if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}}
        env.update(PYTHONPATH=str(self.source), PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        try:
            process = await asyncio.create_subprocess_exec(
                str(self.python), "-B", "-m", "openkb_eval.cli.main", "dataset", "s5", action,
                "--config", str(self.installation), "--plan", plan.as_posix(), *args,
                env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ApiError(503, "S5_RUNNER_UNAVAILABLE", "S5 执行环境不可用，请核对部署。") from exc
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=180)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ApiError(504, "S5_RUNNER_TIMEOUT", "S5 执行超时，可按同一批次重试。") from exc
        try:
            result = json.loads(stdout)
        except (ValueError, UnicodeError):
            result = None
        if not isinstance(result, dict) or process.returncode not in ({0, 1} if action == "check" else {0}):
            raise ApiError(409, "S5_RUNNER_REJECTED", f"S5 {action} 未通过，请核对计划、证据和生产配置。")
        return result


@dataclass(frozen=True)
class Handoff:
    row: V13Handoff
    store: ContentStore
    directory: Path
    manifest: dict[str, Any]


async def authorize_handoff(db: AsyncSession, actor: User, row: V13Handoff) -> None:
    require_role(actor, "s5")
    source = await get_import(db, row.import_id)
    imports = {source.id, source.parent_import_id} - {None}
    assigned = await db.scalar(select(V13Assignment.id).join(V13Batch).where(
        V13Batch.import_id.in_(imports), V13Assignment.user_id == actor.id).limit(1))
    if assigned or imports.intersection(await hidden_import_ids(db, actor)):
        raise ApiError(403, "PARTICIPANT_RESTRICTED", "本人曾参与该批或关联材料的核实。")


async def load_handoff(db: AsyncSession, settings: Settings, actor: User, identity: str,
                       runtime: Runtime) -> Handoff:
    from ..api.handoffs_v13 import assert_current_snapshot

    row = await db.get(V13Handoff, identity, populate_existing=True)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "交接批次不存在。")
    await authorize_handoff(db, actor, row)
    store = ContentStore(settings.data_dir / "controlled")
    manifest = store.read_json(row.manifest_ref)
    if (row.status not in SENT or manifest.get("mode") != "formal"
            or manifest.get("formal_credential") is not True):
        raise ApiError(409, "S5_FORMAL_DELIVERY_REQUIRED", "先由 S4 登记正式交接包的发送。")
    deliveries = (await db.scalars(select(V13Delivery).where(V13Delivery.handoff_id == row.id))).all()
    if not any(store.read_json(item.evidence_ref)["destination_ref"] == runtime.receiver for item in deliveries):
        raise ApiError(409, "S5_RECEIVER_MISMATCH", "S4 已登记的接收方与本平台 S5 配置不一致。")
    directory = settings.data_dir / "exports-v13" / str(UUID(row.id))
    try:
        await asyncio.to_thread(verify_package, directory, manifest)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ApiError(409, "S5_HANDOFF_INVALID", "正式七文件、摘要或双标证据核对失败。") from exc
    await assert_current_snapshot(db, store, row, directory, formal=True)
    return Handoff(row, store, directory, manifest)


def make_plan(handoff: Handoff, assignment: dict[str, Any], units: list[dict[str, Any]]) -> dict[str, Any]:
    expected = (handoff.row.snapshot_hash, handoff.row.manifest_ref["sha256"])
    if (assignment.get("snapshot_hash"), assignment.get("manifest_sha256")) != expected:
        raise ApiError(409, "S5_ASSIGNMENT_STALE", "编号映射绑定的 S4 快照或清单摘要不一致。")
    if not units or any(unit.get("dataset") != "QA-D1" for unit in units):
        raise ApiError(409, "S5_DATASET_UNSUPPORTED", "平台首期 S5 入库支持 QA-D1。")
    records = assignment.get("units")
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ApiError(409, "S5_ASSIGNMENT_INVALID", "缺少逐题编号和来源映射。")
    index = {record.get("source_unit_id"): record for record in records}
    if len(index) != len(records) or set(index) != {unit["unit_id"] for unit in units}:
        raise ApiError(409, "S5_ASSIGNMENT_SCOPE", "题号映射必须覆盖正式快照的全部题目且唯一。")
    planned = []
    for unit in units:
        record = index[unit["unit_id"]]
        if record.get("content_revision") != unit["content_revision"]:
            raise ApiError(409, "S5_ASSIGNMENT_STALE", f"{unit['unit_id']} 的映射修订与交接快照不一致。")
        metadata = unit.get("metadata", {})
        gold = unit["gold"]
        planned.append({
            **{key: record.get(key) for key in ("unit_id", "link", "seed_id", "chain")},
            "dataset": "QA-D1", "case": unit["question"], "difficulty": unit["difficulty"],
            "source_type": unit.get("source"), "lang": metadata.get("lang"),
            "domain": metadata.get("domain") or unit.get("domain"),
            "model": metadata.get("generation_model"), "created_at": metadata.get("created_at"),
            **{key: gold[key] for key in ("answer_points", "gold_doc_ids", "gold_spans",
                                         "expected_refusal", "relevance_grades", "ranking_annotations") if key in gold},
            "native_mapping": {"case_id": unit["unit_id"], "unit_revision": unit["content_revision"]},
            "source_file_sha256": handoff.manifest["files"]["units_for_s5.jsonl"]["sha256"],
            "source_record_sha256": unit["content_revision"],
        })
        required = ("unit_id", "link", "seed_id", "chain", "lang", "domain", "model", "created_at")
        missing = [key for key in required if not planned[-1].get(key)]
        if missing:
            raise ApiError(409, "S5_ASSIGNMENT_INCOMPLETE", f"{unit['unit_id']} 缺少真实字段：{', '.join(missing)}")
    return {
        "batch_id": handoff.manifest["business_batch_id"], "dataset": "QA-D1",
        "version": assignment.get("version"), "units": planned,
        **{key: assignment[key] for key in ("previous_version", "change_kind", "retire_unit_ids")
           if key in assignment},
    }


def persisted_plan(handoff: Handoff, runtime: Runtime) -> tuple[Path, dict[str, Any]]:
    try:
        assignment = json_object(runtime.assignments / f"{UUID(handoff.row.id)}.json")
    except FileNotFoundError as exc:
        raise ApiError(409, "S5_ASSIGNMENT_MISSING", "批次负责人尚未登记正式题号、版本及来源。") from exc
    except (OSError, ValueError) as exc:
        raise ApiError(409, "S5_ASSIGNMENT_INVALID", "受控题号映射无法读取。") from exc
    plan = make_plan(handoff, assignment, jsonl(handoff.directory / "units_for_s5.jsonl"))
    identity = canonical_sha256({"handoff": handoff.row.id, "snapshot": handoff.row.snapshot_hash, "plan": plan})
    base = Path("s4-s5") / identity
    plan["delivery_dir"] = (base / "six-files").as_posix()
    return base / "plan.json", plan


def write_plan(runtime: Runtime, relative: Path, plan: dict[str, Any]) -> None:
    path = (runtime.pipeline_root / relative).resolve()
    if not path.is_relative_to(runtime.pipeline_root):
        raise ApiError(409, "S5_PLAN_PATH_INVALID", "计划目录超出 S5 工作目录。")
    if path.is_file() and json_object(path) == plan:
        return
    if path.exists():
        raise ApiError(409, "S5_PLAN_CONFLICT", "冻结的 S5 计划与本次映射不一致。")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(json.dumps(plan, ensure_ascii=False).encode("utf-8"))
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def verify_input_evidence(runtime: Runtime, plan: dict[str, Any], handoff: Handoff) -> None:
    batch_id = plan["batch_id"]
    # The prepare/snapshot CLI validates the batch ID before these paths are used.
    directory = runtime.evidence_dir / batch_id
    s4_path = directory / "s4.json"
    if s4_path.is_file():
        ids = {row["native_mapping"]["case_id"]: row["unit_id"] for row in plan["units"]}
        observed = jsonl(handoff.directory / "observation_units.jsonl")
        expected = {ids[row["unit_id"]] for row in observed}
        signed = json_object(s4_path).get("sampled_unit_ids")
        if not isinstance(signed, list) or any(not isinstance(uid, str) for uid in signed):
            raise ApiError(409, "S5_S4_SAMPLE_INVALID", "S5 签发的 S4 观测题号缺失或格式错误。")
        declared = set(signed)
        full_dual = json_object(handoff.directory / "s4_report.json").get("full_dual") is True
        # The S5 recheck may sample an already verified full-dual population.
        if len(declared) != len(signed) or not (declared <= expected if full_dual else declared == expected):
            raise ApiError(409, "S5_S4_SAMPLE_MISMATCH", "S5 签发的 S4 观测范围与正式交接包不一致。")
    s3_path = directory / "s3.json"
    if s3_path.is_file():
        report = json_object(handoff.directory / "s4_report.json")
        source = handoff.store.read_json(report["batch_identity"]["source_ref"])["s3_report"]
        body = json_object(s3_path)
        results = body.get("candidate_results", [])
        if (not isinstance(results, list) or body.get("candidates") != source["checked"]
                or results.count("pass") != source["passed"]):
            raise ApiError(409, "S5_S3_DENOMINATOR_MISMATCH", "S5 签发的 S3 候选分母或通过数与原报告不一致。")


def file_inventory(root: Path, folder: Path) -> dict[str, str]:
    files = {}
    for name in sorted(DELIVERABLES):
        path = (folder / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ApiError(409, "S5_ARTIFACT_MISSING", "S5 执行器未生成完整六文件。")
        files[name] = sha256_bytes(path)
    return files


def signed_by(runtime: Runtime, receipt: str, signer_file: Path) -> bool:
    """Resume reporting a sign operation whose CLI committed before the job lease ended."""
    database = runtime.state_dir / "s5_receipts.sqlite"
    if not database.is_file():
        return False
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT events.detail FROM events JOIN receipts USING (receipt_id)"
            " WHERE receipts.receipt_id=? AND receipts.state='signed' AND events.event='signed'"
            " ORDER BY events.seq DESC LIMIT 1", (receipt,),
        ).fetchone()
    if not row or not row[0]:
        return False
    event = json.loads(row[0])
    return bool(event.get("signer") == json_object(signer_file).get("signer"))


def ledger_still_released(runtime: Runtime, digest: str, batch_id: str) -> bool:
    if not runtime.ledger_path.is_file():
        return False
    try:
        with closing(sqlite3.connect(runtime.ledger_path.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(
                "SELECT 1 FROM batches WHERE batch_sha256=? AND batch_id=? AND mode='official' AND state='released'",
                (digest, batch_id),
            ).fetchone() is not None
    except sqlite3.Error as exc:
        raise ApiError(409, "S5_LEDGER_UNREADABLE", "暂时无法核对正式台账。") from exc


async def get_job(db: AsyncSession, handoff_id: str, job_id: str) -> Job:
    job = await db.get(Job, job_id)
    if job is None or job.kind != JOB or job.payload.get("handoff_id") != handoff_id:
        raise ApiError(404, "NOT_FOUND", "S5 任务不存在。")
    return job


async def run_release_job(db: AsyncSession, settings: Settings, job: Job) -> dict[str, Any]:
    actor = await db.get(User, job.creator_id)
    if actor is None or not actor.active:
        raise ApiError(403, "S5_ACTOR_DISABLED", "发起账号已停用。")
    runtime = Runtime.load(settings)
    await lock_scope(db, "s5-write:" + str(runtime.ledger_path))
    payload = job.payload
    handoff = await load_handoff(db, settings, actor, payload["handoff_id"], runtime)
    if handoff.row.snapshot_hash != payload["snapshot_hash"]:
        raise ApiError(409, "S5_HANDOFF_STALE", "交接快照已变化。")
    action = payload["operation"]
    plan_path, plan = persisted_plan(handoff, runtime)
    previous = None
    if required := OPERATIONS[action]:
        previous = await get_job(db, handoff.row.id, payload["previous_job_id"])
        if (previous.state != "DONE" or previous.payload["operation"] != required
                or not previous.result or previous.result.get("plan") != plan_path.as_posix()):
            raise ApiError(409, "S5_JOB_PREREQUISITE", "先完成同一冻结计划的上一项 S5 操作。")
    if action in {"sign", "submit"} and handoff.row.status != "S5_ACK":
        raise ApiError(409, "S5_ACK_REQUIRED", "请先登记正式过程包 ACK。")
    if action == "prepare":
        write_plan(runtime, plan_path, plan)
        prepared = runtime.pipeline_root / plan["delivery_dir"]
        if not prepared.exists():
            await runtime.command("prepare", plan_path)
        result = await runtime.command("snapshot", plan_path)
        result["files"] = file_inventory(runtime.pipeline_root, prepared)
    elif action == "check":
        await runtime.command("snapshot", plan_path)
        verify_input_evidence(runtime, plan, handoff)
        result = await runtime.command("check", plan_path)
    else:
        assert previous is not None and previous.result is not None
        await runtime.command("snapshot", plan_path)
        verify_input_evidence(runtime, plan, handoff)
        receipt = previous.result.get("receipt_id")
        if not receipt:
            raise ApiError(409, "S5_RECEIPT_MISSING", "上一项操作缺少可使用的回执。")
        if action == "sign":
            if previous.result.get("release_authorized") is not True:
                raise ApiError(409, "S5_CHECK_BLOCKED", "S5 检查尚未通过。")
            reviewer = runtime.signers.get(actor.person_id)
            if reviewer is None:
                raise ApiError(403, "S5_SIGNER_REQUIRED", "此账号未登记正式 S5 签核权限。")
            if signed_by(runtime, receipt, reviewer):
                result = {"receipt_state": "signed"}
            else:
                result = await runtime.command("sign", plan_path, "--receipt", receipt, "--reviewer-key", str(reviewer))
            if result.get("receipt_state") != "signed":
                raise ApiError(409, "S5_NOT_SIGNED", "S5 未确认正式签核状态。")
        else:
            result = await runtime.command("submit", plan_path, "--receipt", receipt)
            if (result.get("ledger", {}).get("mode"), result.get("ledger", {}).get("state")) != ("official", "released"):
                raise ApiError(409, "S5_LEDGER_NOT_RELEASED", "尚未取得正式入库台账事实。")
            result["files"] = file_inventory(runtime.state_dir, Path(result["published"]))
        result["receipt_id"] = receipt
    if action == "check":
        result["receipt_id"] = (result.get("receipt") or {}).get("receipt_id")
    return {**result, "plan": plan_path.as_posix()}
