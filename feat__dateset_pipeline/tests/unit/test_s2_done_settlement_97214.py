"""97214-①：DONE 分支统一结算回归（真实 DONE 路径，非异常路径替代）。

缺陷复现（修复前）：DONE 分支在 _apply_settlement 之后用 isinstance(usage, dict)
重计 known_usage_calls 并覆盖 requests_usage_unknown——usage 只有 prompt_tokens、
缺 total/completion 时，结算按唯一认定规则判 unknown，旧段误判 known 并把
requests_usage_unknown 清零。修复后：账本/批级索引/预留三方与结算结果一致。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    batch_intake_index,
    run_batch,
    settle_ledger_usage,
)


class _PromptOnlyUsageProvider(_StubProvider):
    """真实 DONE 路径：响应合法、报告 usage 只有 prompt_tokens（缺 total/completion）。"""

    def __init__(self) -> None:
        super().__init__([_ok_stub(1)])
        self.last_call_report["usage"] = {"prompt_tokens": 2732}


class _DerivedUsageProvider(_StubProvider):
    """真实 DONE 路径：报告 usage 缺 total 但 prompt+completion 齐（推导成立）。"""

    def __init__(self) -> None:
        super().__init__([_ok_stub(2)])
        self.last_call_report["usage"] = {"prompt_tokens": 2732, "completion_tokens": 364}


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return batch, ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, run_id: str, keep: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=25,
    )


def test_done_branch_prompt_only_usage_stays_unknown(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    with _trial_env():
        led = run_batch(
            [_spec(batch, "run-po", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_PromptOnlyUsageProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    e = led["tasks"]["T"]
    assert e["status"] == "DONE", e  # 真实 DONE 分支（非异常路径替代）
    # 唯一认定：只有 prompt_tokens、缺 total/completion → 推导不成立 → unknown
    assert e["requests_usage_unknown"] == 1, e  # 修复前被旧段清零（isinstance 误判 known）
    assert e["usage"] == 0 and led["usage_total"] == 0
    assert e["est_reserved"] == 25 + 2048 + 2, e.get("est_reserved")
    # 批级索引同源
    idx = batch_intake_index(root)
    (run_entry,) = idx["runs"]
    assert run_entry["requests_usage_unknown"] == 1 and run_entry["usage_known_sum"] == 0
    # 幂等重结算一致（unknown 标记存活）
    assert settle_ledger_usage(root)["per_task"]["T"]["calls_usage_unknown"] == 1


def test_done_branch_derived_usage_counts_known(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    with _trial_env():
        led = run_batch(
            [_spec(batch, "run-dv", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_DerivedUsageProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    e = led["tasks"]["T"]
    assert e["status"] == "DONE", e
    assert e["usage"] == 2732 + 364, e  # 推导 total=prompt+completion
    assert e["usage_derived_calls"] == 1, e
    assert e["requests_usage_unknown"] == 0
    assert led["usage_total"] == 3096
    assert "est_reserved" not in e, "全 known 且 usage 到账——无预留残留"
    idx = batch_intake_index(root)
    (run_entry,) = idx["runs"]
    assert run_entry["usage_known_sum"] == 3096


# ---------------------------------------------------------------------------
# 97214-②：generate.run 终态分项与对账——既有实现证据核实（97200 @L206-207 字段、
# L968/970 run 循环递增、L1013-1014 终态和交叉校验），本测试补 counts 分项直读断言。
# ---------------------------------------------------------------------------


def test_q2_evidence_provider_error_and_archive_counts(tmp_path, monkeypatch) -> None:
    from openkb_eval.datasets.builder.s2_generate import generate as gen_mod

    batch, keep = _batch(tmp_path)

    # provider_error：真实 run→summary.counts.provider_error==1（终态和==任务数）
    class _ErrProvider(_StubProvider):
        def __init__(self) -> None:
            super().__init__([])

        def complete(self, prompt, **kw):  # noqa: ANN003
            raise RuntimeError("gateway 502 (97214 evidence)")

    with _trial_env():
        run_batch(
            [_spec(batch, "run-pe", keep)],
            output_root=tmp_path / "root-pe",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_ErrProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    summary_pe = json.loads(
        (tmp_path / "root-pe" / "run-pe" / "generation_summary.json").read_text(encoding="utf-8")
    )
    assert summary_pe["counts"]["provider_error"] == 1, summary_pe["counts"]
    closure = summary_pe["terminal_state_closure"]
    assert closure["closed"] is True and closure["failures_total"] == 1

    # archive_failed：请求留档写盘失败 → counts.archive_failed==1 + 零调用
    monkeypatch.setattr(
        gen_mod, "archive_request_body", lambda **kw: (_ for _ in ()).throw(OSError("disk full"))
    )
    with _trial_env():
        run_batch(
            [_spec(batch, "run-af", keep)],
            output_root=tmp_path / "root-af",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    summary_af = json.loads(
        (tmp_path / "root-af" / "run-af" / "generation_summary.json").read_text(encoding="utf-8")
    )
    assert summary_af["counts"]["archive_failed"] == 1, summary_af["counts"]
    assert summary_af["provider"]["calls_total"] == 0
    assert summary_af["terminal_state_closure"]["closed"] is True
    monkeypatch.undo()
