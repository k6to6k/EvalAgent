"""Unit tests for unified corpus & KB doc-id mapping pre-evaluation verification."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from openkb_eval.evolve.corpus_import_verification import (
    DATASET_MANIFEST_SCHEMA,
    EXIT_CODES,
    KB_RECEIPT_SCHEMA,
    verify_corpus_import_bundle,
    verify_corpus_import_files,
)

ROOT = Path(__file__).resolve().parents[3]
SHA_CORPUS = "a" * 64
SHA_QA = "b" * 64


def _make_manifest(
    question_count: int, *, s5_status: str = "S5_ACCEPTED", tmp_path: Path | None = None
) -> dict:
    questions = [
        {"question_id": f"Q-{i:04d}", "gold_doc_ids": [f"doc-{i:04d}"]}
        for i in range(1, question_count + 1)
    ]
    manifest: dict = {
        "schema": DATASET_MANIFEST_SCHEMA,
        "dataset_id": "QA-D1",
        "dataset_version": "7096430d542668be",
        "qa_sha256": SHA_QA,
        "corpus_version": "corpus-v20261226",
        "corpus_sha256": SHA_CORPUS,
        "s5_signoff": {
            "status": s5_status,
            "release_ids": ["REL-S5-01"],
            "signed_at": "2026-12-26T00:00:00Z",
        },
        "questions": questions,
    }
    if tmp_path is not None:
        # P0-3：生成真实 qa jsonl + corpus 文件，核验其 SHA（替代仅声明占位）。
        qa_bytes = (
            "\n".join(json.dumps(q, ensure_ascii=False) for q in questions) + "\n"
        ).encode("utf-8")
        qa_file = tmp_path / f"qa_{question_count}.jsonl"
        qa_file.write_bytes(qa_bytes)
        manifest["qa_sha256"] = hashlib.sha256(qa_bytes).hexdigest()
        manifest["qa_path"] = str(qa_file)

        corpus_bytes = "".join(
            f"corpus-doc-{i:04d}\n" for i in range(1, question_count + 1)
        ).encode("utf-8")
        corpus_file = tmp_path / f"corpus_{question_count}.txt"
        corpus_file.write_bytes(corpus_bytes)
        manifest["corpus_sha256"] = hashlib.sha256(corpus_bytes).hexdigest()
        manifest["corpus_path"] = str(corpus_file)
    return manifest


def _make_receipt(
    target_id: str,
    kb_type: str,
    mapped_count: int,
    *,
    corpus_sha256: str = SHA_CORPUS,
    corpus_version: str = "corpus-v20261226",
    merge_first_two: bool = False,
) -> dict:
    mapping = {
        f"doc-{i:04d}": (f"{kb_type}-merged" if (merge_first_two and i in (1, 2)) else f"{kb_type}-doc-{i:04d}")
        for i in range(1, mapped_count + 1)
    }
    return {
        "schema": KB_RECEIPT_SCHEMA,
        "target_id": target_id,
        "kb_type": kb_type,
        "corpus_version": corpus_version,
        "corpus_sha256": corpus_sha256,
        "kb_version_hash": f"{kb_type}-vh-1234",
        "imported_doc_count": mapped_count,
        "failed_doc_count": 0,
        "doc_id_mapping": mapping,
    }


def test_example_templates_fail_closed_as_not_configured() -> None:
    report = verify_corpus_import_files(
        ROOT / "config" / "corpus_import_manifest.example.json",
        [ROOT / "config" / "kb_import_receipt.example.json"],
    )
    assert report["status"] == "NOT_CONFIGURED"
    assert report["exit_code"] == EXIT_CODES["NOT_CONFIGURED"] == 2
    assert report["lamp_eligible"] is False
    assert report["missing_prerequisites"]


def test_119_questions_classified_as_observation_and_blocked_under_strict_formal(tmp_path: Path) -> None:
    manifest = _make_manifest(119, tmp_path=tmp_path)
    receipt = _make_receipt("fastgpt_company_insurance", "fastgpt", 119, corpus_sha256=manifest["corpus_sha256"])

    obs = verify_corpus_import_bundle(manifest, [receipt])
    assert obs["status"] == "READY_OBSERVATION"
    assert obs["exit_code"] == 0
    assert obs["lamp_eligible"] is False
    t0 = obs["targets"][0]
    assert t0["eligible_question_count"] == 119
    assert t0["shortfall_to_formal"] == 81
    assert t0["status_light_policy"] == "trend"

    strict = verify_corpus_import_bundle(manifest, [receipt], strict_formal=True)
    assert strict["status"] == "OBSERVATION_ONLY_BLOCKED"
    assert strict["exit_code"] == 4
    assert strict["lamp_eligible"] is False


def test_460_questions_unlock_formal_lamp_eligibility_and_cross_kb_comparability(tmp_path: Path) -> None:
    manifest = _make_manifest(460, tmp_path=tmp_path)
    r_sks = _make_receipt("sks_unified_test", "sks", 460, corpus_sha256=manifest["corpus_sha256"])
    r_dify = _make_receipt("dify_unified_test", "dify", 460, corpus_sha256=manifest["corpus_sha256"])

    report = verify_corpus_import_bundle(manifest, [r_sks, r_dify], strict_formal=True)
    assert report["status"] == "READY_FORMAL"
    assert report["exit_code"] == 0
    assert report["lamp_eligible"] is True
    assert len(report["targets"]) == 2
    for t in report["targets"]:
        assert t["eligible_question_count"] == 460
        assert t["lamp_eligible"] is True
        assert t["status_light_policy"] == "traffic_light"

    cross = report["cross_kb_comparability"]
    assert cross is not None
    assert cross["comparable"] is True
    assert cross["common_eligible_question_count"] == 460
    assert cross["cross_kb_lamp_eligible"] is True
    assert cross["shortfall_to_formal"] == 0


def test_sha256_mismatch_and_unaccepted_s5_fail_closed(tmp_path: Path) -> None:
    manifest_bad_s5 = _make_manifest(250, s5_status="WAITING_VERIFICATION", tmp_path=tmp_path)
    receipt = _make_receipt("sks_unified_test", "sks", 250)
    res_s5 = verify_corpus_import_bundle(manifest_bad_s5, [receipt])
    assert res_s5["status"] == "VERIFICATION_FAILED"
    assert res_s5["exit_code"] == 4
    assert any("S5" in err for err in res_s5["verification_errors"])

    manifest_ok = _make_manifest(250, tmp_path=tmp_path)
    receipt_bad_sha = _make_receipt("sks_unified_test", "sks", 250, corpus_sha256="c" * 64)
    res_sha = verify_corpus_import_bundle(manifest_ok, [receipt_bad_sha])
    assert res_sha["status"] == "VERIFICATION_FAILED"
    assert res_sha["exit_code"] == 4
    assert any("corpus_sha256" in err for err in res_sha["verification_errors"])


def test_many_to_one_collision_and_partial_unmapped_gold_warnings(tmp_path: Path) -> None:
    manifest = _make_manifest(220, tmp_path=tmp_path)
    receipt = _make_receipt("sks_unified_test", "sks", 210, merge_first_two=True, corpus_sha256=manifest["corpus_sha256"])
    report = verify_corpus_import_bundle(manifest, [receipt])
    assert report["status"] == "READY_FORMAL"
    t0 = report["targets"][0]
    assert t0["eligible_question_count"] == 210
    assert t0["gold_doc_unmapped_count"] == 10
    assert t0["many_to_one_collision_groups"] == 1
    assert any("多对一" in w for w in t0["warnings"])
    assert any("未映射" in w for w in t0["warnings"])


def test_qa_path_sha256_verification_and_cli_roundtrip(tmp_path: Path, capsys) -> None:
    qa_file = tmp_path / "qa_205.jsonl"
    lines = [
        json.dumps({"question_id": f"Q-{i:04d}", "gold_doc_ids": [f"doc-{i:04d}"]})
        for i in range(1, 206)
    ]
    qa_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    qa_file.write_bytes(qa_bytes)
    qa_sha = hashlib.sha256(qa_bytes).hexdigest()

    corpus_bytes = b"corpus-pack-205\n"
    corpus_file = tmp_path / "corpus_205.txt"
    corpus_file.write_bytes(corpus_bytes)
    corpus_sha = hashlib.sha256(corpus_bytes).hexdigest()

    manifest = {
        "schema": DATASET_MANIFEST_SCHEMA,
        "dataset_id": "QA-D1",
        "dataset_version": "v-205",
        "qa_sha256": qa_sha,
        "corpus_version": "corpus-205",
        "corpus_sha256": corpus_sha,
        "corpus_path": corpus_file.name,
        "s5_signoff": {"status": "S5_ACCEPTED", "release_ids": ["R1"], "signed_at": "2026-12-26T00:00:00Z"},
        "qa_path": qa_file.name,
    }
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    rpath = tmp_path / "receipt_sks.json"
    rpath.write_text(
        json.dumps(_make_receipt("sks_test", "sks", 205, corpus_version="corpus-205", corpus_sha256=corpus_sha)),
        encoding="utf-8",
    )

    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import verify_corpus_import as cli

    out_report = tmp_path / "verify_out.json"
    rc = cli.main([
        "--dataset-manifest", str(mpath),
        "--kb-receipt", str(rpath),
        "--strict-formal",
        "--out", str(out_report),
    ])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "READY_FORMAL"
    assert printed["targets"][0]["eligible_question_count"] == 205
    assert out_report.is_file()

    # Corrupting qa_path after manifest creation must fail-closed on SHA-256 check
    qa_file.write_text(qa_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    rc_bad = cli.main(["--dataset-manifest", str(mpath), "--kb-receipt", str(rpath)])
    assert rc_bad == 4
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["status"] == "VERIFICATION_FAILED"
    assert any("qa_path" in err for err in bad_out["verification_errors"])


def test_qa_path_missing_cannot_bypass_via_inline_questions(tmp_path: Path) -> None:
    """P0-3：仅内联题目（无 qa_path）不得绕过真实题卷 SHA 核验。"""
    manifest = _make_manifest(119)  # 无 tmp_path → 无 qa_path，只有 inline questions
    receipt = _make_receipt("fastgpt_company_insurance", "fastgpt", 119)
    report = verify_corpus_import_bundle(manifest, [receipt])
    assert report["status"] == "NOT_CONFIGURED"
    assert report["exit_code"] == EXIT_CODES["NOT_CONFIGURED"]
    assert any("qa_path" in p for p in report["missing_prerequisites"])


def test_corpus_path_missing_declaration_only_fails_closed(tmp_path: Path) -> None:
    """P0-3：corpus_sha256 仅声明、无 corpus_path → VERIFICATION_FAILED（禁止仅凭声明通过）。"""
    manifest = _make_manifest(250, tmp_path=tmp_path)
    corpus_sha = manifest["corpus_sha256"]
    manifest.pop("corpus_path", None)  # 去掉 corpus_path，仅留 corpus_sha256 声明
    receipt = _make_receipt("sks_unified_test", "sks", 250, corpus_sha256=corpus_sha)
    report = verify_corpus_import_bundle(manifest, [receipt])
    assert report["status"] == "VERIFICATION_FAILED"
    assert report["exit_code"] == EXIT_CODES["VERIFICATION_FAILED"]
    assert any("corpus_path" in err or "corpus_sha256" in err for err in report["verification_errors"])


def test_corpus_path_sha_mismatch_fails_closed(tmp_path: Path) -> None:
    """P0-3：corpus_path 真实文件 SHA 与声明不一致 → VERIFICATION_FAILED。"""
    manifest = _make_manifest(250, tmp_path=tmp_path)
    manifest["corpus_sha256"] = "d" * 64  # 声明一个与真实文件不符的 SHA
    receipt = _make_receipt("sks_unified_test", "sks", 250, corpus_sha256="d" * 64)
    report = verify_corpus_import_bundle(manifest, [receipt])
    assert report["status"] == "VERIFICATION_FAILED"
    assert report["exit_code"] == EXIT_CODES["VERIFICATION_FAILED"]
    assert any("corpus_path" in err for err in report["verification_errors"])
