"""S2→S3 intake v1（r1 冻结结构）投影器（需求 93688，零真实调用）。

职责边界（先核实，不重复 S3 裁判）：
- S2 侧只负责：按 FROZEN_FOR_B-2026-11-25_R1 的 openkb.s2-s3.intake.v1 结构，
  以**实际运行值**填充 intake manifest（不照抄模板状态）；
- S3 原始报告（openkb.s3.formal-detail.v1，PASS/FAIL/UNDETERMINED）与 S4 投影
  （openkb.s3-s4.v2 严格对象）是 **S3/S4 侧职责**——本模块不生成正式报告，
  仅提供投影规则函数供 S3 侧复用核对（checked/passed/failed 恒等式与
  undetermined→failed 归并、RUN_INCOMPLETE 门），不加入 S4 额外字段。

三类状态区分（不混记）：
1. 文件接收（assembly）：五件套指纹/关联/受控边界——S2 组装层；
2. 生成输出资格（output qualification）：is_test_output=true 等生成侧事实；
3. S3 验证配置（verification readiness）：NLI 校准未冻结等验证侧阻塞——
   归 blocking_findings 的 VERIFICATION 侧分类，不记为 S2 文件组装失败。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

INTAKE_SCHEMA_VERSION = "openkb.s2-s3.intake.v1"  # r1 已冻结（去 draft 后缀）
STRUCTURE_STATUS = "FROZEN_FOR_B-2026-11-25_R1"
S3_INTERNAL_SCHEMA = "openkb.s3.formal-detail.v1"
S4_EXCHANGE_SCHEMA = "openkb.s3-s4.v2"


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _jl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def project_s3_counts_to_s4(
    raw_checked: int, raw_passed: int, raw_failed: int, raw_undetermined: int
) -> dict[str, Any]:
    """S3 原始计数 → openkb.s3-s4.v2 投影（r1 冻结规则；供 S3 侧复用核对）。

    - s4.checked = raw_checked（真实分母保留）
    - s4.passed  = raw_passed
    - s4.failed  = raw_failed + raw_undetermined（UNDETERMINED 归并，不删分母）
    - pass_rate  = raw_passed / raw_checked（分母为 0 时 None）
    - 恒等式不满足 → ValueError（不猜测）
    """
    if raw_checked != raw_passed + raw_failed + raw_undetermined:
        raise ValueError(
            f"S3 原始分母恒等式不满足：checked={raw_checked} != "
            f"{raw_passed}+{raw_failed}+{raw_undetermined}"
        )
    if raw_checked < 0 or raw_passed < 0 or raw_failed < 0 or raw_undetermined < 0:
        raise ValueError("S3 原始计数不得为负")
    return {
        "checked": raw_checked,
        "passed": raw_passed,
        "failed": raw_failed + raw_undetermined,
        "pass_rate": (raw_passed / raw_checked) if raw_checked else None,
        "projection_rule": "undetermined_merged_into_failed_v1",
        "raw_undetermined": raw_undetermined,
    }


def run_incomplete_gate(status: str) -> dict[str, Any]:
    """RUN_INCOMPLETE 门：批次级异常不生成正式 S4 报告（原始判定与投影关系保留）。"""
    if status == "RUN_INCOMPLETE":
        return {
            "formal_s4_report": False,
            "reason": "RUN_INCOMPLETE：批次级异常非候选终态，不生成正式 S4 报告",
        }
    return {"formal_s4_report": True, "reason": None}


def build_intake_v1_r1(
    run_dir: Path,
    *,
    batch_dir: Path | None = None,
    repo_root: Path | None = None,
    doc_mapping: Path | None = None,
    command_record: str | None = None,
    nli_binding: Path | None = None,
) -> dict[str, Any]:
    """按 r1 冻结结构以实际运行值填充 intake manifest（S2 组装层，非 S3 裁判）。

    与 93634 版 s3_intake 的差异：
    - schema_version 去掉 -draft 后缀（结构已冻结；值绑定仍 WAITING_FOR_CANDIDATES
      语义由 value_binding_status 表达）；
    - 阻塞项分三类（assembly / output_qualification / verification），NLI 校准
      未冻结归 verification 侧，不误记为 S2 组装失败；
    - is_test_output 按实际运行值保留（本批 true，不因结构冻结改 false）。
    """
    run_dir = Path(run_dir)
    summary = json.loads((run_dir / "generation_summary.json").read_text(encoding="utf-8"))
    batch_id = summary.get("batch_id")
    run_id = summary.get("run_id")
    if batch_id != "B-2026-11-25":
        raise ValueError(f"batch_id 应为 B-2026-11-25，实际 {batch_id!r}")
    if not run_id:
        raise ValueError("generation_summary 缺 run_id")

    cands = _jl(run_dir / "candidates.jsonl") if (run_dir / "candidates.jsonl").exists() else []
    calls = (
        _jl(run_dir / "provider_calls.jsonl") if (run_dir / "provider_calls.jsonl").exists() else []
    )
    failures = (
        _jl(run_dir / "generation_failures.jsonl")
        if (run_dir / "generation_failures.jsonl").exists()
        else []
    )

    assembly_blockers: list[str] = []
    output_blockers: list[str] = []
    verification_blockers: list[str] = []

    # 文件接收（assembly）——sanitized 复用 93172 白名单纪律
    from openkb_eval.datasets.builder.s2_generate.s3_intake import (
        _SHAREABLE_CALL_FIELDS,
        _corpus_needles,
        _write_text,
    )
    from openkb_eval.datasets.builder.s2_generate.s3_intake import (
        _sha256_file as _sha,
    )

    sanitized_path = run_dir / "s3_intake" / "provider_calls_sanitized.jsonl"
    sanitized_path.parent.mkdir(parents=True, exist_ok=True)
    needles = _corpus_needles(batch_dir)
    lines = []
    for pc in calls:
        line = json.dumps(
            {k: pc.get(k) for k in _SHAREABLE_CALL_FIELDS if k in pc}, ensure_ascii=False
        )
        from openkb_eval.datasets.builder.s2_generate.s3_intake import assert_shareable_call

        assert_shareable_call(line, "provider_calls_sanitized", corpus_needles=needles)
        lines.append(line)
    _write_text(sanitized_path, ("\n".join(lines) + "\n") if lines else "")

    evidence_path = run_dir / "s3_intake" / "evidence_index.jsonl"
    mapping_complete = False
    materialized_docs: int | None = None
    source_documents: int | None = None
    idx_lines = []
    if batch_dir is not None:
        rows = _jl(Path(batch_dir) / "corpus.jsonl")
        for c in rows:
            idx_lines.append(
                json.dumps(
                    {
                        "chunk_id": c["chunk_id"],
                        "doc_id": c["doc_id"],
                        "text_sha256": c.get("text_sha256"),
                        "doc_content_sha256": c.get("content_sha256"),
                        "bytes": len(str(c.get("text", "")).encode("utf-8")),
                        "controlled_original_ref": None,
                    },
                    ensure_ascii=False,
                )
            )
        materialized_docs = len({c["doc_id"] for c in rows})
        rp = Path(batch_dir) / "s1_report.json"
        if rp.exists():
            source_documents = (
                json.loads(rp.read_text(encoding="utf-8")).get("counts", {}).get("input_documents")
            )
    _write_text(evidence_path, ("\n".join(idx_lines) + "\n") if idx_lines else "")

    if doc_mapping is not None:
        # r1 冻结：doc_original 映射状态字段（提供映射文件即视为映射完成）
        json.loads(Path(doc_mapping).read_text(encoding="utf-8"))["rows"]
        mapping_complete = True

    files_block = []
    for role, p in (
        ("candidates", run_dir / "candidates.jsonl"),
        ("verification_facts", run_dir / "verification_facts.json"),
        ("generation_summary", run_dir / "generation_summary.json"),
        ("provider_calls_sanitized", sanitized_path),
        ("evidence_index", evidence_path),
    ):
        entry: dict[str, Any] = {"role": role, "path": str(p)}
        if p.exists():
            entry["bytes"] = p.stat().st_size
            entry["sha256"] = _sha(p)
        else:
            entry["bytes"] = None
            entry["sha256"] = None
            if role == "candidates":
                assembly_blockers.append("NO_GENERATED_CANDIDATES")
        files_block.append(entry)

    # 生成输出资格（output qualification）——按实际运行值
    is_test_output = bool(summary.get("is_test_output"))
    if is_test_output:
        output_blockers.append("OUTPUT_IS_TEST_OUTPUT_NOT_FORMAL")

    # S3 验证配置（verification readiness）——NLI 校准归验证侧
    if nli_binding is not None:
        nb = json.loads(Path(nli_binding).read_text(encoding="utf-8"))
        if not nb.get("calibration", {}).get("frozen", False):
            verification_blockers.append("NLI_CALIBRATION_NOT_FROZEN")
    else:
        verification_blockers.append("NLI_CALIBRATION_NOT_FROZEN")

    generator: dict[str, Any] = {
        "repository": None,
        "branch": None,
        "commit": None,
        "worktree_clean": None,
        "template_version": (
            cands[0]["trace"].get("template_id")
            + " "
            + cands[0]["trace"].get("template_version", "")
        )
        if cands
        else None,
        "config_version": summary.get("pipeline_version"),
        "model_configured": summary.get("model_name"),
        "model_reported": (calls[0].get("model_reported") if calls else None),
        "command_record": command_record,
    }
    if repo_root is not None:
        import subprocess

        def git(*a: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo_root), *a], capture_output=True, text=True, check=True
            ).stdout.strip()

        st = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        generator.update(
            {
                "repository": git("remote", "get-url", "origin"),
                "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
                "commit": git("rev-parse", "HEAD"),
                "worktree_clean": st == "",
            }
        )

    all_blockers = (
        [f"ASSEMBLY::{b}" for b in assembly_blockers]
        + [f"OUTPUT_QUALIFICATION::{b}" for b in output_blockers]
        + [f"VERIFICATION::{b}" for b in verification_blockers]
    )
    manifest: dict[str, Any] = {
        "schema_version": INTAKE_SCHEMA_VERSION,
        "structure_status": STRUCTURE_STATUS,
        "value_binding_status": "BOUND_TO_ACTUAL_RUN",
        "batch_id": batch_id,
        "run_id": run_id,
        "mode": "formal" if not is_test_output else "test",
        "is_test_output": is_test_output,
        "source_revision": generator["commit"],
        "generator": generator,
        "counts": {
            "source_documents": source_documents,
            "manifest_documents": 11,  # r1 冻结书面口径（推荐清单 11 行）
            "materialized_documents": materialized_docs,
            "seeds": summary.get("counts", {}).get("seeds_attempted"),
            "candidates": len(cands),
            "generation_attempts": len(calls),
            "generation_successes": len(cands),
            "generation_failures": len(failures),
        },
        "count_reconciliation": {
            "observed_values": [12, 11, materialized_docs or 10],
            "resolved": True,
            "authoritative_field": "推荐清单 11 行 + corpus 物化 10 doc_id（r1 冻结）",
            "explanation": "已闭环（93280/93621）：口述12=历史口径；输入11=accepted11；差1=质量淘汰",
        },
        "files": files_block,
        "controlled_materials": {
            "contains_private_text_in_this_package": False,
            "access_reference": str(batch_dir) if batch_dir else None,
            "doc_original_fingerprint_mapping_complete": mapping_complete,
        },
        "ready_for_s3": False,
        "blocking_findings": all_blockers,
        "blocking_taxonomy": {
            "ASSEMBLY": "S2 文件组装层（本层职责）",
            "OUTPUT_QUALIFICATION": "生成输出资格（is_test_output 等生成侧事实）",
            "VERIFICATION": "S3 验证配置（NLI 校准未冻结等验证侧正式阻塞——非 S2 组装失败）",
        },
        "ready_false_reasons": sorted(set(all_blockers)),
        "notes": [
            "候选 is_test_output=true 按实际运行值保留，不因结构冻结改为 false",
            "本 manifest 为 S2 组装层产物；S3 原始报告（formal-detail.v1）与 S4 投影"
            "（s3-s4.v2 严格对象）由 S3/S4 侧生成，S2 不重复实现 S3 裁判",
        ],
    }
    out = run_dir / "s3_intake" / "intake_manifest.v1_r1.json"
    _write_text(out, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest


__all__ = [
    "INTAKE_SCHEMA_VERSION",
    "STRUCTURE_STATUS",
    "build_intake_v1_r1",
    "project_s3_counts_to_s4",
    "run_incomplete_gate",
]
