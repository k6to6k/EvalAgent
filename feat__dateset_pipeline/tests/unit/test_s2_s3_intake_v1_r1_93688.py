"""intake v1 r1 冻结结构契约验证（需求 93688）：投影规则/三类阻塞分类/实际运行值填充。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_s2_evidence_units_e2e_93682 import _make_units_stub_for  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.s3_intake_v1_r1 import (  # noqa: E402
    INTAKE_SCHEMA_VERSION,
    STRUCTURE_STATUS,
    build_intake_v1_r1,
    project_s3_counts_to_s4,
    run_incomplete_gate,
)
from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main  # noqa: E402

ROOT = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = ROOT / "received" / "B20261125_保险小批量包_20261118" / "B-2026-11-25"
NLI = (
    ROOT
    / "received"
    / "B-2026-11-25_S3正式验证准备包_r1_20261118"
    / "B-2026-11-25_S3正式验证准备包_r1_20261118"
    / "nli_binding_record.r1.json"
)
AVAILABLE = (BATCH / "corpus.jsonl").exists()


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ① 投影规则：undetermined→failed 归并、分母保留、恒等式校验
def test_projection_rules() -> None:
    p = project_s3_counts_to_s4(10, 8, 1, 1)
    assert p["checked"] == 10 and p["passed"] == 8 and p["failed"] == 2
    assert abs(p["pass_rate"] - 0.8) < 1e-9
    assert p["raw_undetermined"] == 1  # 原始判定保留
    p2 = project_s3_counts_to_s4(10, 9, 0, 1)
    assert p2["failed"] == 1 and abs(p2["pass_rate"] - 0.9) < 1e-9
    assert project_s3_counts_to_s4(0, 0, 0, 0)["pass_rate"] is None
    with pytest.raises(ValueError, match="恒等式不满足"):
        project_s3_counts_to_s4(10, 9, 2, 0)
    with pytest.raises(ValueError, match="不得为负"):
        project_s3_counts_to_s4(5, -1, 3, 3)


# ② RUN_INCOMPLETE 门
def test_run_incomplete_gate() -> None:
    g = run_incomplete_gate("RUN_INCOMPLETE")
    assert g["formal_s4_report"] is False
    assert run_incomplete_gate("COMPLETED")["formal_s4_report"] is True


# ③ 真实运行值填充（合成夹具端到端：替身→候选→v1_r1 manifest）
def test_intake_v1_r1_with_actual_run(tmp_path) -> None:
    sandbox = tmp_path / "private_corpora"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    stub = _make_units_stub_for(batch, sandbox)
    out = sandbox / "eu_run"
    with _trial_env():
        rc = trial_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub),
                "--private-root",
                str(sandbox),
                "--run-id",
                "run-r1-93688",
                "--evidence-units",
            ]
        )
    assert rc == 0
    m = build_intake_v1_r1(out, batch_dir=batch, repo_root=Path(__file__).resolve().parents[2])
    assert m["schema_version"] == INTAKE_SCHEMA_VERSION == "openkb.s2-s3.intake.v1"
    assert m["structure_status"] == STRUCTURE_STATUS
    assert m["value_binding_status"] == "BOUND_TO_ACTUAL_RUN"
    assert m["run_id"] == "run-r1-93688"
    assert m["counts"]["candidates"] == 1 and m["counts"]["generation_attempts"] == 3
    # is_test_output 按实际运行值（true），不因结构冻结改 false
    assert m["is_test_output"] is True
    assert m["mode"] == "test"
    # 三类阻塞分类：验证侧 NLI 不误记为组装失败
    blockers = set(m["blocking_findings"])
    assert "VERIFICATION::NLI_CALIBRATION_NOT_FROZEN" in blockers
    assert "OUTPUT_QUALIFICATION::OUTPUT_IS_TEST_OUTPUT_NOT_FORMAL" in blockers
    assert not any(b.startswith("ASSEMBLY::NLI") for b in blockers)
    assert m["ready_for_s3"] is False
    assert "VERIFICATION::NLI_CALIBRATION_NOT_FROZEN" in m["ready_false_reasons"]
    # count_reconciliation 按实际闭环值（resolved=true），不照抄模板 false
    assert m["count_reconciliation"]["resolved"] is True


# ④ 真实受控运行值核对（原 run：3 请求、2 失败、1 候选）
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_real_run_values(tmp_path) -> None:
    sandbox = tmp_path / "private_corpora"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    # 模拟真实 run 目录形态：空 candidates + 2 失败 + 3 调用
    out = sandbox / "real_like"
    out.mkdir()
    (out / "generation_summary.json").write_text(
        json.dumps(
            {
                "batch_id": "B-2026-11-25",
                "run_id": "run-reallike-93688",
                "is_test_output": True,
                "counts": {"seeds_attempted": 2},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out / "provider_calls.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "batch_id": "B-2026-11-25",
                    "run_id": "run-reallike-93688",
                    "seed_id": f"S{i}",
                    "finish_reason": "stop",
                }
            )
            for i in range(3)
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (out / "generation_failures.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "batch_id": "B-2026-11-25",
                    "seed_id": f"S{i}",
                    "code": "PARSE_INVALID_JSON",
                    "attempt_no": 1,
                    "prompt_fingerprint": "-",
                }
            )
            for i in range(2)
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    m = build_intake_v1_r1(out, batch_dir=batch)
    assert m["counts"] == {
        "source_documents": None,
        "manifest_documents": 11,
        "materialized_documents": 3,
        "seeds": 2,
        "candidates": 0,
        "generation_attempts": 3,
        "generation_successes": 0,
        "generation_failures": 2,
    }
    blockers = set(m["blocking_findings"])
    assert "ASSEMBLY::NO_GENERATED_CANDIDATES" in blockers


# ⑤ NLI 绑定记录读取（若包在环境内：校准未冻结→验证侧阻塞）
@pytest.mark.skipif(not NLI.exists(), reason="NLI 绑定记录不在本环境")
def test_nli_binding_classification() -> None:
    nb = json.loads(NLI.read_text(encoding="utf-8"))
    frozen = bool(nb.get("calibration", {}).get("frozen", False))
    assert frozen is False  # r1 明示：未校准
    # 该缺口归 VERIFICATION 分类（已在 ③ 结构断言覆盖），此处独立留证
