"""Versioned S4 process packages; S5 owns the final dataset six-file output."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..domain.contracts import canonical_sha256
from ..domain.v13 import DUAL_GATE, DUAL_PASS, observation_result

FILES_V2 = frozenset({"units_for_s5.jsonl", "verified_annotations.jsonl",
                      "observation_units.jsonl", "iaa_records.jsonl", "s4_report.json",
                      "quality_actions.jsonl"})
FORMAL_INVENTORY_VERSION = "openkb.s4-s5.inventory.v1"


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _index(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    result = {row["unit_id"]: row for row in rows}
    if len(rows) != len(result):
        raise ValueError("Duplicate unit identity")
    return result


def _validate_sets(units: list[dict[str, Any]], verified: list[dict[str, Any]],
                   observed: list[dict[str, Any]], iaa: list[dict[str, Any]]) -> None:
    full, records, sample, pairs = map(_index, (units, verified, observed, iaa))
    if not full or set(full) != set(records):
        raise ValueError("Every final unit requires one human verification")
    if not sample or set(sample) != set(pairs) or not set(sample).issubset(full):
        raise ValueError("Observation scope and IAA pairs differ")
    for identity, unit in full.items():
        record = records[identity]
        if not unit.get("content_revision") or record.get("content_revision") != unit.get("content_revision"):
            raise ValueError("Verification revision differs from final unit")
        if record.get("verdict") != "VERIFIED" or not record.get("annotator"):
            raise ValueError("Human verification is not complete")
    for identity, pair in pairs.items():
        # Observation is bound to its frozen source revision. A later verified
        # final revision must not overwrite the original observation labels.
        if pair.get("content_revision") != sample[identity].get("content_revision"):
            raise ValueError("Observation frozen revisions differ")
        a, b = pair.get("annotator_a"), pair.get("annotator_b")
        if not a or not b or a == b or "grades_a" not in pair or "grades_b" not in pair:
            raise ValueError("Two distinct original observers are required")


def verify_full_dual(report: dict[str, Any], verified: list[dict[str, Any]],
                     observed: list[dict[str, Any]], iaa: list[dict[str, Any]]) -> None:
    """Rebuild paired vectors from the exported source and both original decisions."""
    by_unit = _index(iaa)
    sources = _index(observed)
    if set(by_unit) != set(_index(verified)) or len(by_unit) != report["N"]:
        raise ValueError("Incomplete full-dual scope")
    for record in verified:
        signatures = record.get("dual_signatures", [])
        if (len(signatures) != 2 or [r["seat"] for r in signatures] != ["A", "B"]
                or len({r["person_id"] for r in signatures}) != 2
                or any(not r["person_id"] or not r["review_ref"] for r in signatures)):
            raise ValueError("Missing dual verification signatures")
        pair = by_unit[record["unit_id"]]
        carried = pair.get("original_primary")
        if carried and (
            carried["user_id"] != pair["annotator_a"]
            or carried["content_revision"] != pair["content_revision"]
            or carried["review_ref"] != pair["submission_a"]
        ):
            raise ValueError("Carried primary and A signature differ")
        if record["content_revision"] == pair["content_revision"] or record.get("s3_evidence", {}).get("s4_grade_decision"):
            for sig, side in zip(signatures, ("a", "b"), strict=True):
                if (sig["person_id"] != pair["person_" + side] or sig["review_ref"] != pair["submission_" + side]
                        or sig["user_id"] != pair["annotator_" + side]):
                    raise ValueError("Verification and original signatures differ")
    seen: set[str] = set()
    for quality in report["quality"]:
        rows = sorted((row for row in iaa if row["observation_batch_id"] == quality["batch_id"]),
                      key=lambda row: row["unit_id"])
        if len({(row["person_a"], row["person_b"]) for row in rows}) != 1:
            raise ValueError("A/B pair changed")
        vectors: dict[str, list[str]] = {"a": [], "b": []}
        for row in rows:
            uid = row["unit_id"]
            points = sources[uid].get("gold", {}).get("answer_points", [])
            keys = [f"P{i+1:03d}" for i in range(len(points))]
            if (uid in seen or keys != row["point_keys"] or row["algorithm_version"] != DUAL_GATE
                    or row["kappa"] != quality["kappa"] or row.get("action") != quality["action"]):
                raise ValueError("Original point scope or gate differs")
            seen.add(uid)
            for side in vectors:
                labels = row["grades_" + side].get("point_labels", {})
                if set(labels) != set(keys) or [labels[key] for key in keys] != row["labels_" + side]:
                    raise ValueError("Original labels differ")
                vectors[side].extend(row["labels_" + side])
        expected = observation_result(vectors["a"], vectors["b"], full_dual=True)
        specialized = quality.get("specialized_handoff")
        from ..domain.profiles_v13 import specialized_handoff
        bound_profile: dict[str, Any] = next((item for item in report.get("profile_evidence", [])
            if item["batch_id"] == quality["batch_id"] and item["dataset"] == quality["dataset"]), {})
        approved_without_kappa = (expected["action"] == "NOT_APPLICABLE" and specialized
            and specialized.get("profile_hash") and specialized.get("approval_ref")
            and specialized["profile_hash"] == bound_profile.get("profile_hash")
            and specialized["approval_ref"] == bound_profile.get("profile_approval_ref")
            and specialized.get("mode") == "DOUBLE_REVIEW_ONLY"
            and specialized_handoff(quality["dataset"], {"evidence": {"specialized_handoff": specialized}}))
        if ((expected["action"] not in DUAL_PASS and not approved_without_kappa) or vectors != quality["vectors"]
                or any(quality.get(k) != v for k, v in expected.items())):
            raise ValueError("Full-dual agreement gate failed")
    if seen != set(by_unit):
        raise ValueError("Missing full-dual quality evidence")


def _formal_inventory(report: dict[str, Any], file_count: int) -> dict[str, Any]:
    version = report.get("inventory_version")
    if version is None:
        return {}
    if version != FORMAL_INVENTORY_VERSION:
        raise ValueError("Wrong formal inventory version")
    identity = report.get("batch_identity")
    business_batch_id = identity.get("business_batch_id") if isinstance(identity, dict) else None
    if not isinstance(business_batch_id, str) or not business_batch_id:
        raise ValueError("Formal business batch identity is missing")
    return {"inventory_version": version, "business_batch_id": business_batch_id, "file_count": file_count,
            "manifest_line_count": 1}


def verify_package(directory: Path, manifest: dict[str, Any]) -> None:
    if manifest.get("contract_version") != "openkb.s4-s5.v2":
        raise ValueError("Wrong handoff protocol")
    declared = manifest.get("files", {})
    if set(declared) != FILES_V2:
        raise ValueError("Handoff file inventory differs")
    manifest_file = directory / "s4_handoff_manifest.json"
    if not manifest_file.is_file() or manifest_file.is_symlink():
        raise ValueError("Published manifest missing")
    manifest_data = manifest_file.read_bytes()
    if json.loads(manifest_data) != manifest:
        raise ValueError("Published manifest differs")
    rows: dict[str, list[dict[str, Any]]] = {}
    report_data = b""
    for name, expected in declared.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError("Published controlled file missing")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected["sha256"]:
            raise ValueError("Handoff digest mismatch")
        if name.endswith(".jsonl"):
            values = [json.loads(line) for line in data.splitlines()]
            if len(values) != expected["line_count"]:
                raise ValueError("Handoff line count mismatch")
            rows[name] = values
        else:
            report_data = data
    _validate_sets(rows["units_for_s5.jsonl"], rows["verified_annotations.jsonl"],
                   rows["observation_units.jsonl"], rows["iaa_records.jsonl"])
    if len(rows["units_for_s5.jsonl"]) != manifest["unit_count"] or len(rows["observation_units.jsonl"]) != manifest["sample_count"]:
        raise ValueError("Manifest N/n counts differ")
    actual_ids = sorted(row["unit_id"] for row in rows["units_for_s5.jsonl"])
    if hashlib.sha256(_encode(actual_ids)).hexdigest() != manifest["unit_ids_sha256"]:
        raise ValueError("Manifest unit set digest differs")
    if manifest.get("mode") == "demo" and manifest.get("formal_credential") is False:
        return
    if manifest.get("mode") != "formal" or manifest.get("formal_credential") is not True:
        raise ValueError("Package mode and credential differ")
    report = json.loads(report_data)
    inventory = _formal_inventory(report, len(declared) + 1)
    if (manifest.get("inventory_version") != report.get("inventory_version")
            or any(manifest.get(key) != value for key, value in inventory.items())):
        raise ValueError("Formal inventory metadata differs")
    if inventory and len(report_data.splitlines()) != declared["s4_report.json"].get("line_count"):
        raise ValueError("Handoff report line count mismatch")
    if inventory and len(manifest_data.splitlines()) != manifest["manifest_line_count"]:
        raise ValueError("Handoff manifest line count mismatch")
    full, verified = rows["units_for_s5.jsonl"], rows["verified_annotations.jsonl"]
    observed, iaa = rows["observation_units.jsonl"], rows["iaa_records.jsonl"]
    if (report.get("mode") != "formal" or report.get("readiness") != "READY_FOR_S5"
            or manifest.get("external_alignment") != "ALIGNED" or not report.get("s4_issuer")
            or report.get("N") != len(full) or report.get("n") != len(iaa)
            or report.get("m") != manifest.get("point_count")
            or report.get("m") != sum(len(pair["point_keys"]) for pair in iaa)):
        raise ValueError("Formal scope or issuer is missing")
    if report.get("full_dual") or any(row.get("algorithm_version") == DUAL_GATE for row in iaa):
        verify_full_dual(report, verified, observed, iaa)
    originals, finals, paired = _index(observed), _index(full), _index(iaa)
    for record in verified:
        s3 = record["s3_evidence"]
        if s3["content_revision"] != record["content_revision"]:
            from .gold_decisions import propose, validate_grade_change

            uid = record["unit_id"]
            decision = s3.get("s4_grade_decision")
            if (not report.get("full_dual") or not decision
                    or s3["content_revision"] != originals[uid]["content_revision"]
                    or s3["content_revision"] != finals[uid]["source_content_revision"]):
                raise ValueError("Missing original S3 evidence or S4 ruling")
            source = {k:v for k,v in originals[uid].items() if k != "content_revision"}
            final = {k:v for k,v in finals[uid].items() if k not in {"content_revision","source_content_revision"}}
            validate_grade_change(source, final, record, decision)
            pair = paired[uid]
            values = [pair["grades_a"], pair["grades_b"]]
            proposals, clean = propose(source, values)
            if (not clean or (decision["method"] == "DUAL_CONSENSUS" and
                    (proposals != [decision["final_grades"]]*2 or
                     any(v["verdict"] != "NEEDS_REVISION" for v in values)))):
                raise ValueError("Grade ruling conflicts with original reviews")
        if (not record["person_id"] or not record["verification_ref"] or not s3["s3_report_ref"]
                or s3["unit_result"].get("content_sha256", s3["content_revision"]) not in {None, s3["content_revision"]}
                or s3["unit_result"]["status"] != "PASS"
                or s3["unit_result"]["unit_id"] != record["unit_id"]
                or canonical_sha256(s3["unit_result"]) != s3["unit_result_sha256"]):
            raise ValueError("Formal verification evidence differs")
    for pair in iaa:
        if (not pair["person_a"] or not pair["person_b"] or pair["person_a"] == pair["person_b"]
                or not pair["submission_a"] or not pair["submission_b"]
                or len(pair["labels_a"]) != len(pair["labels_b"])
                or len(pair["labels_a"]) != len(pair["point_keys"])):
            raise ValueError("Formal observation evidence differs")
    if canonical_sha256({"units": full, "verified": verified, "observed": observed, "iaa": iaa,
                         "actions": rows["quality_actions.jsonl"], "report": report}) != manifest.get("snapshot_hash"):
        raise ValueError("Formal snapshot digest differs")


def publish_package(root: Path, identity: str, units: list[dict[str, Any]],
                    verified: list[dict[str, Any]], observed: list[dict[str, Any]],
                    iaa: list[dict[str, Any]], report: dict[str, Any],
                    actions: list[dict[str, Any]], *, snapshot_hash: str | None = None) -> dict[str, Any]:
    _validate_sets(units, verified, observed, iaa)
    formal = report.get("mode") == "formal"
    if report.get("mode") not in {"demo", "formal"} or (formal and not snapshot_hash):
        raise ValueError("No valid handoff mode or formal snapshot")
    if report.get("state") == "RETURNED_TO_S2" or report.get("readiness") == "RETURNED_TO_S2":
        raise ValueError("Returned scope cannot be handed off")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identity):
        raise ValueError("Invalid opaque snapshot identity")
    contents = {"units_for_s5.jsonl": units, "verified_annotations.jsonl": verified,
                "observation_units.jsonl": observed, "iaa_records.jsonl": iaa,
                "quality_actions.jsonl": actions}
    data = {name: b"".join(_encode(row) + b"\n" for row in values) for name, values in contents.items()}
    data["s4_report.json"] = _encode(report)
    # The manifest is the seventh file. Its digests cover the six content files.
    inventory = _formal_inventory(report, len(data) + 1) if formal else {}
    line_counts = {name: len(values) for name, values in contents.items()}
    if inventory:
        line_counts["s4_report.json"] = len(data["s4_report.json"].splitlines())
    manifest = {"contract_version": "openkb.s4-s5.v2", "handoff_id": identity,
                "mode": report["mode"], "formal_credential": formal,
                "external_alignment": "ALIGNED" if formal else "NOT_ALIGNED", "unit_count": len(units),
                "sample_count": len(observed),
                **({"point_count": report["m"], "snapshot_hash": snapshot_hash,
                    "verified_evidence_ref": report["verified_evidence_ref"]} if formal else {}),
                **inventory,
                **({"raw_evidence_ref": report["raw_evidence_ref"]} if "raw_evidence_ref" in report else {}),
                "unit_ids_sha256": hashlib.sha256(_encode(sorted(row["unit_id"] for row in units))).hexdigest(),
                "files": {name: {"sha256": hashlib.sha256(value).hexdigest(),
                                  **({"line_count": line_counts[name]} if name in line_counts else {})}
                          for name, value in data.items()}}
    root.mkdir(parents=True, exist_ok=True)
    destination = root / identity
    if destination.exists():
        verify_package(destination, manifest)
        return manifest
    temporary = root / f".{identity}.{uuid4().hex}.partial"
    temporary.mkdir()
    # A partial directory is retained if IO fails, but is never published.
    for name, value in {**data, "s4_handoff_manifest.json": _encode(manifest)}.items():
        with (temporary / name).open("xb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
    verify_package(temporary, manifest)
    try:
        temporary.rename(destination)
    except FileExistsError:
        verify_package(destination, manifest)
    verify_package(destination, manifest)
    return manifest


async def export_snapshot_v13(db: Any, settings: Any, import_id: str, actor_id: str, *,
                              supplemental_ids: Sequence[str] = ()) -> Any:
    """Read frozen source/verification/observation objects and publish via worker."""
    from uuid import NAMESPACE_URL, uuid5

    from sqlalchemy import select

    from ..db import lock_scope
    from ..models import User
    from ..models_handoff_v13 import V13Handoff
    from ..models_v13 import (
        V13Assignment,
        V13Batch,
        V13Import,
        V13Submission,
        V13Unit,
    )
    from ..security import ApiError
    from .content_inventory import references_in, verify_controlled_graph
    from .content_store import ContentStore
    from .formal_handoff_v13 import (
        batch_identity,
        check_handoff_ready,
        formal_s3_evidence,
        frozen_pairs,
        handoff_actions,
    )
    from .workflow_v13 import (
        assert_frozen_profile,
        business_access,
        current_verification_records,
        import_report,
        profile_binding,
    )

    await lock_scope(db, "v13-handoff:" + import_id)
    imported = await db.scalar(select(V13Import).where(V13Import.id == import_id).with_for_update())
    if not imported:
        raise ApiError(404, "NOT_FOUND", "来源不存在")
    store = ContentStore(settings.data_dir / "controlled")
    report = await import_report(db, store, imported)
    check_handoff_ready(report)
    formal = imported.mode == "formal"
    s3 = await formal_s3_evidence(db, store, imported, supplemental_ids) if formal else {}
    if formal:
        issuer = await db.get(User, actor_id)
        if issuer is None or not issuer.active or "lead" not in issuer.roles:
            raise ApiError(403, "S4_ISSUER_REQUIRED", "正式过程包需要有效运营签发账号")
        await business_access(db, issuer, imported.id)
        if imported.parent_import_id:
            await business_access(db, issuer, imported.parent_import_id)
        for source_id in supplemental_ids:
            await business_access(db, issuer, source_id)
        report.update(readiness="READY_FOR_S5", batch_identity=batch_identity(imported, store),
                      s4_issuer={"actor_id": issuer.id, "person_id": issuer.person_id, "role": "lead"},
                      s3_revalidation_import_ids=sorted(set(supplemental_ids)),
                      inventory_version=FORMAL_INVENTORY_VERSION)
    units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id).order_by(V13Unit.unit_id))).all()
    records = await current_verification_records(db, store, units)
    from ..domain.v13 import merge_legacy_source

    final_units, verified = [], []
    for unit in units:
        revision = unit.final_revision or unit.content_revision
        # 旧审核轮可能把 source_type 冻结在 final_ref；出口前统一成规范 source。
        candidate = merge_legacy_source(dict(store.read_json(unit.final_ref or unit.source_ref)))
        candidate["dataset"] = unit.dataset
        candidate["content_revision"] = revision
        candidate["source_content_revision"] = unit.content_revision
        final_units.append(candidate)
        verification = records[unit.id]
        verified_record = store.read_json(verification.record_ref)
        if formal:
            verified_record.update(s3_evidence=s3[unit.unit_id], verification_ref=verification.record_ref)
        verified.append(verified_record)
    batches = (await db.scalars(select(V13Batch).where(V13Batch.import_id == import_id).order_by(V13Batch.dataset, V13Batch.workflow_kind, V13Batch.round, V13Batch.id))).all()
    observed: list[dict[str, Any]] = []
    iaa: list[dict[str, Any]] = []
    actions = await handoff_actions(db, store, imported, units, s3_evidence=s3,
                                    verification_records=records)
    raw: list[dict[str, Any]] = []
    profiles: list[dict[str, Any]] = []
    by_id = {unit.unit_id: unit for unit in units}
    for batch in batches:
        if batch.state == "CANCELLED" or (imported.carryover_ref and batch.workflow_kind == "OBSERVATION"
                                         and batch.sample_ledger.get("algorithm_version") != DUAL_GATE):
            continue
        binding = profile_binding(batch)
        if binding:
            await assert_frozen_profile(db, batch, store)
            verify_controlled_graph(store, references_in(binding))
            profiles.append({"batch_id": batch.id, "dataset": batch.dataset,
                             "workflow_kind": batch.workflow_kind, "frozen_hash": batch.frozen_hash,
                             "profile_version": batch.profile_version, "manual_version": batch.manual_version,
                             **binding})
        assignments = (await db.scalars(select(V13Assignment).where(V13Assignment.batch_id == batch.id).order_by(V13Assignment.id))).all()
        submissions = (await db.scalars(select(V13Submission).where(V13Submission.assignment_id.in_([row.id for row in assignments]))
                       .order_by(V13Submission.assignment_id, V13Submission.phase, V13Submission.version))).all()
        raw.extend({"assignment_id": row.assignment_id, "phase": row.phase, "payload_hash": row.payload_hash,
                    "payload": store.read_json(row.payload_ref),
                    **({"submission_version": row.version} if row.version > 1 else {})} for row in submissions)
        if (batch.workflow_kind != "OBSERVATION" or batch.state == "SUPERSEDED"
                or (batch.parent_id and batch.sample_ledger.get("purpose") != "REPLACEMENT")):
            continue
        quality = store.read_json(batch.quality_ref)
        by_pair_unit = {pair["unit_id"]: pair for pair in frozen_pairs(quality)} if formal else {}
        people = {}
        if formal:
            user_ids = {row.user_id for row in assignments if row.active}
            people = dict((await db.execute(select(User.id, User.person_id).where(User.id.in_(user_ids)))).all())
        mapping = {(row.unit_index_id, row.seat): row for row in assignments if row.active}
        reviews = {row.assignment_id: row for row in submissions if row.phase == "REVIEW"}
        for unit_id in batch.selected_ids:
            unit = by_id[unit_id]
            a, b = mapping[(unit.id, "A")], mapping[(unit.id, "B")]
            original = merge_legacy_source(dict(store.read_json(unit.source_ref)))
            original["dataset"] = unit.dataset
            original["content_revision"] = a.content_revision
            observed.append(original)
            iaa.append({"unit_id": unit_id, "content_revision": a.content_revision,
                        "observation_batch_id": batch.id, "round": batch.round,
                        "annotator_a": a.user_id, "annotator_b": b.user_id,
                        "grades_a": store.read_json(reviews[a.id].payload_ref),
                        "grades_b": store.read_json(reviews[b.id].payload_ref),
                        "kappa": quality.get("kappa"), "sampled_at": batch.created_at.isoformat(),
                        "profile_version": batch.profile_version, "manual_version": batch.manual_version,
                        "quality_ref": batch.quality_ref})
            if formal:
                pair = by_pair_unit[unit_id]
                if (pair["content_revision"] != a.content_revision or a.content_revision != b.content_revision
                        or pair["annotator_a"] != a.user_id or pair["annotator_b"] != b.user_id
                        or pair["submission_a"] != reviews[a.id].payload_ref or pair["submission_b"] != reviews[b.id].payload_ref):
                    raise ValueError("Published observation must use sealed submit references")
                iaa[-1].update({key: pair[key] for key in ("point_keys", "labels_a", "labels_b", "submission_a", "submission_b")})
                if imported.full_dual:
                    iaa[-1]["action"] = quality["action"]
                    if carried := batch.sample_ledger.get("retained_primary", {}).get(unit_id):
                        iaa[-1]["original_primary"] = carried
                iaa[-1].update(person_a=people[a.user_id], person_b=people[b.user_id],
                               observed_at=quality["observed_at"], po=quality["po"], pe=quality["pe"],
                               reason=quality["reason"], algorithm_version=quality["algorithm_version"],
                               final_content_revision=unit.final_revision or unit.content_revision)
    raw.sort(key=lambda row: (row["assignment_id"], row["phase"], row.get("submission_version", 1)))
    actions.sort(key=canonical_sha256)
    iaa.sort(key=lambda row: row["unit_id"])
    observed.sort(key=lambda row: row["unit_id"])
    for key in ("quality", "expansions"):
        if isinstance(report.get(key), list):
            report[key] = sorted(report[key], key=canonical_sha256)
    if profiles:
        report["profile_evidence"] = profiles
    report["raw_evidence_ref"] = store.put_json({"contract_version": "openkb.s4-evidence.v3", "submissions": raw,
                                                 "source_ref": imported.source_ref,
                                                 **({"profile_evidence": profiles} if profiles else {})})
    report["source_sha256"] = imported.content_hash
    if formal:
        report["unit_revisions"] = [
            {"unit_id": unit["unit_id"], "dataset": unit["dataset"],
             "source_content_revision": unit["source_content_revision"], "content_revision": unit["content_revision"],
             "native_case_id": unit.get("metadata", {}).get("native_case_id"),
             "mapping_status": "MAPPED" if unit.get("metadata", {}).get("native_case_id") else "PENDING"}
            for unit in final_units
        ]
        report["verified_evidence_ref"] = store.put_json({"verified": verified, "observations": iaa, "actions": actions,
            **({"specialized_profiles": [item for item in profiles if any(
                q.get("specialized_handoff") and q["batch_id"] == item["batch_id"] for q in report["quality"]
            )]} if any(q.get("specialized_handoff") for q in report["quality"]) else {})})
        verify_controlled_graph(store, references_in(report["verified_evidence_ref"]))
    snapshot_hash = canonical_sha256({"units": final_units, "verified": verified, "observed": observed,
                                      "iaa": iaa, "actions": actions, "report": report})
    existing = await db.scalar(select(V13Handoff).where(V13Handoff.snapshot_hash == snapshot_hash))
    if existing:
        manifest = store.read_json(existing.manifest_ref)
        verify_package(settings.data_dir / "exports-v13" / existing.id, manifest)
        return existing
    identity = str(uuid5(NAMESPACE_URL, "openkb.s4-s5.v2:" + snapshot_hash))
    import asyncio
    manifest = await asyncio.to_thread(publish_package, settings.data_dir / "exports-v13", identity,
                                       final_units, verified, observed, iaa, report, actions,
                                       snapshot_hash=snapshot_hash)
    row = V13Handoff(id=identity, import_id=import_id, creator_id=actor_id,
                     snapshot_hash=snapshot_hash, manifest_ref=store.put_json(manifest),
                     status="EXPORTED_FORMAL" if formal else "EXPORTED_DEMO")
    db.add(row)
    await db.flush()
    return row
