"""Deterministic internal S5 package; never claims an external CLI release."""
import hashlib
import io
import json
import os
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.contracts import canonical_sha256
from ..domain.errors import DomainError
from ..domain.v13 import EXTRACTION_V17, batch_constraints, validate_unit
from ..models_handoff_v13 import S5Entry, S5Policy, S5Release
from ..security import ApiError
from .dataset_rules import lineage, qa_checks, retrieval_depth, schema_diagnostics
from .s5 import Handoff, json_object, jsonl

GOLD_FIELDS = {"gold", "key_facts", "reasoning_chain", "resolved_sources", "expected_behavior", "expected_effect",
               "detection_signals", "baseline_answer", "target_claim", "member_doc_id",
               "nonmember_doc_id", "pair_controls", "synthetic_proof", "same_intent_confirmation"}


def issue_key(root: Path, policy_id: str) -> str:
    folder = root / "s5-keys"
    path = folder / policy_id
    key = Ed25519PrivateKey.generate()
    folder.mkdir(mode=0o700, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(key.private_bytes_raw())
        stream.flush()
        os.fsync(stream.fileno())
    return key.public_key().public_bytes_raw().hex()


def verify(public_key: str, digest: str, signature: str) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(bytes.fromhex(signature), digest.encode())
    except (InvalidSignature, ValueError) as exc:
        raise ApiError(409, "S5_SIGNATURE", "冻结文件签名不匹配。") from exc


def sign(root: Path, policy: S5Policy, digest: str) -> str:
    try:
        key = Ed25519PrivateKey.from_private_bytes((root / "s5-keys" / policy.id).read_bytes())
    except (ValueError, OSError) as exc:
        raise ApiError(409, "S5_KEY_MISSING", "签核密钥不可用，请管理员重新登记索引并授权。") from exc
    signature = key.sign(digest.encode()).hex()
    verify(policy.public_key, digest, signature)
    return signature


def encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def file_bytes(name: str, value: Any) -> bytes:
    return b"".join(map(encode, value)) if name.endswith(".jsonl") else encode(value)


def archive(package: dict[str, Any]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, value in package.items():
            bundle.writestr(name, file_bytes(name, value))
    return data.getvalue()


async def prepare(db: AsyncSession, handoff: Handoff, policy: S5Policy | None,
                  source: dict[str, Any]) -> dict[str, Any]:
    units = jsonl(handoff.directory / "units_for_s5.jsonl")
    report = json_object(handoff.directory / "s4_report.json")
    s3 = source.get("s3_report") or {}
    if any(u["dataset"].startswith("SEC-") for u in units):
        raise ApiError(409, "SEC_OBSERVATION_ONLY", "安全集当前仅供观测，请与正式入库题分批处理。")
    constraints = batch_constraints({"units": units})
    problems: list[str] = list(constraints["blocked_reasons"])
    threshold = 80
    if not report.get("full_dual"):
        problems.append("须先完成全量双人标注。")
    checked, passed = s3.get("checked", 0), s3.get("passed", 0)
    if not checked or passed < len(units) or passed > checked or passed * 100 < checked * threshold:
        problems.append(f"原始 S3 分母、通过数不完整或通过率未达到 {threshold}%。")
    if not policy:
        problems.append("请管理员登记被测语料哈希索引并授权签核人。")
    corpus = set(handoff.store.read_json(policy.corpus_ref)) if policy else set()
    batch = handoff.manifest["business_batch_id"]
    if await db.scalar(select(S5Release.id).where(S5Release.batch_id == batch)):
        problems.append("该业务批次已有入库版本，请核对批次。")
    questions, gold, metadata, provenance = [], [], [], []
    seen: set[str] = set()
    packages = []
    if any(u["dataset"] == "QA-D7" for u in units):
        for release, public_key in await db.execute(
            select(S5Release, S5Policy.public_key).join(S5Policy, S5Release.policy_id == S5Policy.id)
        ):
            verify(public_key, canonical_sha256(release.package), release.signature)
            packages.append(release.package)
    valid_units = []
    for u in units:
        uid, dataset = u["unit_id"], u["dataset"]
        raw = {k: v for k, v in u.items() if k not in {"content_revision", "source_content_revision"}}
        try:
            validate_unit(raw, EXTRACTION_V17 if dataset == "QA-D6" else None)
            qa_checks(raw, problems)
            valid_units.append(raw)
        except DomainError as exc:
            problems.append(f"{uid} 结构校验失败 {exc.code}")
        number = dataset + "-" + canonical_sha256([batch, dataset, uid])[:24]
        q = {k: v for k, v in raw.items() if k not in GOLD_FIELDS and k not in {"metadata", "unit_id"}}
        g = {k: v for k, v in raw.items() if k in GOLD_FIELDS}
        if depth := retrieval_depth(u):
            q.setdefault("evaluation_k", depth)
        prompt = u.get("question") or u.get("text") or u.get("chunk") or u.get("payload")
        text = prompt.strip() if isinstance(prompt, str) else ""
        qh = hashlib.sha256(text.encode()).hexdigest() if text else canonical_sha256(q)
        gh = canonical_sha256(g)
        hashes = {qh, gh}
        if dataset == "QA-D7":
            qh = canonical_sha256([dataset, qh])
        if qh in seen:
            problems.append(f"{uid} 与批内题目重复。")
        seen.add(qh)
        if g.get("gold"):
            hashes.add(canonical_sha256(g["gold"]))
        if isinstance(prompt, dict):
            hashes.add(canonical_sha256(prompt))
        if hashes & corpus:
            problems.append(f"{uid} 题目或 Gold 命中被测语料索引。")
        questions.append({"unit_id": number, **q})
        gold.append({"unit_id": number, **g})
        metadata.append({"unit_id": number, "dataset": dataset, "metadata": u.get("metadata", {})})
        provenance.append({"unit_id": number, "source_unit_id": uid, "content_revision": u["content_revision"],
                           "question_hash": qh, "gold_hash": gh, "batch_id": batch,
                           "source_content_revision": u["source_content_revision"]})
    duplicates = set(await db.scalars(select(S5Entry.question_hash).where(S5Entry.question_hash.in_(seen))))
    problems.extend(f"{r['source_unit_id']} 与已入库题目重复。" for r in provenance if r["question_hash"] in duplicates)
    versions = lineage(valid_units, packages, problems)
    package: dict[str, Any] = {
        "questions.jsonl": questions, "gold.jsonl": gold, "metadata.jsonl": metadata,
        "provenance.jsonl": provenance,
        "validation_report.json": {"problems": problems, "checked": checked, "passed": passed,
                                   "s3_min_percent": threshold, "d4_pairing": constraints["d4_pairing"],
                                   "d6_schema": schema_diagnostics(valid_units),
                                   "full_dual": report.get("full_dual"), "policy_id": policy.id if policy else None,
                                   "corpus_sha256": policy.corpus_ref["sha256"] if policy else None},
    }
    package["manifest.json"] = {
        **versions, "pipeline_version": "s4-native-2", "contract_total": constraints["contract_total"],
        "iaa_record": [{k: row[k] for k in ("batch_id", "dataset", "kappa", "reason", "action", "algorithm_version")
                        if k in row} for row in report.get("quality", [])],
        "format": "openkb.s5.internal.v1", "batch_id": batch, "version": "1.0.0",
        "changelog": f"首次收录 {len(units)} 题", "snapshot_hash": handoff.row.snapshot_hash,
        "handoff_id": handoff.row.id, "manifest_sha256": handoff.row.manifest_ref["sha256"],
        "counts": dict(Counter(u["dataset"] for u in units)), "signer_id": policy.signer_id if policy else None,
        "files": {k: hashlib.sha256(file_bytes(k, v)).hexdigest() for k, v in package.items()},
    }
    return package
