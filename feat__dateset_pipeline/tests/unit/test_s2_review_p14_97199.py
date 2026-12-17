"""97199：异常路径审查修复回归——P1 解析严格化 / P2 统计闭合 / P3 调用与尝试分开 / P4 预算决策汇总。

- P1：answer_points 与 evidence_unit_ids 结构非法（非 list / 元素非法 / 缺失 null /
  混合合法与非法项）→ 整体 INVALID_STRUCTURE，错误位置精确到字段与索引，引用
  provider_calls.jsonl 原始响应；不静默过滤/转换/补齐（无部分接受）。
- P2：每任务互斥终态；summary.terminal_state_closure 与处理任务数闭合；
  REQUEST_ARCHIVE_FAILED 已入 failures_by_code（96730 起覆盖，本测试给证据）；
  任务/调用/预算决策三个分母分开。
- P3：attempt_no 语义不变（首次尝试=1）；call_attempted 区分调用前/后失败并
  以 call_ref 关联 provider_calls 序号；历史不回写（不触碰任何既有 run 目录）。
- P4：混合放行/阻断 decisions 全量统计；decisions_total 为决策次数分母。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _trial_env  # noqa: E402
from test_s2_review_findings_97190 import _dual_chunk_batch, _spec  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.generate import (  # noqa: E402
    _parse_units_output,
    summarize_budget_decisions,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    _make_context,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.parsing import ParseFailure  # noqa: E402


def _idx(tmp_path: Path):
    batch, c1, c2 = _dual_chunk_batch(tmp_path)
    spec = _spec(batch, "run-p14", [c1, c2], [])
    return batch, c1, c2, build_evidence_unit_index(_make_context(spec))


def _ok_body(uid: str) -> dict:
    return {
        "status": "generated",
        "question": "免现金住院服务的使用有什么要求？",
        "evidence_unit_ids": [uid],
        "answer_points": [
            {"point": "申请须提前五个工作日提交（概括表述）", "unit_id": uid},
            {"point": "服务覆盖三十一省", "unit_id": uid},
        ],
    }


# ---------------------------------------------------------------------------
# P1：解析严格化（正常样例 + 非法矩阵）
# ---------------------------------------------------------------------------


def test_p1_normal_sample_still_parses(tmp_path) -> None:
    batch, c1, c2, idx = _idx(tmp_path)
    uid = next(iter(idx[next(iter(idx))].units)).unit_id
    from openkb_eval.datasets.builder.s2_generate.parsing import ParsedGeneration

    outcome = _parse_units_output(json.dumps(_ok_body(uid)), idx, seed_id="SEED-000001")
    assert isinstance(outcome, ParsedGeneration), getattr(outcome, "message", None)


def test_p1_invalid_structures_rejected_wholesale_with_location(tmp_path) -> None:
    batch, c1, c2, idx = _idx(tmp_path)
    uid = next(iter(idx[next(iter(idx))].units)).unit_id
    cases = [
        # (名称, 变异函数, 期望 message 片段, 是否 P1 结构层错误消息[带原始响应引用])
        (
            "answer_points 为字符串",
            lambda b: b.update(answer_points="abc"),
            "answer_points 必须为 list",
            True,
        ),
        (
            "answer_points 为字典",
            lambda b: b.update(answer_points={"0": b["answer_points"][0]}),
            "answer_points 必须为 list",
            True,
        ),
        (
            "answer_points 为 null/缺失",
            lambda b: b.update(answer_points=None),
            "缺失或为 null",
            True,
        ),
        (
            "answer_points 混合合法+非法项",
            lambda b: b["answer_points"].insert(1, "合法项后面的字符串项"),
            "answer_points[1] 必须为对象",
            True,
        ),
        (
            "answer_points 含字典嵌套 null 值项",
            lambda b: b["answer_points"].append({"point": None, "unit_id": uid}),
            "回填被拒",
            False,  # 回填层语义拒绝（对象本身结构合法）——同样整体拒绝不静默过滤
        ),
        (
            "evidence_unit_ids 为字符串",
            lambda b: b.update(evidence_unit_ids="e00000"),
            "evidence_unit_ids 必须为 list",
            True,
        ),
        (
            "evidence_unit_ids 为 null",
            lambda b: b.update(evidence_unit_ids=None),
            "缺失或为 null",
            True,
        ),
        (
            "evidence_unit_ids 元素为整数",
            lambda b: b.update(evidence_unit_ids=[123]),
            "evidence_unit_ids[0] 类型非法",
            True,
        ),
        (
            "evidence_unit_ids 元素为布尔",
            lambda b: b.update(evidence_unit_ids=[True]),
            "evidence_unit_ids[0] 类型非法",
            True,
        ),
        (
            "evidence_unit_ids 元素为空串",
            lambda b: b.update(evidence_unit_ids=[""]),
            "evidence_unit_ids[0] 类型非法",
            True,
        ),
        (
            "evidence_unit_ids 元素为字典",
            lambda b: b.update(evidence_unit_ids=[{"id": 1}]),
            "evidence_unit_ids[0] 类型非法",
            True,
        ),
    ]
    for name, mutate, frag, is_p1_layer in cases:
        body = _ok_body(uid)
        mutate(body)
        outcome = _parse_units_output(json.dumps(body), idx, seed_id="SEED-000001")
        assert isinstance(outcome, ParseFailure), name
        assert outcome.code.value == "PARSE_INVALID_STRUCTURE", (name, outcome.code)
        assert frag in outcome.message, (name, outcome.message)
        if is_p1_layer:
            assert "provider_calls.jsonl" in outcome.message, (name, "须引用原始响应留痕位置")


def test_p1_no_silent_filtering_partial_accept(tmp_path) -> None:
    """混合合法/非法项不得静默过滤——一条非法即整体拒绝（无部分接受）。"""
    batch, c1, c2, idx = _idx(tmp_path)
    uid = next(iter(idx[next(iter(idx))].units)).unit_id
    body = _ok_body(uid)
    body["answer_points"].append(42)  # 合法 2 条 + 非法 1 条
    outcome = _parse_units_output(json.dumps(body), idx, seed_id="SEED-000001")
    assert isinstance(outcome, ParseFailure)
    assert "answer_points[2]" in outcome.message, outcome.message


# ---------------------------------------------------------------------------
# P2 + P3：统计闭合 / 调用与尝试分开（真实编排 run，离线替身）
# ---------------------------------------------------------------------------


class _CannotProvider:
    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        return json.dumps({"status": "cannot_generate", "reason": "offline-p2"}, ensure_ascii=False)


class _BadStructProvider:
    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        return json.dumps(
            {
                "status": "generated",
                "question": "q?",
                "evidence_unit_ids": [123],  # 元素非法
                "answer_points": [{"point": "p", "unit_id": "x"}],
            },
            ensure_ascii=False,
        )


def _run(tmp_path: Path, run_id: str, provider, batch, keep):
    out = tmp_path / f"out-{run_id}"
    with _trial_env():
        led = run_batch(
            [_spec(batch, run_id, keep, [])],
            output_root=out,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=provider,
            pre_call_cap=99_999,
            est_verify=False,
        )
    return led["tasks"]["T-97190"], out


def test_p2_p3_closure_and_call_attempted_semantics(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "stub-model-97199")
    batch, c1, c2 = _dual_chunk_batch(tmp_path)

    # 场景 A：解析结构失败（调用已发生）——call_attempted=True + call_ref=1
    entry, out = _run(tmp_path, "run-p3-parse", _BadStructProvider(), batch, [c1, c2])
    assert entry["failures_by_code"].get("PARSE_INVALID_STRUCTURE") == 1, entry
    summary = json.loads((out / "run-p3-parse/generation_summary.json").read_text(encoding="utf-8"))
    closure = summary["terminal_state_closure"]
    assert closure["tasks_attempted"] == 1 and closure["accepted"] == 0
    assert closure["failures_total"] == 1 and closure["closed"] is True
    failures = json.loads(
        (out / "run-p3-parse/generation_failures.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert failures["attempt_no"] == 1, "尝试序号语义不变（首次尝试）"
    assert failures["call_attempted"] is True and failures["call_ref"] == 1, failures

    # 场景 B：请求留档失败（未发送）——call_attempted=False、无 call_ref；
    # 且 REQUEST_ARCHIVE_FAILED 入账（96730 起覆盖，闭合证据）
    from openkb_eval.datasets.builder.s2_generate import generate as gen_mod

    def _boom(**kwargs):  # noqa: ARG001
        raise OSError("disk full (97199 test)")

    monkeypatch.setattr(gen_mod, "archive_request_body", _boom)
    entry_b, out_b = _run(tmp_path, "run-p3-arch", _CannotProvider(), batch, [c1, c2])
    assert entry_b["failures_by_code"].get("REQUEST_ARCHIVE_FAILED") == 1, entry_b
    summary_b = json.loads(
        (out_b / "run-p3-arch/generation_summary.json").read_text(encoding="utf-8")
    )
    assert summary_b["terminal_state_closure"]["closed"] is True
    assert summary_b["terminal_state_closure"]["failures_total"] == 1
    assert summary_b["provider"]["calls_total"] == 0, "留档失败必须零调用（fail-closed）"
    failures_b = json.loads(
        (out_b / "run-p3-arch/generation_failures.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    )
    assert failures_b["attempt_no"] == 1 and failures_b["call_attempted"] is False
    assert failures_b["call_ref"] is None
    monkeypatch.undo()

    # 场景 C：cannot_generate（调用已发生、留档成功）——闭合 + call_attempted
    entry_c, out_c = _run(tmp_path, "run-p2-cg", _CannotProvider(), batch, [c1, c2])
    assert entry_c["failures_by_code"].get("PROVIDER_CANNOT_GENERATE") == 1
    summary_c = json.loads(
        (out_c / "run-p2-cg/generation_summary.json").read_text(encoding="utf-8")
    )
    assert summary_c["terminal_state_closure"]["closed"] is True
    assert summary_c["provider"]["calls_total"] == 1
    # 分母分开：调用数（provider_calls）≠ 任务数（closure）≠ 预算决策数
    bc = summary_c["budget_check"]
    assert bc["decisions_total"] == 1 and sum(bc["decisions"].values()) == bc["decisions_total"]


# ---------------------------------------------------------------------------
# P4：预算决策汇总（混合放行/阻断全量统计）
# ---------------------------------------------------------------------------


def test_p4_mixed_verdicts_all_counted() -> None:
    from openkb_eval.datasets.builder.s2_generate.budget import BudgetDecision

    def _d(verdict: str) -> BudgetDecision:
        return BudgetDecision(
            mode="estimate",
            verdict=verdict,
            est_input_tokens=100,
            budget_total=None,
            context_window=None,
            request_max_tokens=None,
            margin_tokens=None,
            chars_per_token=None,
        )

    decisions = [
        ("S1", _d("estimate_pass")),
        ("S2", _d("blocked_context_too_long")),
        ("S3", _d("estimate_pass")),
    ]
    counts, total = summarize_budget_decisions(decisions)
    assert counts == {"estimate_pass": 2, "blocked_context_too_long": 1}
    assert total == 3, "决策次数=全部实际 decision 数（非首种去重）"
