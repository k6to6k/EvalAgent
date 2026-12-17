"""103909：run_batch 冻结预检前置门（显式开关）回归——零模型调用。

默认关闭（既有入口行为不变）；freeze_precheck=True 时退回任务记
SKIPPED_PRECHECK_RETURN 且不调用模型（不消耗请求额度）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec, run_batch  # noqa: E402


def _spec(batch: Path, tid: str, run_id: str, *, target_units: list[str]) -> TaskSpec:
    seed = json.loads((batch / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines()[0])
    return TaskSpec(
        task_id=tid, batch_dir=batch, seed_id=seed["seed_id"], run_id=run_id,
        keep_chunks=seed["chunk_ids"], restriction_chunks=[], contextual_chunks=[],
        knowledge_point="任意知识点", angle="", manual=True, manual_reason="测试",
        est_input_tokens=100, target_unit_ids=target_units,
    )


def _batch(tmp_path: Path) -> Path:
    root = tmp_path / "private_corpora"
    root.mkdir()
    batch = _make_private_batch(root, batch_id="B-GATE")
    # 声明登记历史（run_batch 编号入口约束）
    registry = root / "registry"
    (registry / "old_run").mkdir(parents=True)
    (registry / "old_run" / "candidates.jsonl").write_text("", encoding="utf-8")
    return batch


def test_precheck_gate_off_by_default(tmp_path) -> None:
    batch = _batch(tmp_path)
    root = batch.parent
    out = root / "gate_off_run"
    specs = [_spec(batch, "T001", "run-g1", target_units=[])]  # F5 会退回的形态
    with _trial_env():
        ledger = run_batch(
            specs, output_root=out, id_scan_root=root / "registry",
            provider=_StubNoCall(), pre_call_cap=10,
        )
    assert ledger["tasks"]["T001"]["status"] != "SKIPPED_PRECHECK_RETURN"


def test_precheck_gate_on_returns_task_without_model_call(tmp_path) -> None:
    batch = _batch(tmp_path)
    root = batch.parent
    out = root / "gate_on_run"
    specs = [_spec(batch, "T001", "run-g2", target_units=[])]  # target 缺失 → F5 退回
    with _trial_env():
        ledger = run_batch(
            specs, output_root=out, id_scan_root=root / "registry",
            provider=_StubNoCall(), pre_call_cap=10, freeze_precheck=True,
        )
    entry = ledger["tasks"]["T001"]
    assert entry["status"] == "SKIPPED_PRECHECK_RETURN"
    assert any(f["code"] == "TARGET_UNIT_REQUIRED" for f in entry["precheck_findings"])
    assert not entry.get("requests_made")  # 未发起调用
    assert ledger["freeze_precheck_summary"]["returned"] == 1


class _StubNoCall:
    """任何调用都视为测试失败（预检退回不得触达 provider）。"""

    model_name = "stub"

    def __getattr__(self, name):  # pragma: no cover - 仅在误调用时触达
        raise AssertionError("预检退回任务不得调用 provider")
