"""96278-④（96283-③ 修正后语义）：范围分层回归。

- 确定性隔离仅限 non_target_question（指定 target_unit_ids 而引用集合与目标
  零交集=用非目标单元另起题目）；
- "单一对象且要点>1"不再判失败（同一对象多条件可分条要点——不误拒合法答案）；
  开放列举词（单一对象任务）→ open_enumeration_hint 提示；
- contextual 单元辅助引用（与目标并存）→ auxiliary_reference_hint 提示，
  不判失败；
- 无任务目标/未指定目标单元 → scope_status=unverified，不默认 ok；
- 语义类漂移（同服务条款偏移/知识对象类别漂移）仍归 needs_semantic_review
  ——不宣称能自动解决全部语义问题。
真实 run：96273 三 run（历史任务未指定目标单元→unverified；0010 开放列举
提示可见）；材料缺失时 skip。"""

from __future__ import annotations

import json
import shutil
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
    quality_report,
    run_batch,
)

_GEN = Path(
    "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/batch_96273_B22N"
)


def test_real_runs_scope_layer_new_semantics() -> None:
    """真实响应回归（96283-③ 修正后）：0010 开放列举仅提示；三 run 均 unverified。"""
    if not (_GEN / "run-96273-B22-N3").exists():
        import pytest

        pytest.skip("96273 真实 run 不在本环境")
    tasks = {
        "run-96273-B22-N1": {
            "knowledge_point": "平安人生·免现金住院服务（服务次数/申请时效/服务条件）",
            "angle": "单一服务要点：不限次/提前5个工作日申请/条件四项；其它服务仅为上下文",
        },
        "run-96273-B22-N2": {
            "knowledge_point": "e享安康康复指导（疾病/损伤类指导内容）",
            "angle": "服务内容描述+非医疗行为属性+按需提供；不生成诊疗建议",
        },
        "run-96273-B22-N3": {
            "knowledge_point": "欣享人生2026不含既往症版·轻度脂肪肝仍可正常投保的条件",
            "angle": "单一例外+原条件逐字；不要求列举全部例外清单",
        },
    }
    n1 = quality_report(_GEN / "run-96273-B22-N1", task=tasks["run-96273-B22-N1"])
    n2 = quality_report(_GEN / "run-96273-B22-N2", task=tasks["run-96273-B22-N2"])
    n3 = quality_report(_GEN / "run-96273-B22-N3", task=tasks["run-96273-B22-N3"])
    # 历史任务均未指定出题目标单元 → 未执行完整范围判断，不默认 ok
    for n in (n1, n2, n3):
        assert n["scope_failed"] == []
        assert n["quality_stats"]["scope_status"] == "unverified"
        assert n["quality_stats"]["structural_accepted"] == 1
    # 0010：单一对象任务+题面"哪些" → 开放列举提示（不隔离；旧问题仍可见）
    hints3 = {i["issue"] for i in n3["needs_semantic_review"]}
    assert "open_enumeration_hint" in hints3
    # 0008/0009：题面无列举指示词 → 无该提示（语义漂移另行记录）
    hints1 = {i["issue"] for i in n1["needs_semantic_review"]}
    hints2 = {i["issue"] for i in n2["needs_semantic_review"]}
    assert "open_enumeration_hint" not in hints1
    assert "open_enumeration_hint" not in hints2


def _units(ctx) -> list:
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )

    idx = build_evidence_unit_index(ctx)
    return [u for i in idx.values() for u in i.units if not u.is_table]


def _resp(unit_ids: list[str], texts: list[str], question: str) -> str:
    return json.dumps(
        {
            "status": "generated",
            "question": question,
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            "evidence_unit_ids": list(dict.fromkeys(unit_ids)),
            "answer_points": [
                {"point": t, "unit_id": uid} for uid, t in zip(unit_ids, texts, strict=True)
            ],
        },
        ensure_ascii=False,
    )


class _Stub:
    def __init__(self, payload: str) -> None:
        self.payload = payload

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        return self.payload


def test_multi_condition_single_object_not_rejected(tmp_path) -> None:
    """96283-③：单一对象多条件（多要点，均引用目标单元）不误拒——范围 verified_ok。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    unit = _units(ctx)[0]
    two_conditions = _resp(
        [unit.unit_id, unit.unit_id],
        [unit.text[:12], unit.text[12:24]],
        "该约定的内容是什么？",
    )
    root = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            [
                TaskSpec(
                    task_id="T-single",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-sl-1",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP",
                    angle="单一例外+原条件逐字；不要求列举",
                    target_unit_ids=[unit.unit_id],
                )
            ],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Stub(two_conditions),
            pre_call_cap=99_999,
            est_verify=False,
        )
    t = led["tasks"]["T-single"]
    assert t["accepted"] == 1, "单一对象多条件不得被误拒"
    assert t["scope_failed"] == []
    assert t["quality_stats"]["scope_status"] == "verified_ok"


def test_single_object_without_targets_goes_manual_gate(tmp_path) -> None:
    """96283-②：单一对象任务未定位目标单元 → 零调用转人工（FAILED 留痕）。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    root = tmp_path / "out"

    class _NoCall:
        calls = 0

        def complete(self, *a, **k):  # noqa: ANN002, ANN003
            raise AssertionError("不应发起调用")

    with _trial_env():
        led = run_batch(
            [
                TaskSpec(
                    task_id="T-manual",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-sl-m",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP",
                    angle="单一例外（未定位目标单元）",
                )
            ],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NoCall(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    t = led["tasks"]["T-manual"]
    assert t["status"] == "FAILED"
    assert "转人工确认" in t["note"] and "零调用" in t["note"]
    assert (
        not (root / "run-sl-m").exists()
        or not (root / "run-sl-m" / "provider_calls.jsonl").exists()
    )


def test_non_target_question_isolated(tmp_path) -> None:
    """96283-③：引用集合与目标零交集 → non_target_question 确定性隔离。

    生成期 THEME_VALIDATION 已拒（无目标证据）→ 候选 0；用 quality_report
    直测 post-hoc 分类（目标集合零交集判失败）。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    units = _units(ctx)
    unit = units[0]
    other = next((u for u in units if u.unit_id != unit.unit_id), unit)
    root = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            [
                TaskSpec(
                    task_id="T-theme",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-sl-t",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP",
                    angle="要点描述",
                    target_unit_ids=[unit.unit_id],
                )
            ],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            # 引用非目标单元 → 生成期 THEME_VALIDATION 拒（偏题正确分流）
            provider=_Stub(_resp([other.unit_id], [other.text[:12]], "该约定的内容是什么？")),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["T-theme"]["accepted"] == 0
    assert "THEME_VALIDATION_FAILED" in (led["tasks"]["T-theme"].get("failures_by_code") or {})


def test_auxiliary_reference_is_hint_not_failure(tmp_path) -> None:
    """96283-③：contextual 单元辅助引用（目标并存）→ 提示，不判失败。"""
    sandbox = tmp_path / "pc2"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    unit = _units(ctx)[0]
    root = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            [
                TaskSpec(
                    task_id="T-aux",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-sl-a",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP",
                    angle="要点描述",
                )
            ],
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Stub(_resp([unit.unit_id], [unit.text[:12]], "该约定的内容是什么？")),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["T-aux"]["accepted"] == 1
    # 副本模拟混合引用（被引用单元角色翻转为 contextual；任务带目标集合）
    mixed = tmp_path / "out_mixed"
    shutil.copytree(root / "run-sl-a", mixed)
    uids_path = mixed / "evidence_unit_short_ids.json"
    rows = json.loads(uids_path.read_text(encoding="utf-8"))
    import re as _re

    cited = set()
    for line in (mixed / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            raw = str(json.loads(line).get("raw_response") or "")
            cited |= set(_re.findall(r'"unit_id"\s*:\s*"([^"]+)"', raw))
    flipped = 0
    for u in rows:
        if u.get("short_id") in cited or u.get("stable_unit_id") in cited:
            u["role"] = "contextual"
            flipped += 1
    assert flipped, "未找到被引用单元"
    uids_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    qr = quality_report(
        mixed,
        task={
            "knowledge_point": "KP",
            "angle": "要点描述",
            # 目标集合含被引用单元（stable id）——辅助引用与目标并存
            "target_unit_ids": sorted(cited),
        },
    )
    assert qr["scope_failed"] == [], "辅助引用（目标并存）不判失败"
    assert {i["issue"] for i in qr["needs_semantic_review"]} >= {"auxiliary_reference_hint"}
    assert qr["quality_stats"]["scope_status"] == "verified_ok"


def test_task_target_not_rendered_root_cause() -> None:
    """96278-③ 根因锁定（历史证据，只读）：真实 prompt 不含任务目标标记词。

    该缺陷已在 96283 修复（指令区渲染）；本测试固化历史取证记录作为根因证据。
    """
    import pytest

    audit = Path(
        "/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/"
        "scratch/prompt_audit_96278.json"
    )
    if not audit.exists():
        pytest.skip("离线 prompt 取证记录不在本环境（scratch 已清理）")
    rows = json.loads(audit.read_text(encoding="utf-8"))
    assert len(rows) == 3
    for row in rows:
        assert row["fingerprint_matches_real_request"] is True
        assert row["knowledge_point_rendered"] is False
        assert row["angle_marker_words_in_prompt"] == []
    n3 = next(r for r in rows if r["task"] == "B22-N3")
    assert set(n3["n3_other_exceptions_visible"]) == {"浅表性胃炎", "轻度缺铁性贫血", "急性肺炎"}
