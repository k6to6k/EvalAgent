"""S2→S3 输入登记适配器（需求 93171，随 S3 正式验证准备包冻结的输入要求实现）。

对一次 D1 生成运行目录离线组装 S3 接收材料（零模型调用）：
- intake_manifest.json：五件套文件指纹复算、run_id 贯穿校验、counts 实算、
  generator 复现信息（repo/branch/commit/worktree_clean/模板与管线版本/命令记录）、
  计数对账（12/11/10 待陈宇冻结）、阻塞项动态计算（ready_for_s3）；
- provider_calls_sanitized.jsonl：自 provider_calls.jsonl 复制并做无密钥断言
  （不含密钥值；请求关联/模型及版本/seed/finish_reason/usage 保留）；
- evidence_index.jsonl：受控 corpus 的指标-only 索引（chunk/doc 指纹、字节、
  token 定位；doc→受控原件映射字段待陈宇补件，mapping_complete=false）。

纪律：
- 模板带 draft 标识（openkb.s2-s3.intake.v1-draft），本适配器不把模板当正式结果，
  正式绑定待 S3/S4 冻结口径；ready_for_s3=false 时明确列阻塞项。
- 调用、候选、失败记录一一可关联（run_id/batch_id/case_id/seed_id），不强行一对一
  （调用数与候选数可不等，失败留痕不删）。
- 私有正文不出受控根；evidence_index 仅指纹与定位，无正文。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

INTAKE_SCHEMA_VERSION = "openkb.s2-s3.intake.v1-draft"  # 随包模板口径（draft，待冻结）
#: 脱敏断言：调用记录序列化后不得出现这些凭据形态（值级，变量名常量不受限）
_CREDENTIAL_PATTERNS = (
    re.compile(r"glpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{30,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)authorization['\"]?\s*[:=]\s*['\"]?bearer\s+[A-Za-z0-9._-]{15,}"),
    re.compile(r"(?i)api[_-]?key['\"]?\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"),
)


def _sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _jl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def _sanitize_remote_url(url: str) -> str:
    """103493：git remote URL 凭据脱敏——剥除 scheme://user:pass@ 中的凭据段。

    origin 常内嵌访问令牌（如 https://ai_user:glpat-…@host/repo.git）；送审材料
    的 generator.repository 只保留 origin 主机与仓库路径（凭据值不进入任何产出）。
    """
    m = re.match(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*)://(?P<cred>[^/@]+@)?(?P<rest>.+)$", url)
    if m and m.group("cred"):
        return f"{m.group('scheme')}://{m.group('rest')}"
    return url


def _git_info(repo: Path) -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    repository = _sanitize_remote_url(git("remote", "get-url", "origin"))
    assert_no_credentials(repository, "generator.repository")
    return {
        "repository": repository,
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "commit": git("rev-parse", "HEAD"),
        "worktree_clean": status == "",
    }


def assert_no_credentials(line: str, source: str) -> None:
    for pat in _CREDENTIAL_PATTERNS:
        m = pat.search(line)
        if m:
            raise ValueError(f"脱敏断言失败：{source} 出现疑似凭据形态（模式 {pat.pattern[:24]}…）")


#: 可分享调用记录的白名单字段（93172 收紧）：raw_response（模型响应原文）与
#: 任何请求正文形态一律不入普通交接包——完整受控版留在 run_dir/provider_calls.jsonl
#: （受控根内），可分享版仅保留关联键与指标（模型及版本/seed/finish_reason/usage）。
_SHAREABLE_CALL_FIELDS = (
    "batch_id",
    "run_id",
    "seed_id",
    "prompt_fingerprint",
    "model_configured",
    "model_reported",
    "request_params",  # 仅 model/temperature/seed 等参数名值，无正文
    "finish_reason",
    "usage",
    "latency_ms",
)
#: 单字段值长度上限：超过视为疑似夹带正文/片段（请求正文或响应原文）
_SHAREABLE_VALUE_MAX_CHARS = 256
#: 调用记录可分享形态中禁止出现的键（受控内容）
_FORBIDDEN_SHAREABLE_KEYS = ("raw_response", "prompt", "prompt_text", "response_text")
_REVISION_RE = re.compile(r"^r([1-9][0-9]*)$")


def assert_shareable_call(line: str, source: str, *, corpus_needles: Sequence[str] = ()) -> None:
    """可分享调用记录断言（93172）：①无凭据值；②无禁带键（请求/响应正文）；
    ③无超长字段值（疑似正文/保险片段）；④不包含受控语料特征切片。"""
    assert_no_credentials(line, source)
    rec = json.loads(line)
    if not isinstance(rec, dict):
        raise ValueError(f"脱敏断言失败：{source} 应为 JSON 对象")
    for key in _FORBIDDEN_SHAREABLE_KEYS:
        if key in rec:
            raise ValueError(f"脱敏断言失败：{source} 含禁带键 {key}（正文仅限受控版）")
    for key, value in rec.items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) > _SHAREABLE_VALUE_MAX_CHARS:
            raise ValueError(
                f"脱敏断言失败：{source} 字段 {key} 值超长（{len(text)} 字符），疑似夹带正文"
            )
    for needle in corpus_needles:
        if needle and needle in line:
            raise ValueError(f"脱敏断言失败：{source} 包含受控语料特征片段")


def sanitize_call_record(pc: dict[str, Any]) -> dict[str, Any]:
    """按白名单裁剪单条调用记录（丢弃 raw_response 等受控内容）。"""
    return {k: pc.get(k) for k in _SHAREABLE_CALL_FIELDS if k in pc}


def _corpus_needles(batch_dir: Path | None, limit_per_doc: int = 1) -> list[str]:
    """从受控 corpus 抽取特征切片（每 doc 一片，32 字符、不跨行）用于泄漏比对；
    仅返回指纹级特征串，不外泄正文。"""
    if batch_dir is None:
        return []
    corpus_path = Path(batch_dir) / "corpus.jsonl"
    if not corpus_path.exists():
        return []
    needles: list[str] = []
    seen_docs: set[str] = set()
    for row in _jl(corpus_path):
        doc = str(row.get("doc_id") or "")
        if not doc or doc in seen_docs:
            continue
        long_lines = sorted(
            (ln for ln in str(row.get("text", "")).splitlines() if len(ln) >= 40),
            key=len,
            reverse=True,
        )[:limit_per_doc]
        for ln in long_lines:
            mid = len(ln) // 2
            needles.append(ln[max(0, mid - 16) : mid + 16])
        seen_docs.add(doc)
    return needles


def build_s3_intake(
    run_dir: Path,
    *,
    batch_dir: Path | None = None,
    repo_root: Path | None = None,
    expect_batch: str = "B-2026-11-25",
    command_record: str | None = None,
    out_dir: Path | None = None,
    doc_mapping: Path | None = None,
    count_resolved: bool = False,
) -> dict[str, Any]:
    """组装 S3 接收材料；返回 manifest（同时落盘到 run_dir/s3_intake/ 或 out_dir）。

    - run_dir：一次 D1 生成运行目录（candidates/generation_summary/provider_calls/
      verification_facts）；尚无候选时也允许（如实登记 NO_GENERATED_CANDIDATES）。
    - batch_dir：受控批次目录（corpus.jsonl/s1_report.json），用于 counts 对账与
      evidence_index；不提供则 materialized_documents 登记为 null 并列阻塞项。
    - repo_root：生成代码仓库根（填 generator 复现信息）；缺省不填、列阻塞项。
    """
    run_dir = Path(run_dir)
    intake_dir = Path(out_dir) if out_dir is not None else run_dir / "s3_intake"
    intake_dir.mkdir(parents=True, exist_ok=True)
    blocking: list[str] = []

    summary_path = run_dir / "generation_summary.json"
    summary = (
        json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else None
    )
    if summary is None:
        raise ValueError(f"缺少 generation_summary.json：{run_dir}")
    batch_id = summary.get("batch_id")
    run_id = summary.get("run_id")
    if batch_id != expect_batch:
        raise ValueError(f"batch_id 应固定为 {expect_batch}，实际 {batch_id!r}")
    if not run_id:
        raise ValueError("generation_summary 缺少 run_id（run_id 须单独生成并贯穿全部文件）")

    # ① 候选与调用：可关联性校验（run_id/batch_id 贯穿；不要求数量一对一）
    cands_path = run_dir / "candidates.jsonl"
    cands = _jl(cands_path) if cands_path.exists() else []
    for rec in cands:
        trace = rec["trace"]
        if trace.get("run_id") != run_id or trace.get("batch_id") != batch_id:
            raise ValueError(
                f"候选 {trace.get('case_id')} 的 run_id/batch_id 与 summary 不一致（须贯穿一致）"
            )
        rev = str(trace.get("unit_revision") or "")
        if not _REVISION_RE.fullmatch(rev):
            raise ValueError(
                f"候选 {trace.get('case_id')} unit_revision 非法（{rev!r}，须形如 r1/r2/…）"
            )
    # unit_revision 语义（93172 收紧）：默认 r1 仅适用新题；同 case 存在修订存档
    # （candidates_rN.jsonl）时，当前版本号必须高于存档版本——实质修订必须更新
    # revision 及相应 content_sha256/validation 绑定，不得沿用默认 r1。
    prior_rev: dict[str, int] = {}
    for arch in sorted(run_dir.glob("candidates_r*.jsonl")):
        for rec in _jl(arch):
            m = _REVISION_RE.fullmatch(str(rec.get("trace", {}).get("unit_revision") or "r1"))
            if m:
                cid = rec["case"]["case_id"]
                prior_rev[cid] = max(prior_rev.get(cid, 0), int(m.group(1)))
    for rec in cands:
        cid = rec["case"]["case_id"]
        cur = int(_REVISION_RE.fullmatch(rec["trace"]["unit_revision"]).group(1))  # type: ignore[union-attr]
        if cid in prior_rev and cur <= prior_rev[cid]:
            blocking.append(
                f"STALE_UNIT_REVISION:{cid}(当前 r{cur} ≤ 存档 r{prior_rev[cid]}；"
                "实质修订必须更新 unit_revision 与 hash/validation 绑定)"
            )
    failures_path = run_dir / "generation_failures.jsonl"
    failures = _jl(failures_path) if failures_path.exists() else []
    calls_path = run_dir / "provider_calls.jsonl"
    calls = _jl(calls_path) if calls_path.exists() else []
    for pc in calls:
        if pc.get("run_id") != run_id or pc.get("batch_id") != batch_id:
            raise ValueError("provider_calls 存在与 summary 不一致的 run_id/batch_id（须贯穿一致）")
    if not cands:
        blocking.append("NO_GENERATED_CANDIDATES")

    # ② provider_calls_sanitized（93172 收紧）：白名单裁剪（剔除 raw_response 等
    # 响应原文/请求正文）+ 可分享断言（无凭据、无禁带键、无超长值、不含语料特征）。
    # 受控完整版（provider_calls.jsonl，含响应原文）仅保留在受控根 run_dir 内，
    # 不入普通交接包——受控/可分享在 manifest 中显式区分。
    sanitized_path = intake_dir / "provider_calls_sanitized.jsonl"
    needles = _corpus_needles(batch_dir)
    lines = []
    for pc in calls:
        shareable = sanitize_call_record(pc)
        line = json.dumps(shareable, ensure_ascii=False)
        assert_shareable_call(line, "provider_calls_sanitized", corpus_needles=needles)
        lines.append(line)
    _write_text(sanitized_path, ("\n".join(lines) + "\n") if lines else "")

    # ③ evidence_index：受控 corpus 指标-only 索引（doc→原件映射：r1 补件闭环后可由
    # path_mapping.json 填充 controlled_original_ref；未提供时保留 null 待补件）
    evidence_path = intake_dir / "evidence_index.jsonl"
    mapping_complete = False
    original_ref: dict[str, dict[str, str]] = {}
    if doc_mapping is not None:
        for row in json.loads(Path(doc_mapping).read_text(encoding="utf-8"))["rows"]:
            if row.get("in_corpus", True):
                original_ref[str(row["doc_id"])] = {
                    "original_relative_path": str(row["original_relative_path"]),
                    "original_file_sha256": str(row["raw_sha256"]),
                }
        mapping_complete = bool(original_ref)
    materialized_docs: int | None = None
    source_documents: int | None = None
    idx_lines = []
    if batch_dir is not None:
        corpus_path = Path(batch_dir) / "corpus.jsonl"
        rows = _jl(corpus_path) if corpus_path.exists() else []
        for c in rows:
            idx_lines.append(
                json.dumps(
                    {
                        "chunk_id": c["chunk_id"],
                        "doc_id": c["doc_id"],  # 仅显式字段，不拆 chunk_id 猜测
                        "text_sha256": c.get("text_sha256"),
                        "doc_content_sha256": c.get("content_sha256"),
                        "bytes": len(c.get("text", "").encode("utf-8")),
                        "token_start": c.get("token_start"),
                        "token_end": c.get("token_end"),
                        "controlled_original_ref": original_ref.get(c["doc_id"]),
                        # r1 闭环：doc→受控原件 SHA 映射（doc_mapping 提供时填充）
                    },
                    ensure_ascii=False,
                )
            )
        materialized_docs = len({c["doc_id"] for c in rows})
        report_path = Path(batch_dir) / "s1_report.json"
        if report_path.exists():
            source_documents = (
                json.loads(report_path.read_text(encoding="utf-8"))
                .get("counts", {})
                .get("input_documents")
            )
    else:
        blocking.append("EVIDENCE_INDEX_MISSING_NO_BATCH_DIR")
    _write_text(evidence_path, ("\n".join(idx_lines) + "\n") if idx_lines else "")
    if not mapping_complete:
        blocking.append("DOC_TO_ORIGINAL_SHA256_MAPPING_MISSING")

    # ④ 计数对账（12/11/10 待冻结；manifest_documents 取推荐清单计数由补件提供）
    count_rec = {
        "observed_values": [12, 11, materialized_docs if materialized_docs is not None else 10],
        "resolved": False,
        "authoritative_field": None,
        "explanation": "口述 12 / 报告与推荐清单 11 / corpus 物化 doc 数；唯一冻结口径待陈宇补件",
    }
    if count_resolved:
        count_rec.update(
            {
                "resolved": True,
                "authoritative_field": "推荐清单 11 行 + corpus 物化 10 doc_id（r1 冻结书面口径）",
                "explanation": (
                    "r1 补件闭环（93280/93294/93621）：口述 12=历史聊天口径（1总览+7卡片+3FAQ+1须知，"
                    "与书面清单差 1 篇卡片仅登记为口径差异，不认定缺实体文档）；输入 11=accepted 11；"
                    "物化 10=187 chunk；差 1=行10 质量门淘汰（below_quality_chunks=1）"
                ),
            }
        )
    else:
        blocking.append("DOCUMENT_COUNT_12_11_10_NOT_RECONCILED")

    # ⑤ generator 复现信息
    generator: dict[str, Any] = {
        "repository": None,
        "branch": None,
        "commit": None,
        "worktree_clean": None,
        "template_version": summary.get("prompt_template_version")
        or summary.get("template_version"),
        "config_version": summary.get("pipeline_version"),
        "model_configured": summary.get("model_name"),
        "model_reported": (calls[0].get("model_reported") if calls else None),
        "command_record": command_record,
    }
    if repo_root is not None:
        generator.update(_git_info(Path(repo_root)))
    else:
        blocking.append("GENERATOR_WORKTREE_REPRODUCIBILITY_MISSING")

    # ⑥ 五件套指纹（落盘字节复算；evidence_index/sanitized 为本适配器产物）
    roles = [
        ("candidates", run_dir / "candidates.jsonl"),
        ("verification_facts", run_dir / "verification_facts.json"),
        ("generation_summary", summary_path),
        ("provider_calls_sanitized", sanitized_path),
        ("evidence_index", evidence_path),
    ]
    files_block = []
    for role, p in roles:
        # shareable：可入普通交接包（无密钥/无请求与响应正文/无保险片段）；
        # 受控完整版（含 raw_response）只在受控根，不在此列（见 controlled_materials）
        entry: dict[str, Any] = {"role": role, "path": str(p), "shareable": True}
        if p.exists():
            entry["bytes"] = p.stat().st_size
            entry["sha256"] = _sha256_file(p)
        else:
            entry["bytes"] = None
            entry["sha256"] = None
            if role in ("candidates", "verification_facts"):
                blocking.append(
                    "NO_GENERATED_CANDIDATES"
                    if role == "candidates"
                    else "VERIFICATION_FACTS_MISSING"
                )
        files_block.append(entry)

    # ⑥b 送审前逐项核对（103909）：题面/答案要点/证据三方一致性——
    # 可确定缺陷 BLOCK 计入阻塞；语义项 S2_REVIEW 只登记（人工处理后再送审）。
    from openkb_eval.datasets.builder.s2_generate.presubmit_review import review_run_dir

    presubmit = review_run_dir(run_dir, out_path=intake_dir / "presubmit_review.jsonl")
    presubmit_summary = {
        "reviewed": presubmit["reviewed"],
        "blocked": presubmit["blocked"],
        "s2_review": presubmit["s2_review"],
        "passed": presubmit["passed"],
        "detail_file": "presubmit_review.jsonl",
        "note": "BLOCK=可确定缺陷（拦截）；S2_REVIEW=待核（人工处理后再送审）；明细含逐要点↔证据支撑映射",
    }
    blocking.extend(f"PRESUBMIT_{c}" for c in presubmit["blocking_codes"])

    manifest: dict[str, Any] = {
        "schema_version": INTAKE_SCHEMA_VERSION,  # draft：待 S3/S4 冻结后绑定正式版本
        "template_binding": "draft-not-formal",
        "batch_id": batch_id,
        "run_id": run_id,
        "mode": "formal" if summary.get("is_test_output") is False else "test",
        "is_test_output": bool(summary.get("is_test_output")),
        "source_revision": generator["commit"],
        "generator": generator,
        "counts": {
            "source_documents": source_documents,
            "manifest_documents": None,  # 待陈宇补件（推荐清单冻结口径）
            "materialized_documents": materialized_docs,
            "seeds": summary.get("counts", {}).get("seeds_attempted"),
            "candidates": len(cands),
            "generation_attempts": len(calls),
            "generation_successes": len(cands),
            "generation_failures": len(failures),
        },
        "count_reconciliation": count_rec,
        "presubmit_review": presubmit_summary,
        "files": files_block,
        "controlled_materials": {
            "contains_private_text_in_this_package": False,
            "access_reference": str(batch_dir) if batch_dir is not None else None,
            "doc_original_fingerprint_mapping_complete": mapping_complete,
            # 受控 vs 可分享显式区分（93172）：完整调用记录含模型响应原文，
            # 仅存受控根 run_dir；普通交接包只含 sanitized 白名单版
            "provider_calls_full_controlled_only": str(calls_path),
            "provider_calls_full_note": (
                "provider_calls.jsonl 含 raw_response（模型响应原文，可能含私有内容），"
                "仅受控根内保存与流转，禁止加入普通交接包；可分享版为 "
                "s3_intake/provider_calls_sanitized.jsonl（白名单字段）"
            ),
        },
        "ready_for_s3": False,  # 由阻塞项决定，下方统一落
        "blocking_findings": sorted(set(blocking)) or [],
        "notes": [
            "调用/候选/失败记录以 run_id+batch_id+case_id/seed_id 关联，不强行一对一",
            "unit_revision 默认 r1 仅适用新题；实质修订必须提升 revision 并重新绑定"
            " content_sha256/validation_id（修订沿用 r1 将登记 STALE_UNIT_REVISION 阻塞）",
            "未发生递补时 S3 侧应明确 replacement_occurred=false / NO_REPLACEMENT_OCCURRED",
            "模板为 draft，正式绑定待 S3/S4 冻结口径，不得将本 manifest 改名充当正式 S3 报告",
        ],
    }
    # 93647 语义校准：blocking=[] 仅代表文件组装检查无阻塞；正式接收就绪须额外
    # 满足 is_test_output=false 且模板/冻结口径为正式——否则显式保留不就绪项。
    assembly_blockers = sorted(set(blocking))
    formal_blockers: list[str] = []
    if manifest["is_test_output"]:
        formal_blockers.append("FORMAL_INTAKE_NOT_READY_IS_TEST_OUTPUT")
    if manifest.get("template_binding") == "draft-not-formal":
        formal_blockers.append("S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT")
    manifest["assembly_checks_passed"] = not assembly_blockers
    manifest["blocking_findings"] = assembly_blockers + formal_blockers
    manifest["ready_for_s3"] = not manifest["blocking_findings"]
    manifest["ready_for_s3_note"] = (
        "ready_for_s3=false 表示正式接收不就绪；assembly_checks_passed 才对应"
        "『文件组装检查无阻塞』。诊断性接收（is_test_output=true / 模板 draft）"
        "不因组装通过而升格为正式"
    )
    out_path = intake_dir / "intake_manifest.json"
    _write_text(out_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S2→S3 输入登记适配器（离线、零模型调用）")
    parser.add_argument("--run-dir", type=Path, required=True, help="一次 D1 生成运行目录")
    parser.add_argument(
        "--batch-dir", type=Path, default=None, help="受控批次目录（corpus/s1_report）"
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="生成代码仓库根（复现信息）")
    parser.add_argument(
        "--private-root",
        type=Path,
        default=None,
        help="受控根：设定后 run-dir 与 batch-dir 必须位于根下（私有材料边界）",
    )
    parser.add_argument("--expect-batch", default="B-2026-11-25", help="期望的固定 batch_id")
    parser.add_argument("--command-record", default=None, help="生成命令原文（复现证明）")
    args = parser.parse_args(argv)
    if args.private_root is not None:
        root = args.private_root.resolve()
        for label, p in (("运行目录", args.run_dir), ("批次目录", args.batch_dir)):
            if p is not None and not str(Path(p).resolve()).startswith(str(root)):
                print(f"拒绝运行：{label} {p} 不在受控根 {root} 下")
                return 2
    try:
        manifest = build_s3_intake(
            args.run_dir,
            batch_dir=args.batch_dir,
            repo_root=args.repo_root,
            expect_batch=args.expect_batch,
            command_record=args.command_record,
        )
    except ValueError as exc:
        print(f"拒绝运行：{exc}")
        return 2
    print(
        json.dumps(
            {
                "run_id": manifest["run_id"],
                "ready_for_s3": manifest["ready_for_s3"],
                "blocking_findings": manifest["blocking_findings"],
                "intake_dir": str(args.run_dir / "s3_intake"),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
