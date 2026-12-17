"""S2→S3 输入登记适配器回归（需求 93171，随 S3 正式验证准备包冻结的输入要求）：零模型调用。

覆盖：五件套指纹复算、run_id/batch_id 贯穿校验、脱敏调用记录无密钥断言、
证据索引指标-only、计数对账 12/11/10 未决登记、阻塞项动态计算与 ready_for_s3、
unit_revision 逐题在案、受控根边界拒绝、模板 draft 不充当正式结果。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _run,
    _run_argv,
    _write_stubs,
)

from openkb_eval.datasets.builder.s2_generate.s3_intake import (  # noqa: E402
    assert_no_credentials,
    build_s3_intake,
)
from openkb_eval.datasets.builder.s2_generate.s3_intake import (
    main as intake_main,
)


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ① 同一次 stub 运行 → 适配器组装：run_id 贯穿、五件套指纹、阻塞项、draft 口径
def test_intake_from_stub_run(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    # 受控批次按 S3 冻结口径命名 B-2026-11-25（合成夹具，无真实正文）
    batch = _make_private_batch(root, batch_id="B-2026-11-25")
    out = root / "s3_run"
    stubs = _write_stubs(root)
    rc = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 0
    manifest = build_s3_intake(
        out,
        batch_dir=batch,
        repo_root=Path(__file__).resolve().parents[2],
        command_record="trial --stub-responses（离线验收运行）",
    )
    # run_id/batch_id 贯穿：summary=manifest=candidates=provider_calls
    run_id = manifest["run_id"]
    assert manifest["batch_id"] == "B-2026-11-25"
    cands = _jl(out / "candidates.jsonl")
    assert len(cands) == 3
    for rec in cands:
        assert rec["trace"]["run_id"] == run_id
        assert rec["trace"]["unit_revision"] == "r1"  # S3 冻结的逐题版本绑定
    calls = _jl(out / "s3_intake" / "provider_calls_sanitized.jsonl")
    assert len(calls) == 3 and all(c["run_id"] == run_id for c in calls)
    # 五件套指纹复算（落盘字节）
    for f in manifest["files"]:
        p = Path(f["path"])
        assert f["sha256"] == hashlib.sha256(p.read_bytes()).hexdigest(), f["role"]
    # 证据索引：指标-only（无 text 字段）、行数=corpus chunk 数
    idx = _jl(out / "s3_intake" / "evidence_index.jsonl")
    assert len(idx) == 3 and all("text" not in r for r in idx)
    assert all(r["controlled_original_ref"] is None for r in idx)  # 映射待陈宇
    # 计数对账与阻塞项（陈宇三项 + draft 不充当正式）
    assert manifest["count_reconciliation"]["resolved"] is False
    assert manifest["counts"]["materialized_documents"] == 3
    blocking = set(manifest["blocking_findings"])
    assert "DOCUMENT_COUNT_12_11_10_NOT_RECONCILED" in blocking
    assert "DOC_TO_ORIGINAL_SHA256_MAPPING_MISSING" in blocking
    assert manifest["ready_for_s3"] is False
    assert manifest["schema_version"].endswith("draft")
    assert manifest["template_binding"] == "draft-not-formal"
    # 关联而非一对一：调用 3 与候选 3 相等仅因本夹具；断言字段可关联即可
    assert manifest["counts"]["generation_attempts"] == 3
    assert manifest["counts"]["candidates"] == 3


# ② 脱敏断言：凭据形态直接抛错（不静默放行）
def test_sanitized_assertion_rejects_credentials() -> None:
    with pytest.raises(ValueError, match="脱敏断言失败"):
        assert_no_credentials('{"model": "x", "api_key": "ABCDEFGH1234567890"}', "t")
    assert_no_credentials('{"model_configured": "stub", "finish_reason": "stop"}', "t")


# ③ batch_id 不符固定口径 → 拒绝（退出码 2）
def test_intake_rejects_wrong_batch(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    rc, out, _ = _run(tmp_path)  # 批次为 B-INS-2026-11-18
    assert rc == 0
    got = intake_main(["--run-dir", str(out), "--expect-batch", "B-2026-11-25"])
    assert got == 2


# ④ 受控根边界：run-dir 在根外 → 拒绝
def test_intake_private_root_guard(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    rc, out, _ = _run(tmp_path)
    assert rc == 0
    rc2 = intake_main(["--run-dir", str(out), "--private-root", str(tmp_path / "other")])
    assert rc2 == 2


# ⑤ 无候选运行（当前 B-2026-11-25 真实状态）：如实登记 NO_GENERATED_CANDIDATES
def test_intake_without_candidates_registers_blocker(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    batch = _make_private_batch(root, batch_id="B-2026-11-25")
    out = root / "empty_run"
    out.mkdir()
    # 仅 generation_summary（stub 摘要最小构造，run_id/batch_id/is_test_output 真实口径）
    (out / "generation_summary.json").write_text(
        json.dumps(
            {
                "batch_id": "B-2026-11-25",
                "run_id": "run-offline-no-candidates-93171",
                "is_test_output": True,
                "counts": {"seeds_attempted": 0},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    manifest = build_s3_intake(out, batch_dir=batch)
    assert "NO_GENERATED_CANDIDATES" in manifest["blocking_findings"]
    assert manifest["counts"]["candidates"] == 0
    assert manifest["ready_for_s3"] is False
    # evidence_index 仍可生成（材料索引先于候选就绪）
    assert len(_jl(out / "s3_intake" / "evidence_index.jsonl")) == 3
