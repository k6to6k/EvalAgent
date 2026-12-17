"""94893：紧凑批处理入口回归——多任务/失败隔离/中断恢复/预算停止/构造建议/质量分层。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    knowledge_coverage,
    quality_report,
    run_batch,
    suggest_pack,
)


class _StubProvider:
    """替身：按任务顺序返回 成功响应 / 空串（解析失败）/ 成功响应。"""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls = 0
        self.last_call_report: dict[str, object] = {
            "model_configured": "stub",
            "model_reported": "stub",
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "latency_ms": 1,
        }

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        raw = self._responses[self.calls] if self.calls < len(self._responses) else ""
        self.calls += 1
        self.last_call_report["request_params"] = {
            "model": model,
            "temperature": temperature,
            "seed": seed,
        }
        return raw


def _ok_stub(idx: int) -> str:
    return json.dumps(
        {
            "status": "generated",
            "question": f"（替身）任务{idx}的约定是什么？",
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            # unit_id 由调用方按当前批次索引填（见 fixture 内构造）
            "evidence_unit_ids": [],
            "answer_points": [],
        },
        ensure_ascii=False,
    )


def _specs(batch: Path, keep: list[str], n: int) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id=f"T{i + 1}",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id=f"run-p{i + 1}",
            keep_chunks=keep,
            knowledge_point=f"知识点{i + 1}" if i == 0 else "知识点1",
            angle=f"角度{i + 1}",
            manual=True,
            manual_reason="主题边界人工指定",
            est_input_tokens=25,  # 97200-Q3：预算上限下 est 缺失/0 被调用前拒绝——夹具补估算
        )
        for i in range(n)
    ]


def test_recovery_and_budget_stop(tmp_path) -> None:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    # 从批次索引取第一个句单元作为合法引用
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    reader = S1BatchReader(
        batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    ctx = reader.check().selected[0]
    idx = build_evidence_unit_index(ctx)
    unit = next(u for i in idx.values() for u in i.units if not u.is_table)
    keep = [c.chunk_id for c in ctx.chunks]

    def ok(i: int) -> str:
        return json.dumps(
            {
                "status": "generated",
                "question": f"（替身）任务{i}的约定是什么？",
                "paraphrases": ["改写一", "改写二"],
                "difficulty": "medium",
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"point": unit.text[:12], "unit_id": unit.unit_id}],
            },
            ensure_ascii=False,
        )

    specs = _specs(batch, keep, 3)
    # T1 成功；T2 空响应（解析失败隔离）；T3 成功
    stub = _StubProvider([ok(1), "", ok(3)])
    root = tmp_path / "batch1"
    with _trial_env():
        ledger = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=10_000,
            est_verify=False,
        )
    st = {t: ledger["tasks"][t]["status"] for t in ledger["tasks"]}
    # T2 空响应 → 任务完成（调用/产物/留痕完整）但 accepted=0 且留 PARSE 失败码（失败隔离）
    assert st == {"T1": "DONE", "T2": "DONE", "T3": "DONE"}, st
    assert ledger["tasks"]["T1"]["accepted"] == 1
    assert ledger["tasks"]["T2"]["accepted"] == 0
    assert "PARSE_INVALID_JSON" in (ledger["tasks"]["T2"].get("failures_by_code") or {})

    # 恢复：DONE 不重复调用（新替身零响应也全跳过）。
    # 96230：run_batch 需执行配置模型名（真实运行重启同样 source .env）——
    # 后续重启调用均在 _trial_env 内（stub-model）。
    stub2 = _StubProvider([])
    with _trial_env():
        ledger2 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub2,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert stub2.calls == 0
    assert (
        ledger2["tasks"]["T2"]["status"] == "DONE" and ledger2["tasks"]["T2"]["accepted"] == 0
    )  # 生成失败已隔离留痕，任务不重跑

    # UNKNOWN：手工构造 CALLING 残留 → 恢复暂停不盲目重试
    lp = root / "task_ledger.json"
    data = json.loads(lp.read_text(encoding="utf-8"))
    data["tasks"]["T3"]["status"] = "CALLING"
    lp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    stub3 = _StubProvider([ok(9)])
    with _trial_env():
        ledger3 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub3,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert ledger3["tasks"]["T3"]["status"] == "UNKNOWN"
    assert stub3.calls == 0  # 未盲目重试

    # 预算停止：cap=0 → 新任务 BUDGET_STOPPED
    specs4 = _specs(batch, keep, 1)
    root4 = tmp_path / "batch4"
    stub4 = _StubProvider([ok(1)])
    with _trial_env():
        ledger4 = run_batch(
            specs4,
            output_root=root4,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub4,
            pre_call_cap=0,
            est_verify=False,
        )
    assert ledger4["tasks"]["T1"]["status"] == "BUDGET_STOPPED"
    assert stub4.calls == 0


def test_suggest_pack_and_quality_layers(tmp_path) -> None:
    sandbox = tmp_path / "pc2"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    sug = suggest_pack(batch, "SEED-000001")
    assert sug["preflight"] == "pass"
    assert sug["manual_required"] is True
    assert any(r["item"] == "theme_boundary" for r in sug["needs_review"])
    # 覆盖与近重复提示（同知识点 → 精确重复计数；不删题）
    led = {
        "tasks": {
            "T1": {"knowledge_point": "既往症额度递增"},
            "T2": {"knowledge_point": "既往症额度递增"},
        }
    }
    cov = knowledge_coverage(led)
    assert cov["exact_duplicates"] == 1
    # 质量分层：构造空目录 run（无产物 → error 口径）；确定性项在 quality_report
    rep = quality_report(sandbox / "no_such_run")
    assert "error" in rep
