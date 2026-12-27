"""Fail-closed pre-evaluation verification for unified corpus & KB doc-id mapping.

Implements the dataset-team unified evaluation protocol (2026-12-26):
- Dataset team supplies a standard corpus pack, S5-signed formal question set,
  ``corpus_version``, ``corpus_sha256``, ``qa_sha256``, gold document mapping,
  and ``S5_ACCEPTED`` sign-off metadata.
- Each target KB adapter (FastGPT, SKS, or a client-designated open-source KB)
  imports the identical corpus into an isolated test KB and returns a
  ``kb-import-receipt/v1`` manifest containing its ``doc_id_mapping``
  (``gold_doc_id -> kb_doc_id``) and import counts.
- This module verifies integrity, SHA-256 alignment, S5 sign-off, gold-doc
  coverage, many-to-one mapping collisions, 200-sample lamp eligibility
  (seamlessly handling both 119-question observation and 460-question formal
  expansion), and cross-KB horizontal comparability before evaluation starts.

All checks are offline, read-only, deterministic, and fail-closed.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DATASET_MANIFEST_SCHEMA = "dataset-pack-manifest/v1"
KB_RECEIPT_SCHEMA = "kb-import-receipt/v1"
REPORT_SCHEMA = "corpus-import-verification-report/v1"
LAMP_MIN_SAMPLE_SIZE = 200

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLACEHOLDER_MARKERS = ("<", ">", "REPLACE_", "TODO", "TBD", "待提供", "待补充", "待确认")

EXIT_CODES: dict[str, int] = {
    "READY_FORMAL": 0,
    "READY_OBSERVATION": 0,
    "NOT_CONFIGURED": 2,
    "INVALID_MANIFEST": 3,
    "VERIFICATION_FAILED": 4,
    "OBSERVATION_ONLY_BLOCKED": 4,
}


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _is_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return any(marker in value for marker in _PLACEHOLDER_MARKERS)
    return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_strings(values: Sequence[str]) -> str:
    payload = "\n".join(sorted(values)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load_json_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"文件不存在: {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return None, f"JSON 解析失败 ({path.name}): {exc}"
    if not isinstance(raw, dict):
        return None, f"顶层结构必须为 JSON 对象 ({path.name})"
    return raw, None


def _resolve_relative_path(raw_path: str, base_dir: Path | None) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute() or base_dir is None:
        return candidate
    return (base_dir / candidate).resolve()


def _extract_questions_from_jsonl(qa_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    questions: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        lines = qa_path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        return [], [f"读取 qa_path 失败: {exc}"]
    for idx, line in enumerate(lines, start=1):
        text = line.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
        except ValueError as exc:
            errors.append(f"qa.jsonl 第 {idx} 行 JSON 非法: {exc}")
            continue
        if not isinstance(row, dict):
            errors.append(f"qa.jsonl 第 {idx} 行不是对象")
            continue
        qid = str(row.get("question_id") or row.get("id") or row.get("unit_id") or f"line-{idx}").strip()
        raw_golds = row.get("gold_doc_ids") or row.get("gold_docs") or []
        if not isinstance(raw_golds, list):
            errors.append(f"题目 {qid} 的 gold_doc_ids 必须是列表")
            continue
        golds = [str(g).strip() for g in raw_golds if str(g).strip()]
        questions.append({"question_id": qid, "gold_doc_ids": golds})
    return questions, errors


def _validate_dataset_manifest(
    manifest: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    missing_prereqs: list[str] = []
    validation_errors: list[str] = []
    verification_errors: list[str] = []

    schema = manifest.get("schema")
    if schema != DATASET_MANIFEST_SCHEMA:
        validation_errors.append(f"dataset manifest schema 必须为 {DATASET_MANIFEST_SCHEMA!r}")

    required_str_fields = (
        "dataset_id",
        "dataset_version",
        "qa_sha256",
        "corpus_version",
        "corpus_sha256",
    )
    cleaned: dict[str, str] = {}
    for field in required_str_fields:
        val = manifest.get(field)
        if not isinstance(val, str) or not val.strip():
            missing_prereqs.append(f"dataset_manifest.{field}")
        elif _is_placeholder(val):
            missing_prereqs.append(f"dataset_manifest.{field} (占位符未填写)")
        else:
            cleaned[field] = val.strip()

    for sha_field in ("qa_sha256", "corpus_sha256"):
        if sha_field in cleaned and not _HEX64_RE.match(cleaned[sha_field]):
            validation_errors.append(f"dataset_manifest.{sha_field} 必须为 64 位十六进制 SHA-256")

    signoff = manifest.get("s5_signoff")
    if not isinstance(signoff, Mapping):
        missing_prereqs.append("dataset_manifest.s5_signoff")
        signoff_status = ""
    else:
        raw_status = signoff.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip() or _is_placeholder(raw_status):
            missing_prereqs.append("dataset_manifest.s5_signoff.status")
            signoff_status = ""
        else:
            signoff_status = raw_status.strip()
            if signoff_status != "S5_ACCEPTED":
                verification_errors.append(
                    f"S5 签核状态未通过: {signoff_status!r}（仅允许 'S5_ACCEPTED'）"
                )
        release_ids = signoff.get("release_ids")
        if release_ids is not None:
            if not isinstance(release_ids, list) or not release_ids:
                validation_errors.append("dataset_manifest.s5_signoff.release_ids 若提供则必须为非空列表")
            elif any(_is_placeholder(item) for item in release_ids):
                missing_prereqs.append("dataset_manifest.s5_signoff.release_ids (占位符未填写)")

    questions: list[dict[str, Any]] = []
    gold_docs: set[str] = set()
    qa_path_raw = manifest.get("qa_path")
    inline_questions = manifest.get("questions")
    inline_gold_docs = manifest.get("gold_documents")

    if isinstance(qa_path_raw, str) and qa_path_raw.strip():
        if _is_placeholder(qa_path_raw):
            missing_prereqs.append("dataset_manifest.qa_path (占位符未填写)")
        else:
            qa_path = _resolve_relative_path(qa_path_raw.strip(), base_dir)
            if not qa_path.is_file():
                verification_errors.append(f"qa_path 文件不存在: {qa_path}")
            else:
                actual_qa_sha = _sha256_file(qa_path)
                expected_qa_sha = cleaned.get("qa_sha256", "").lower()
                if expected_qa_sha and actual_qa_sha.lower() != expected_qa_sha:
                    verification_errors.append(
                        f"qa_path 文件 SHA-256 不一致: expected={expected_qa_sha[:16]} actual={actual_qa_sha[:16]}"
                    )
                loaded_q, q_errs = _extract_questions_from_jsonl(qa_path)
                validation_errors.extend(q_errs)
                questions.extend(loaded_q)
    else:
        # P0-3：正式题卷 JSONL 路径必需；禁止仅靠内联题目声明绕过真实题卷 SHA 核验。
        missing_prereqs.append("dataset_manifest.qa_path（正式题卷 JSONL 路径必需，禁止仅靠内联题目声明）")

    if isinstance(inline_questions, list):
        for idx, item in enumerate(inline_questions, start=1):
            if not isinstance(item, Mapping):
                validation_errors.append(f"questions[{idx}] 必须为对象")
                continue
            qid = str(item.get("question_id") or item.get("id") or f"q-{idx}").strip()
            if _is_placeholder(qid):
                missing_prereqs.append(f"questions[{idx}].question_id (占位符未填写)")
                continue
            raw_golds = item.get("gold_doc_ids")
            if not isinstance(raw_golds, list):
                validation_errors.append(f"题目 {qid} 缺少列表字段 gold_doc_ids")
                continue
            golds: list[str] = []
            for g in raw_golds:
                gs = str(g).strip()
                if _is_placeholder(gs):
                    missing_prereqs.append(f"questions[{idx}].gold_doc_ids (占位符未填写)")
                elif gs:
                    golds.append(gs)
            questions.append({"question_id": qid, "gold_doc_ids": golds})

    if isinstance(inline_gold_docs, list):
        for g in inline_gold_docs:
            gs = str(g).strip()
            if _is_placeholder(gs):
                missing_prereqs.append("dataset_manifest.gold_documents (占位符未填写)")
            elif gs:
                gold_docs.add(gs)

    # P0-3：corpus_sha256 声明必须配真实语料文件 corpus_path 核验，禁止仅凭声明判定通过。
    corpus_path_raw = manifest.get("corpus_path")
    if isinstance(corpus_path_raw, str) and corpus_path_raw.strip():
        if _is_placeholder(corpus_path_raw):
            missing_prereqs.append("dataset_manifest.corpus_path (占位符未填写)")
        else:
            corpus_path = _resolve_relative_path(corpus_path_raw.strip(), base_dir)
            if not corpus_path.is_file():
                verification_errors.append(f"corpus_path 文件不存在: {corpus_path}")
            else:
                actual_corpus_sha = _sha256_file(corpus_path)
                expected_corpus_sha = cleaned.get("corpus_sha256", "").lower()
                if expected_corpus_sha and actual_corpus_sha.lower() != expected_corpus_sha:
                    verification_errors.append(
                        f"corpus_path 文件 SHA-256 不一致: "
                        f"expected={expected_corpus_sha[:16]} actual={actual_corpus_sha[:16]}"
                    )
    else:
        if cleaned.get("corpus_sha256"):
            verification_errors.append(
                "corpus_sha256 未提供 corpus_path 无法核验真实语料，禁止仅凭声明判定通过"
            )

    for q in questions:
        gold_docs.update(q["gold_doc_ids"])

    if not questions and not gold_docs and not missing_prereqs:
        missing_prereqs.append("dataset_manifest.questions / qa_path / gold_documents (至少提供其一)")

    return {
        "cleaned": cleaned,
        "s5_status": signoff_status,
        "questions": questions,
        "gold_docs": sorted(gold_docs),
        "missing_prerequisites": sorted(set(missing_prereqs)),
        "validation_errors": validation_errors,
        "verification_errors": verification_errors,
    }


def _verify_single_kb_receipt(
    receipt: Mapping[str, Any],
    dataset_info: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
    min_sample_size: int = LAMP_MIN_SAMPLE_SIZE,
) -> dict[str, Any]:
    missing_prereqs: list[str] = []
    validation_errors: list[str] = []
    verification_errors: list[str] = []
    warnings: list[str] = []

    if receipt.get("schema") != KB_RECEIPT_SCHEMA:
        validation_errors.append(f"kb receipt schema 必须为 {KB_RECEIPT_SCHEMA!r}")

    required_str_fields = (
        "target_id",
        "kb_type",
        "corpus_version",
        "corpus_sha256",
        "kb_version_hash",
    )
    cleaned: dict[str, str] = {}
    for field in required_str_fields:
        val = receipt.get(field)
        if not isinstance(val, str) or not val.strip():
            missing_prereqs.append(f"kb_receipt.{field}")
        elif _is_placeholder(val):
            missing_prereqs.append(f"kb_receipt.{field} (占位符未填写)")
        else:
            cleaned[field] = val.strip()

    if "corpus_sha256" in cleaned and not _HEX64_RE.match(cleaned["corpus_sha256"]):
        validation_errors.append("kb_receipt.corpus_sha256 必须为 64 位十六进制 SHA-256")

    imported_count = receipt.get("imported_doc_count")
    failed_count = receipt.get("failed_doc_count", 0)
    if not isinstance(imported_count, int) or isinstance(imported_count, bool) or imported_count < 0:
        validation_errors.append("kb_receipt.imported_doc_count 必须为非负整数")
        imported_count = 0
    if not isinstance(failed_count, int) or isinstance(failed_count, bool) or failed_count < 0:
        validation_errors.append("kb_receipt.failed_doc_count 必须为非负整数")
        failed_count = 0

    mapping_raw = receipt.get("doc_id_mapping")
    mapping_path_raw = receipt.get("doc_id_mapping_path")
    doc_map: dict[str, str] = {}
    if isinstance(mapping_path_raw, str) and mapping_path_raw.strip():
        if _is_placeholder(mapping_path_raw):
            missing_prereqs.append("kb_receipt.doc_id_mapping_path (占位符未填写)")
        else:
            mpath = _resolve_relative_path(mapping_path_raw.strip(), base_dir)
            loaded_map, err = _load_json_file(mpath)
            if err or loaded_map is None:
                verification_errors.append(err or f"读取 doc_id_mapping_path 失败: {mpath}")
            else:
                mapping_raw = loaded_map

    if isinstance(mapping_raw, Mapping):
        for k, v in mapping_raw.items():
            ks = str(k).strip()
            vs = str(v).strip() if v is not None else ""
            if _is_placeholder(ks) or _is_placeholder(vs):
                missing_prereqs.append("kb_receipt.doc_id_mapping (包含占位符)")
                continue
            if ks and vs:
                doc_map[ks] = vs
    elif not missing_prereqs and not verification_errors:
        missing_prereqs.append("kb_receipt.doc_id_mapping / doc_id_mapping_path")

    if missing_prereqs:
        return {
            "target_id": cleaned.get("target_id") or str(receipt.get("target_id") or ""),
            "kb_type": cleaned.get("kb_type") or str(receipt.get("kb_type") or ""),
            "status": "NOT_CONFIGURED",
            "missing_prerequisites": sorted(set(missing_prereqs)),
            "validation_errors": validation_errors,
            "verification_errors": verification_errors,
            "warnings": warnings,
            "eligible_question_ids": set(),
        }
    if validation_errors:
        return {
            "target_id": cleaned.get("target_id", ""),
            "kb_type": cleaned.get("kb_type", ""),
            "status": "INVALID_MANIFEST",
            "missing_prerequisites": [],
            "validation_errors": validation_errors,
            "verification_errors": verification_errors,
            "warnings": warnings,
            "eligible_question_ids": set(),
        }

    ds_cleaned = dataset_info["cleaned"]
    if cleaned["corpus_version"] != ds_cleaned["corpus_version"]:
        verification_errors.append(
            f"corpus_version 不一致: manifest={ds_cleaned['corpus_version']} vs kb={cleaned['corpus_version']}"
        )
    if cleaned["corpus_sha256"].lower() != ds_cleaned["corpus_sha256"].lower():
        verification_errors.append(
            f"corpus_sha256 不一致: manifest={ds_cleaned['corpus_sha256'][:16]} vs kb={cleaned['corpus_sha256'][:16]}"
        )
    if imported_count <= 0:
        verification_errors.append("imported_doc_count 必须大于 0")
    if failed_count > 0:
        warnings.append(f"存在 {failed_count} 篇导入失败文档，请结合 gold 文档覆盖率核查影响")

    gold_docs: list[str] = list(dataset_info["gold_docs"])
    mapped_gold = [g for g in gold_docs if g in doc_map]
    unmapped_gold = [g for g in gold_docs if g not in doc_map]
    doc_coverage = (len(mapped_gold) / len(gold_docs)) if gold_docs else 0.0

    # Detect many-to-one collisions (e.g., merged markdown files in SKS).
    reverse_map: dict[str, list[str]] = defaultdict(list)
    for g in mapped_gold:
        reverse_map[doc_map[g]].append(g)
    collisions = {
        kb_id: sorted(golds)
        for kb_id, golds in reverse_map.items()
        if len(golds) > 1
    }
    if collisions:
        colliding_docs = sum(len(v) for v in collisions.values())
        warnings.append(
            f"检测到 {len(collisions)} 组多对一文档映射碰撞（涉及 {colliding_docs} 篇 gold 文档），"
            "评测报告须显式标注多对一粒度影响"
        )

    questions: list[dict[str, Any]] = list(dataset_info["questions"])
    eligible_qids: set[str] = set()
    ineligible_qids: list[str] = []
    if questions:
        for q in questions:
            golds = q["gold_doc_ids"]
            if golds and all(g in doc_map for g in golds):
                eligible_qids.add(q["question_id"])
            else:
                ineligible_qids.append(q["question_id"])
        total_questions = len(questions)
        eligible_count = len(eligible_qids)
        q_coverage = eligible_count / total_questions if total_questions else 0.0
    else:
        total_questions = 0
        eligible_count = 0
        q_coverage = 0.0

    if not mapped_gold:
        verification_errors.append("gold 文档映射命中数为 0，无法开展评测")
    if questions and eligible_count == 0:
        verification_errors.append("有效可评题数为 0（所有题目均存在未映射 gold 文档）")
    if unmapped_gold:
        warnings.append(
            f"有 {len(unmapped_gold)}/{len(gold_docs)} 篇 gold 文档未映射到目标知识库"
        )

    if verification_errors:
        status = "VERIFICATION_FAILED"
        lamp_eligible = False
        policy = "blocked"
    elif questions:
        lamp_eligible = eligible_count >= min_sample_size
        status = "READY_FORMAL" if lamp_eligible else "READY_OBSERVATION"
        policy = "traffic_light" if lamp_eligible else "trend"
    else:
        # Only gold_documents supplied without per-question list -> observation until QA list verified
        lamp_eligible = False
        status = "READY_OBSERVATION"
        policy = "trend"
        warnings.append("清单未提供逐题 gold_doc_ids，无法核定 >=200 有效题数，暂按 observation 不出灯处理")

    return {
        "target_id": cleaned["target_id"],
        "kb_type": cleaned["kb_type"],
        "kb_version_hash": cleaned["kb_version_hash"],
        "corpus_version": cleaned["corpus_version"],
        "corpus_sha256": cleaned["corpus_sha256"].lower(),
        "imported_doc_count": imported_count,
        "failed_doc_count": failed_count,
        "status": status,
        "lamp_eligible": lamp_eligible,
        "status_light_policy": policy,
        "gold_doc_total": len(gold_docs),
        "gold_doc_mapped": len(mapped_gold),
        "gold_doc_unmapped_count": len(unmapped_gold),
        "gold_doc_unmapped_preview": unmapped_gold[:20],
        "gold_doc_coverage_rate": round(doc_coverage, 6),
        "many_to_one_collision_groups": len(collisions),
        "many_to_one_collision_preview": dict(list(collisions.items())[:10]),
        "question_total": total_questions,
        "eligible_question_count": eligible_count,
        "ineligible_question_count": len(ineligible_qids),
        "question_coverage_rate": round(q_coverage, 6),
        "min_sample_size_for_lamp": min_sample_size,
        "shortfall_to_formal": max(0, min_sample_size - eligible_count) if questions else min_sample_size,
        "eligible_questions_sha256": _sha256_strings(sorted(eligible_qids)) if eligible_qids else None,
        "missing_prerequisites": [],
        "validation_errors": [],
        "verification_errors": verification_errors,
        "warnings": warnings,
        "eligible_question_ids": eligible_qids,
    }


def verify_corpus_import_bundle(
    dataset_manifest: Mapping[str, Any],
    kb_receipts: Sequence[Mapping[str, Any]],
    *,
    manifest_base_dir: Path | None = None,
    receipt_base_dirs: Sequence[Path | None] | None = None,
    min_sample_size: int = LAMP_MIN_SAMPLE_SIZE,
    strict_formal: bool = False,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Verify dataset manifest + 1..N KB import receipts and cross-KB comparability."""
    ds_info = _validate_dataset_manifest(dataset_manifest, base_dir=manifest_base_dir)
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "generated_at": generated_at or _utcnow(),
        "strict_formal": bool(strict_formal),
        "min_sample_size_for_lamp": int(min_sample_size),
        "dataset": {
            "dataset_id": ds_info["cleaned"].get("dataset_id"),
            "dataset_version": ds_info["cleaned"].get("dataset_version"),
            "qa_sha256": ds_info["cleaned"].get("qa_sha256", "").lower() or None,
            "corpus_version": ds_info["cleaned"].get("corpus_version"),
            "corpus_sha256": ds_info["cleaned"].get("corpus_sha256", "").lower() or None,
            "s5_status": ds_info["s5_status"] or None,
            "gold_doc_total": len(ds_info["gold_docs"]),
            "question_total": len(ds_info["questions"]),
        },
        "targets": [],
        "cross_kb_comparability": None,
        "missing_prerequisites": list(ds_info["missing_prerequisites"]),
        "validation_errors": list(ds_info["validation_errors"]),
        "verification_errors": list(ds_info["verification_errors"]),
        "warnings": [],
    }

    if not kb_receipts:
        report["missing_prerequisites"].append("kb_receipts (至少提供 1 份知识库导入回执)")

    if ds_info["missing_prerequisites"] or not kb_receipts:
        report["status"] = "NOT_CONFIGURED"
        report["exit_code"] = EXIT_CODES["NOT_CONFIGURED"]
        report["lamp_eligible"] = False
        return report

    if ds_info["validation_errors"]:
        report["status"] = "INVALID_MANIFEST"
        report["exit_code"] = EXIT_CODES["INVALID_MANIFEST"]
        report["lamp_eligible"] = False
        return report

    if ds_info["verification_errors"]:
        report["status"] = "VERIFICATION_FAILED"
        report["exit_code"] = EXIT_CODES["VERIFICATION_FAILED"]
        report["lamp_eligible"] = False
        return report

    base_dirs = list(receipt_base_dirs) if receipt_base_dirs is not None else [None] * len(kb_receipts)
    target_results: list[dict[str, Any]] = []
    for idx, receipt in enumerate(kb_receipts):
        bdir = base_dirs[idx] if idx < len(base_dirs) else None
        res = _verify_single_kb_receipt(
            receipt, ds_info, base_dir=bdir, min_sample_size=min_sample_size,
        )
        target_results.append(res)

    # Strip internal sets from public JSON while preserving cross-KB intersection logic.
    public_targets: list[dict[str, Any]] = []
    for res in target_results:
        pub = {k: v for k, v in res.items() if k != "eligible_question_ids"}
        public_targets.append(pub)
        report["missing_prerequisites"].extend(res["missing_prerequisites"])
        report["validation_errors"].extend(res["validation_errors"])
        report["verification_errors"].extend(res["verification_errors"])
        report["warnings"].extend(res["warnings"])
    report["targets"] = public_targets

    if any(r["status"] == "NOT_CONFIGURED" for r in target_results):
        report["status"] = "NOT_CONFIGURED"
        report["exit_code"] = EXIT_CODES["NOT_CONFIGURED"]
        report["lamp_eligible"] = False
        return report

    if any(r["status"] == "INVALID_MANIFEST" for r in target_results):
        report["status"] = "INVALID_MANIFEST"
        report["exit_code"] = EXIT_CODES["INVALID_MANIFEST"]
        report["lamp_eligible"] = False
        return report

    # Cross-KB horizontal comparability check when 2+ KB receipts are evaluated together.
    cross_kb: dict[str, Any] | None = None
    if len(target_results) >= 2:
        target_ids = [r["target_id"] for r in target_results]
        reasons: list[str] = []
        if len(set(target_ids)) != len(target_ids):
            reasons.append("存在重复 target_id，无法进行跨知识库横向可比核验")
        corpus_shas = {r.get("corpus_sha256") for r in target_results}
        if len(corpus_shas) != 1:
            reasons.append("各参测知识库的 corpus_sha256 不一致，禁止横向可比")
        if any(r["status"] == "VERIFICATION_FAILED" for r in target_results):
            reasons.append("至少一个参测知识库单库核验失败")

        qsets = [r["eligible_question_ids"] for r in target_results]
        common_qids = set.intersection(*qsets) if qsets and all(qsets) else set()
        if ds_info["questions"] and not common_qids:
            reasons.append("参测知识库之间的公共可评题交集为 0")

        comparable = len(reasons) == 0
        cross_lamp = comparable and len(common_qids) >= min_sample_size
        cross_kb = {
            "comparable": comparable,
            "target_ids": target_ids,
            "corpus_version": ds_info["cleaned"]["corpus_version"],
            "corpus_sha256": ds_info["cleaned"]["corpus_sha256"].lower(),
            "dataset_version": ds_info["cleaned"]["dataset_version"],
            "qa_sha256": ds_info["cleaned"]["qa_sha256"].lower(),
            "common_eligible_question_count": len(common_qids),
            "common_eligible_questions_sha256": _sha256_strings(sorted(common_qids)) if common_qids else None,
            "cross_kb_lamp_eligible": cross_lamp,
            "shortfall_to_formal": max(0, min_sample_size - len(common_qids)),
            "reasons": reasons,
        }
        report["cross_kb_comparability"] = cross_kb

    if any(r["status"] == "VERIFICATION_FAILED" for r in target_results):
        report["status"] = "VERIFICATION_FAILED"
        report["exit_code"] = EXIT_CODES["VERIFICATION_FAILED"]
        report["lamp_eligible"] = False
        return report

    if cross_kb is not None and not cross_kb["comparable"]:
        report["verification_errors"].extend(cross_kb["reasons"])
        report["status"] = "VERIFICATION_FAILED"
        report["exit_code"] = EXIT_CODES["VERIFICATION_FAILED"]
        report["lamp_eligible"] = False
        return report

    all_lamp = all(bool(r["lamp_eligible"]) for r in target_results)
    if cross_kb is not None:
        all_lamp = all_lamp and bool(cross_kb["cross_kb_lamp_eligible"])

    if all_lamp:
        report["status"] = "READY_FORMAL"
        report["exit_code"] = EXIT_CODES["READY_FORMAL"]
        report["lamp_eligible"] = True
        return report

    if strict_formal:
        report["status"] = "OBSERVATION_ONLY_BLOCKED"
        report["exit_code"] = EXIT_CODES["OBSERVATION_ONLY_BLOCKED"]
        report["lamp_eligible"] = False
        report["verification_errors"].append(
            f"有效样本数未达到 {min_sample_size} 题出灯门槛（--strict-formal 模式下阻断放行）"
        )
        return report

    report["status"] = "READY_OBSERVATION"
    report["exit_code"] = EXIT_CODES["READY_OBSERVATION"]
    report["lamp_eligible"] = False
    return report


def verify_corpus_import_files(
    dataset_manifest_path: str | Path,
    kb_receipt_paths: Sequence[str | Path],
    *,
    min_sample_size: int = LAMP_MIN_SAMPLE_SIZE,
    strict_formal: bool = False,
) -> dict[str, Any]:
    """Load manifest and receipt JSON files from disk and run full verification."""
    mpath = Path(dataset_manifest_path).resolve()
    manifest_doc, merr = _load_json_file(mpath)
    if merr or manifest_doc is None:
        return {
            "schema_version": REPORT_SCHEMA,
            "generated_at": _utcnow(),
            "status": "INVALID_MANIFEST",
            "exit_code": EXIT_CODES["INVALID_MANIFEST"],
            "lamp_eligible": False,
            "validation_errors": [merr or f"无法读取清单: {mpath}"],
            "missing_prerequisites": [],
            "verification_errors": [],
            "warnings": [],
            "targets": [],
        }

    receipts: list[dict[str, Any]] = []
    base_dirs: list[Path] = []
    load_errors: list[str] = []
    for raw_rpath in kb_receipt_paths:
        rpath = Path(raw_rpath).resolve()
        rdoc, rerr = _load_json_file(rpath)
        if rerr or rdoc is None:
            load_errors.append(rerr or f"无法读取回执: {rpath}")
        else:
            receipts.append(rdoc)
            base_dirs.append(rpath.parent)
    if load_errors:
        return {
            "schema_version": REPORT_SCHEMA,
            "generated_at": _utcnow(),
            "status": "INVALID_MANIFEST",
            "exit_code": EXIT_CODES["INVALID_MANIFEST"],
            "lamp_eligible": False,
            "validation_errors": load_errors,
            "missing_prerequisites": [],
            "verification_errors": [],
            "warnings": [],
            "targets": [],
        }

    return verify_corpus_import_bundle(
        manifest_doc,
        receipts,
        manifest_base_dir=mpath.parent,
        receipt_base_dirs=base_dirs,
        min_sample_size=min_sample_size,
        strict_formal=strict_formal,
    )


__all__ = [
    "DATASET_MANIFEST_SCHEMA",
    "EXIT_CODES",
    "KB_RECEIPT_SCHEMA",
    "LAMP_MIN_SAMPLE_SIZE",
    "REPORT_SCHEMA",
    "verify_corpus_import_bundle",
    "verify_corpus_import_files",
]
