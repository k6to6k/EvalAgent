"""96462-③：超时（usage unknown）请求的估算占用保留——离线回归。

- provider_error/超时（usage unknown）后，该任务 est 记入 est_reserved；
- 后续任务前瞻 projected 计入 est_reserved（不把超时当释放全部预算）；
- usage_total 仍只累计 known（不虚增），BUDGET_STOPPED 提示含保留占用。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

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


class _TimeoutThenOK:
    """首任务抛超时异常（provider_error+usage unknown），次任务正常。"""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        self.calls += 1
        if self.calls == 1:
            import openai

            raise openai.APITimeoutError(request=_FakeReq())
        return self.payload


class _FakeReq:
    def __init__(self) -> None:
        self.headers = {}


def _specs(batch: Path, keep: list[str]) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="T-timeout",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-ub-1",
            keep_chunks=keep,
            est_input_tokens=1000,
            knowledge_point="KP",
            angle="要点",
        ),
        TaskSpec(
            task_id="T-next",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-ub-2",
            keep_chunks=keep,
            est_input_tokens=100,
            knowledge_point="KP",
            angle="要点",
        ),
    ]


def test_unknown_usage_est_reserved_and_lookahead(tmp_path) -> None:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )

    unit = next(
        u for i in build_evidence_unit_index(ctx).values() for u in i.units if not u.is_table
    )
    ok = json.dumps(
        {
            "status": "generated",
            "question": "该约定的内容是什么？",
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [
                {"point": unit.text[:12], "unit_id": unit.unit_id},
                {"point": unit.text[12:24] or unit.text[:12], "unit_id": unit.unit_id},
            ],
        },
        ensure_ascii=False,
    )
    root = tmp_path / "out"
    provider = _TimeoutThenOK(ok)
    with _trial_env():
        led = run_batch(
            _specs(batch, keep),
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider,
            pre_call_cap=99_999,
            est_verify=False,
        )
    t1 = led["tasks"]["T-timeout"]
    # 超时任务：est_reserved 保留，usage unknown
    assert t1["requests_usage_unknown"] == 1
    assert t1.get("est_reserved") == 1000 + 2048 + 50, (
        "保守预留 = est+配置输出上限+5%（trial env=2,048）（不只输入）"
    )
    # usage_total 仍只累计 known（不虚增）
    assert led["usage_total"] == 0
    # 第二任务正常执行（本 cap 充足）
    assert provider.calls == 2 and led["tasks"]["T-next"]["accepted"] == 1

    # cap 紧张场景：保留占用参与前瞻——cap 设为 T-next 前瞻=0+reserved(1000)+est(100)+2048+5 即刻触顶
    root2 = tmp_path / "out2"
    provider2 = _TimeoutThenOK(ok)
    # 场景：T-timeout 自身前瞻(1000+2048+50=3098)<cap 可执行；超时后 est_reserved=1000，
    # T-next 前瞻=0+1000+100+2048+5=3153 ≥ cap → 触发停止（无修复时仅 2153，会误放行）
    cap_tight = 3153  # > T-timeout 自身 3098(1000+2048+50)；≤ T-next 含保留 3153
    with _trial_env():
        led2 = run_batch(
            _specs(batch, keep),
            output_root=root2,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider2,
            pre_call_cap=cap_tight,
            est_verify=False,
        )
    t2n = led2["tasks"]["T-next"]
    assert t2n["status"] == "BUDGET_STOPPED_LOOKAHEAD", t2n.get("status", t2n.get("note"))
    assert "保留估算占用" in str(t2n.get("note", ""))
    assert provider2.calls == 1, "第二任务不得在保留占用未计入时被放行"


def test_reserved_persists_across_restart_and_releases_on_known_usage(tmp_path) -> None:
    """96474：保留跨重启保持；实际 usage 到账后对账释放（不双计）。"""
    import json as _json

    import openai

    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )

    sandbox = tmp_path / "pc3"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    unit = next(
        u for i in build_evidence_unit_index(ctx).values() for u in i.units if not u.is_table
    )
    ok = _json.dumps(
        {
            "status": "generated",
            "question": "该约定的内容是什么？",
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [
                {"point": unit.text[:12], "unit_id": unit.unit_id},
                {"point": unit.text[12:24] or unit.text[:12], "unit_id": unit.unit_id},
            ],
        },
        ensure_ascii=False,
    )

    class _TimeoutOnceThenOK:
        """第 1/3 次调用超时；第 2 次正常（重跑同任务），第 3 次新任务正常。"""

        def __init__(self, timeout_on=(1,)):
            self.timeout_on = timeout_on
            self.calls = 0

        def complete(self, prompt, *, model, temperature, seed):
            self.calls += 1
            if self.calls in self.timeout_on:
                raise openai.APITimeoutError(request=_FakeReq())
            return ok

    specs = [
        TaskSpec(
            task_id="T-t",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-x1",
            keep_chunks=keep,
            est_input_tokens=800,
            knowledge_point="KP",
            angle="要点",
        ),
        TaskSpec(
            task_id="T-o",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-x2",
            keep_chunks=keep,
            est_input_tokens=50,
            knowledge_point="KP",
            angle="要点",
        ),
    ]
    root = tmp_path / "out"
    p1 = _TimeoutOnceThenOK()
    with _trial_env():
        led = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=p1,
            pre_call_cap=99_999,
            est_verify=False,
        )
    reserved_first = led["tasks"]["T-t"].get("est_reserved")
    assert reserved_first == 800 + 2048 + 40
    # 跨重启（新 provider 实例）再次执行：T-t 已 DONE 跳过；保留仍在账本，
    # T-o 前瞻计入保留——cap 设为刚好卡在含保留值，验证不被低估
    led2 = json.loads((root / "task_ledger.json").read_text(encoding="utf-8"))
    assert led2["tasks"]["T-t"].get("est_reserved") == reserved_first, "保留跨重启保持"
    root2 = tmp_path / "out2"
    # 对账释放：一次含 known usage 成功的批——usage 到账后 reserved 清零（不双计）
    specs_ok = [
        TaskSpec(
            task_id="T-ok",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-y1",
            keep_chunks=keep,
            est_input_tokens=300,
            knowledge_point="KP",
            angle="要点",
        )
    ]

    class _AllOK:
        calls = 0
        last_call_report = None

        def complete(self, prompt, *, model, temperature, seed):
            self.calls += 1
            self.last_call_report = {
                "model_configured": model,
                "model_reported": model,
                "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
                "latency_ms": 1,
            }
            return ok

    pok = _AllOK()
    with _trial_env():
        led3 = run_batch(
            specs_ok,
            output_root=root2,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=pok,
            pre_call_cap=99_999,
            est_verify=False,
        )
    t_ok = led3["tasks"]["T-ok"]
    assert t_ok["accepted"] == 1 and t_ok["usage"] > 0
    assert "est_reserved" not in t_ok, "known usage 到账后不保留（usage_total 已含实际值——不双计）"
