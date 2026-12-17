"""96257：任务账本时间留痕——真实开始/结束/暂停/恢复时间与 attempt 身份。

- started_at（CALLING 时）/ ended_at（DONE/FAILED/UNKNOWN）为 UTC ISO-8601；
- attempt_id = task_id@run_id（attempt 身份）；请求身份沿用 requests_made +
  provider_calls 留痕；
- infra_paused_at 暂停时间；infra_resume_record.resumed_at 恢复时间；
- 历史条目缺失时间不补造（仅对老账本加 time_records_policy 说明，不回填）。"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_infra_failure_95966 import _NotFound404Provider  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


def _specs(batch: Path, keep: list[str]) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="T1",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-lt-t1",
            keep_chunks=keep,
            est_input_tokens=15,
        ),
        TaskSpec(
            task_id="T2",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-lt-t2",
            keep_chunks=keep,
            est_input_tokens=15,
        ),
    ]


def _iso(value: object) -> datetime:
    assert isinstance(value, str), f"时间须为字符串：{value!r}"
    return datetime.fromisoformat(value)


def test_ledger_records_start_end_and_attempt_identity(tmp_path) -> None:
    """成功任务：started_at≤ended_at、attempt_id、账本含时间口径说明。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]

    class _OkStub:
        calls = 0

        def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
            self.calls += 1
            return json.dumps({"status": "cannot_generate", "reason": "stub"}, ensure_ascii=False)

    root = tmp_path / "out"
    stub = _OkStub()
    with _trial_env():
        led = run_batch(
            _specs(batch, keep)[:1],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
        )
    t1 = led["tasks"]["T1"]
    assert t1["status"] == "DONE"
    assert t1["attempt_id"] == "T1@run-lt-t1"
    assert _iso(t1["started_at"]) <= _iso(t1["ended_at"])
    assert "time_records_policy" in led and "不补造" in led["time_records_policy"]


def test_ledger_records_pause_and_resume_times(tmp_path) -> None:
    """404 首败：T1 ended_at+批 infra_paused_at；重启未解除 T2 held_at、
    显式解除留 resumed_at。"""
    sandbox = tmp_path / "pc2"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    specs = _specs(batch, keep)
    root = tmp_path / "out2"
    with _trial_env():
        led = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NotFound404Provider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    t1, t2 = led["tasks"]["T1"], led["tasks"]["T2"]
    assert t1["status"] == "DONE" and "ended_at" in t1 and "started_at" in t1
    assert _iso(t1["started_at"]) <= _iso(t1["ended_at"])
    assert led["infra_paused"] is True and "infra_paused_at" in led
    assert t2["status"] == "PENDING"
    # 重启未解除：T2 → INFRA_HOLD（held_at），零调用
    with _trial_env():
        led2 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NotFound404Provider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led2["tasks"]["T2"]["status"] == "INFRA_HOLD"
    assert "held_at" in led2["tasks"]["T2"]
    # 显式解除：留 resumed_at 恢复时间
    with _trial_env():
        led3 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NotFound404Provider(),
            pre_call_cap=99_999,
            est_verify=False,
            resume_infra_paused="客户端根因已修复并经离线传输验证（测试依据）",
        )
    rec = led3["infra_resume_record"]
    assert _iso(rec["resumed_at"]) >= _iso(led["infra_paused_at"])


def test_historical_ledger_times_not_backfilled(tmp_path) -> None:
    """历史账本（无时间字段）只加口径说明，不回填任务时间。"""
    sandbox = tmp_path / "pc3"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    root = tmp_path / "out3"
    root.mkdir()
    # 手工构造历史形态账本（95959 实际形态：无时间字段、两任务 DONE）
    legacy = {
        "tasks": {
            "T1": {"status": "DONE", "run_id": "run-legacy-1", "usage_total": 0, "accepted": 0}
        },
        "usage_total": 0,
    }
    (root / "task_ledger.json").write_text(
        json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    class _NoCall:
        calls = 0

        def complete(self, *a, **k):  # noqa: ANN002, ANN003, ARG002
            raise AssertionError("不应被调用（DONE 跳过）")

    with _trial_env():
        led = run_batch(
            _specs(batch, keep)[:1],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NoCall(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    # 历史条目保持无时间字段（不补造）；账本仅补口径说明
    assert "started_at" not in led["tasks"]["T1"]
    assert "ended_at" not in led["tasks"]["T1"]
    assert "time_records_policy" in led
    # 96257：无暂停标记的历史账本 + 显式解除依据 → 声明留痕（不虚构暂停时间）
    with _trial_env():
        led_r = run_batch(
            _specs(batch, keep)[:1],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NoCall(),
            pre_call_cap=99_999,
            est_verify=False,
            resume_infra_paused="客户端根因已修复并经离线传输验证（测试依据）",
        )
    rec = led_r["infra_resume_record"]
    assert rec["basis"].startswith("客户端根因已修复")
    assert "不补造暂停时间" in rec["note"]
    assert "infra_paused_at" not in led_r  # 未虚构暂停时间
