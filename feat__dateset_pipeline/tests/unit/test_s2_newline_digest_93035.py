"""跨平台写盘/摘要修复回归（需求 93035）：零模型调用。

复现郑松屹 D4 失败根因（Windows 文本模式 CRLF 翻译 + 字符串摘要）并验证修复：
① 所有共享写盘路径落盘字节为 LF（无 \\r），UTF-8；
② summary 摘要 = 最终落盘字节复算（非写入前字符串）；
③ 接收检查（delivery_check）字节级比对，不做换行归一化——LF 声明与 CRLF
   落盘（人工构造传输差异）必须报错，不得自动归一化通过。
注：本机为 Linux（newline="\\n" 恰为默认），断言依据是「显式 newline 保证
任意平台一致」+ 人工注入 CRLF 的负例路径；不宣称 Windows 平台独立验证。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.delivery_check import (
    check_delivery,
)
from openkb_eval.datasets.builder.s2_generate.delivery_check import (
    main as check_main,
)
from openkb_eval.datasets.builder.s2_generate.qad4 import (
    load_materials as qad4_load,
)
from openkb_eval.datasets.builder.s2_generate.qad4 import (
    run_qad4_offline,
)
from openkb_eval.datasets.builder.s2_generate.qad5 import (
    load_samples as qad5_load,
)
from openkb_eval.datasets.builder.s2_generate.qad5 import (
    run_qad5_offline,
)

REPO = Path(__file__).resolve().parents[2]


def _assert_lf_only(d: Path) -> None:
    for p in sorted(d.rglob("*")):
        if p.is_file():
            raw = p.read_bytes()
            assert b"\r" not in raw, f"{p.name} 含 CR 字节（跨平台写盘未统一 LF）"
            raw.decode("utf-8")  # UTF-8 可解码


def _assert_digest_matches_bytes(d: Path, name: str) -> None:
    s = json.loads((d / "summary.json").read_text(encoding="utf-8"))
    declared = s["delivery_digests"][name]
    actual = hashlib.sha256((d / name).read_bytes()).hexdigest()
    assert declared == actual, f"{name} 摘要非落盘字节复算"


# ① D4 原命令复跑（郑松屹失败场景的 Linux 侧复现路径）：落盘 LF + 摘要=字节
def test_d4_original_command_after_fix(tmp_path) -> None:
    mats = qad4_load(REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl")
    scan = tmp_path / "scan"
    scan.mkdir()
    out = tmp_path / "out"
    s = run_qad4_offline(materials=mats, out_dir=out, data_root=scan, batch_id="FIX-D4-93035")
    assert s["counts"]["candidates"] == 3
    _assert_lf_only(out)
    _assert_digest_matches_bytes(out, "candidates.jsonl")
    errors, _ = check_delivery(
        out,
        "QA-D4",
        reference_dir=REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl",
    )
    assert errors == []


# ② D5 离线构造：同一保证
def test_d5_offline_after_fix(tmp_path) -> None:
    mats = qad5_load(REPO / "data/s2_integration/qad5_offline_samples_20261115/samples_v2.jsonl")
    scan = tmp_path / "scan"
    scan.mkdir()
    out = tmp_path / "out"
    run_qad5_offline(materials=mats, out_dir=out, data_root=scan, batch_id="FIX-D5-93035")
    _assert_lf_only(out)
    _assert_digest_matches_bytes(out, "candidates.jsonl")


# ③ D3 批量写盘（run_batch 直调替身，覆盖 candidates+provider_calls+summary 三文件）
def test_d3_batch_writes_after_fix(tmp_path) -> None:
    sys.path.insert(0, str(REPO))
    from openkb_eval.datasets.builder.s2_generate.qad3_batch import run_batch
    from tests.unit.test_s2_delivery_check_92511 import STUB_GOOD, STUB_GOOD2  # 复用固定替身

    class _Stub:
        def __init__(self) -> None:
            self.responses = [STUB_GOOD, STUB_GOOD2]
            self.calls = 0

        def complete(self, prompt, *, model, temperature, seed):
            raw = self.responses[self.calls]
            self.calls += 1
            return raw

    batch = tmp_path / "batch"
    shutil.copytree(REPO / "data/s2_integration/qad3_selected4_20261115", batch)
    out = tmp_path / "out"
    s = (
        run_batch(
            batch_dir=batch,
            output_dir=out,
            provider=_Stub(),
            model_name="stub",
            budget_config=None,
            request_cap=2,
            dedup_scan_root=tmp_path,
        )
        if False
        else None
    )
    # budget_config=None 会被 check_budget 拒绝——构造真实预算
    from openkb_eval.datasets.builder.s2_generate.budget import BudgetConfig

    bc = BudgetConfig(
        context_window=10**6,
        max_output_tokens=128000,
        request_max_tokens=4096,
        chars_per_token=2.2,
        margin_ratio=0.1,
        output_limit_param="max_tokens",
    )
    s = run_batch(
        batch_dir=batch,
        output_dir=out,
        provider=_Stub(),
        model_name="stub",
        budget_config=bc,
        request_cap=2,
        dedup_scan_root=tmp_path,
    )
    assert s["counts"]["accepted"] == 2
    _assert_lf_only(out)
    _assert_digest_matches_bytes(out, "candidates.jsonl")
    _assert_digest_matches_bytes(out, "provider_calls_sanitized.jsonl")


# ④ 接收检查不得归一化换行：把 LF 落盘改写为 CRLF（模拟传输差异）→ 必须报错
def test_delivery_check_rejects_crlf_no_normalization(tmp_path) -> None:
    mats = qad4_load(REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl")
    scan = tmp_path / "scan"
    scan.mkdir()
    out = tmp_path / "out"
    run_qad4_offline(materials=mats, out_dir=out, data_root=scan, batch_id="CRLF-D4")
    # 人为把 candidates.jsonl 换成 CRLF 字节（传输/另平台写入形态）
    raw = (out / "candidates.jsonl").read_bytes()
    (out / "candidates.jsonl").write_bytes(raw.replace(b"\n", b"\r\n"))
    errors, _ = check_delivery(out, "QA-D4")
    assert any("指纹不一致" in e for e in errors)  # 字节级不一致必须报错
    assert check_main(["--dataset", "QA-D4", "--run-dir", str(out)]) == 2


# ⑤ D5 回答输入适配：落盘 LF + 摘要字节复算
def test_qad5_answers_writes_after_fix(tmp_path) -> None:
    from openkb_eval.datasets.builder.s2_generate.qad5_answers import run_qad5_answer_ingest

    rec = {
        "case_id": "QAD5-0001",
        "question_used": "q",
        "answer": "a",
        "citations": [{"doc_id": "d", "span": "s", "score": 0.9}],
        "latency_ms": 1,
        "tokens_in": 1,
        "tokens_out": 1,
        "refusal": False,
        "refusal_reason": None,
        "error_code": None,
        "captured_at": "t",
        "capture_source": "test-fixture",
        "is_test_fixture": True,
        "run_id": "r1",
    }
    rp = tmp_path / "rec.jsonl"
    rp.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    out = tmp_path / "out"
    run_qad5_answer_ingest(
        records_path=rp,
        candidates_path=REPO / "data/s2_integration/qad5_offline_run_20261115/candidates.jsonl",
        out_dir=out,
    )
    _assert_lf_only(out)
    _assert_digest_matches_bytes(out, "diagnostic_inputs.jsonl")
