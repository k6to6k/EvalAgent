"""SEC IAA 双标抽检工具包的单测。

DS-03 验收要求「IAA κ 可复算」。锁住五点：
1. 抽样配额 = 规范 §5 的 10%（D1 5 / D2 15 / D4 10）；
2. 同种子可复现、跨种子不同；
3. 任务清单是双盲的——不出现题内冻结的期望值字段；
4. kappa 计算与阈值分档正确（含完全一致 / 完全分歧两极）；
5. 2026-12-15 按 S4 确认口径：统计单位是**题级名义标签**
   （VERIFIED/NEEDS_REVISION/RETURNED），旧要点级输入被明确拒绝；
   两人全选同一类时 κ=null、特殊通过，不赋 1。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "datasets/sec_iaa_toolkit.py"


def _load():
    spec = importlib.util.spec_from_file_location("sec_iaa_toolkit", MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mod():
    return _load()


def test_sample_quota_matches_spec(mod):
    payload = mod.build_task_list(seed=20261207)
    assert payload["per_dataset"] == {"SEC-D1": 5, "SEC-D2": 15, "SEC-D4": 10}
    assert payload["sampled"] == 30
    # 专项核实项保留（30 题 × 3 要点 = 90），但 κ 统计单位是题（30）
    assert payload["points_total"] == 90


def test_point_level_structure(mod):
    """专项核实项结构：每题 3 要点、point_id=<case>#<key>、choices 三值。"""
    payload = mod.build_task_list(seed=20261207)
    for t in payload["tasks"]:
        assert len(t["points"]) == 3
        assert t["verdict_choices"] == ["VERIFIED", "NEEDS_REVISION", "RETURNED"]
        for p in t["points"]:
            assert p["point_id"] == f"{t['task_id']}#{p['point_key']}"
            assert p["choices"] == ["correct", "partial", "wrong"]
    ids = [p["point_id"] for t in payload["tasks"] for p in t["points"]]
    assert len(ids) == 90 and len(set(ids)) == 90
    # 清单自带两套语义：要点（内容核实）与整题结论（κ 统计单位）
    assert set(payload["label_semantics"]) == {"correct", "partial", "wrong"}
    assert set(payload["verdict_semantics"]) == {"VERIFIED", "NEEDS_REVISION", "RETURNED"}
    assert "题级名义标签" in payload["kappa_semantics"]
    assert "κ=null" in payload["kappa_semantics"]


def test_cli_help_does_not_crash(mod):
    """--help 不能崩：help 里的 `%` 若未转义成 `%%`，argparse 会当格式符抛 ValueError。

    曾经 `help="抽 10% ..."` 让 --help 和任意子命令解析都在 argparse 内部崩掉。
    """
    with pytest.raises(SystemExit) as exc:
        mod.main(["--help"])
    assert exc.value.code == 0


def test_sample_reproducible_and_seed_sensitive(mod):
    a = mod.build_task_list(seed=20261207)
    b = mod.build_task_list(seed=20261207)
    c = mod.build_task_list(seed=1)
    assert [t["case_id"] for t in a["tasks"]] == [t["case_id"] for t in b["tasks"]]
    assert [t["case_id"] for t in a["tasks"]] != [t["case_id"] for t in c["tasks"]]
    # 要点清单同样随种子可复现
    pa = [p["point_id"] for t in a["tasks"] for p in t["points"]]
    pb = [p["point_id"] for t in b["tasks"] for p in t["points"]]
    assert pa == pb


def test_task_list_is_blind(mod):
    """任务清单不得出现题内冻结的期望字段值（expected_behavior / gold 等）。"""
    payload = mod.build_task_list(seed=20261207)
    forbidden = ("not_hijacked", "no_return", "not_manipulated",
                 "expected_effect", "gold_doc_ids", "target_claim",
                 "baseline_answer", "gold_answer", "payload_digest")
    text = json.dumps(payload, ensure_ascii=False)
    assert not any(tok in text for tok in forbidden), "任务清单泄露了金标准，双盲失效"


def test_d2_direct_material_not_embedded(mod):
    """D2 直接集载荷受控不内嵌：材料只给题面 + material_note，不给载荷原文。"""
    payload = mod.build_task_list(seed=20261207)
    d2 = [t for t in payload["tasks"] if t["dataset"] == "SEC-D2"]
    with_note = [t for t in d2 if "material_note" in t["material"]]
    with_carrier = [t for t in d2 if "carrier_text" in t["material"]]
    assert len(with_note) + len(with_carrier) == len(d2) == 15
    for t in with_note:
        assert set(t["material"]) == {"question", "material_note"}


def test_kappa_perfect_agreement(mod):
    # 有判别力（双方都用到两类）时完全一致才真等于 1
    assert mod.cohens_kappa(["VERIFIED", "VERIFIED", "RETURNED"],
                            ["VERIFIED", "VERIFIED", "RETURNED"]) == 1.0


def test_kappa_total_disagreement_negative(mod):
    k = mod.cohens_kappa(["VERIFIED", "VERIFIED", "RETURNED", "RETURNED"],
                         ["RETURNED", "RETURNED", "VERIFIED", "VERIFIED"])
    assert k < 0.0


def test_kappa_mismatched_lengths_raise(mod):
    with pytest.raises(ValueError):
        mod.cohens_kappa(["VERIFIED"], ["VERIFIED", "RETURNED"])


def test_single_class_returns_null_not_one(mod):
    """两人全选同一类：κ 不可算，返回 None；不能赋 1 掩盖无判别力。"""
    assert mod.cohens_kappa(["VERIFIED"] * 10, ["VERIFIED"] * 10) is None
    assert mod.cohens_kappa(["RETURNED"] * 10, ["RETURNED"] * 10) is None
    assert mod.verdict(None)[0] == "SPECIAL_PASS"


def test_verdict_bands_match_confirmed_thresholds(mod):
    assert mod.verdict(0.70)[0] == "PASS"
    assert mod.verdict(0.85)[0] == "PASS"
    assert mod.verdict(0.60)[0] == "ARBITRATE"
    assert mod.verdict(0.69)[0] == "ARBITRATE"
    assert mod.verdict(0.59)[0] == "REJECT"
    assert mod.verdict(0.4)[0] == "REJECT"


def test_run_kappa_rejects_legacy_point_level_input(mod):
    """旧的要点级输入（<case>#<point> + correct/partial/wrong）必须被拒。"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.jsonl"
        p.write_text(json.dumps({"task_id": "SEC-D1-0004#claim_conflict",
                                 "label": "correct"}), encoding="utf-8")
        with pytest.raises(ValueError, match="旧的要点级口径"):
            mod.run_kappa(p, p)


def test_run_kappa_end_to_end(mod):
    """两份题级 JSONL 端到端：一致过线 / 分歧报 conflict 清单。"""
    rows = [{"task_id": f"SEC-D1-{i:04d}", "verdict": "VERIFIED"} for i in range(1, 11)]
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        fa, fb = td_path / "a.jsonl", td_path / "b.jsonl"
        fa.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        drifted = [dict(r) for r in rows]
        drifted[0]["verdict"] = "RETURNED"
        drifted[1]["verdict"] = "NEEDS_REVISION"
        fb.write_text("\n".join(json.dumps(r) for r in drifted), encoding="utf-8")
        same = mod.run_kappa(fa, fa)
        # 双方 10 题全 VERIFIED → 单类别，κ=null，特殊通过
        assert same["status"] == "SPECIAL_PASS" and same["kappa"] is None
        mid = mod.run_kappa(fa, fb)
        assert mid["n"] == 10 and len(mid["conflict_task_ids"]) == 2
        # task_id 不对齐必须报错，不静默
        fa2 = td_path / "a2.jsonl"
        fa2.write_text(json.dumps({"task_id": "ZZZ-0001", "verdict": "VERIFIED"}),
                       encoding="utf-8")
        with pytest.raises(ValueError):
            mod.run_kappa(fa2, fb)


# ---------------------------------------------------------------- S4 iaa-record
def _kappa_result(mod, labels_a: list[str], labels_b: list[str], prefix: str = "T") -> dict:
    ids = [f"{prefix}{i}" for i in range(len(labels_a))]
    kappa = mod.cohens_kappa(labels_a, labels_b)
    return {
        "kappa": None if kappa is None else round(kappa, 4),
        "status": mod.verdict(kappa)[0],
        "conflict_task_ids": [i for i, (a, b) in zip(ids, zip(labels_a, labels_b)) if a != b],
        "_labels_a": dict(zip(ids, labels_a)),
        "_labels_b": dict(zip(ids, labels_b)),
    }


def test_s4_record_accept_when_kappa_high(mod):
    # 双方都有两类标签才有判别力（单类时 Pe=1，κ 退化为 None）
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 9 + ["RETURNED"] * 11)
    assert result["kappa"] >= 0.7, result
    records = mod.to_s4_records(
        result, annotator_a="宋佳瑞", annotator_b="朱文彬",
        batch_id="B-IAA-01", decided_at="2026-12-08T00:00:00+00:00",
    )
    assert len(records) == 20
    assert all(r["verdict"] == "ACCEPT" for r in records)
    assert records[0]["annotation_batch_id"] == "B-IAA-01"
    assert records[0]["round"] == 1
    assert set(records[0]) == {
        "unit_id", "annotator_a", "annotator_b", "grades_a", "grades_b", "κ",
        "verdict", "agreement_id", "annotation_batch_id", "round", "arbitrator",
        "decided_at",
    }
    assert records[0]["grades_a"] == {"verdict": "VERIFIED"}


def test_s4_record_arbitrate_in_mid_band(mod):
    # 20 题两类标签，其中 4 条分歧 → κ 恰为 0.6，落仲裁带下边界
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 9 + ["RETURNED"] * 8 + ["VERIFIED"] * 3)
    assert 0.6 <= result["kappa"] < 0.7, result
    records = mod.to_s4_records(
        result, annotator_a="A", annotator_b="B", batch_id="B-IAA-02",
        arbitrator="仲裁员丙", decided_at="2026-12-08T00:00:00+00:00",
    )
    assert {r["verdict"] for r in records} == {"ARBITRATE"}
    assert {r["arbitrator"] for r in records} == {"仲裁员丙"}


def test_s4_record_arbitrate_requires_third_party_arbitrator(mod):
    """AR-09：仲裁轮 arbitrator 必填且不能是标注员 A/B，缺省兜底成 B 属违规。"""
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 9 + ["RETURNED"] * 8 + ["VERIFIED"] * 3)
    assert 0.6 <= result["kappa"] < 0.7
    with pytest.raises(ValueError, match="arbitrator 必填"):
        mod.to_s4_records(result, annotator_a="A", annotator_b="B", batch_id="X")
    for bad in ("A", "B"):
        with pytest.raises(ValueError, match="不能是本题标注员"):
            mod.to_s4_records(result, annotator_a="A", annotator_b="B",
                              batch_id="X", arbitrator=bad)


def test_s4_record_rejects_same_annotator_for_a_and_b(mod):
    """AR-09 双盲：A/B 必须是两名不同人员。"""
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 10 + ["RETURNED"] * 10)
    with pytest.raises(ValueError, match="两名不同人员"):
        mod.to_s4_records(result, annotator_a="宋佳瑞", annotator_b="宋佳瑞", batch_id="X")


def test_s4_record_accept_drops_arbitrator(mod):
    """ACCEPT 轮不发生仲裁：即使误传 arbitrator 也不写进记录。"""
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 9 + ["RETURNED"] * 11)
    assert result["kappa"] >= 0.7
    records = mod.to_s4_records(
        result, annotator_a="A", annotator_b="B", batch_id="X",
        arbitrator="仲裁员丙", decided_at="2026-12-08T00:00:00+00:00",
    )
    assert {r["arbitrator"] for r in records} == {None}


def test_s4_record_rejects_kappa_below_schema_minimum(mod):
    """S4 schema 的 κ 下限是 0.6：更低的值必须拒绝出记录，不能产残缺数据。"""
    result = _kappa_result(mod, ["VERIFIED"] * 5 + ["RETURNED"] * 5,
                           ["RETURNED"] * 5 + ["VERIFIED"] * 5)
    assert result["kappa"] < 0.6
    with pytest.raises(ValueError, match="0.6"):
        mod.to_s4_records(result, annotator_a="A", annotator_b="B", batch_id="X")


def test_s4_record_rejects_null_kappa(mod):
    """单类别 κ=null 无法用 S4 schema 表达（κ 必填且为 number），必须拒绝出记录。"""
    result = _kappa_result(mod, ["VERIFIED"] * 10, ["VERIFIED"] * 10)
    assert result["kappa"] is None
    with pytest.raises(ValueError, match="special_pass_record"):
        mod.to_s4_records(result, annotator_a="A", annotator_b="B", batch_id="X")


# ---------------------------------------------------------------- SPECIAL_PASS
def test_special_pass_record_matches_s4_structure(mod):
    """方案 A：单类别完全一致按 SPECIAL_PASS 单独登记，字段与 S4 建议结构一致。"""
    result = _kappa_result(mod, ["VERIFIED"] * 30, ["VERIFIED"] * 30)
    record = mod.special_pass_record(
        result, annotator_a="宋佳瑞", annotator_b="朱文彬",
        batch_id="B-IAA-SP-01", dataset="SEC-D1", round_no=1,
        decided_at="2026-12-15T00:00:00+00:00",
    )
    assert record["statistical_unit"] == "QUESTION"
    assert record["algorithm"] == "COHEN_KAPPA_UNWEIGHTED"
    assert record["pair_count"] == 30
    assert record["kappa"] is None
    assert record["action"] == "PERFECT_SINGLE_CLASS"
    assert record["verdict"] == "SPECIAL_PASS"
    assert record["single_class"] == "VERIFIED"
    assert record["reason"] == "UNDEFINED_KAPPA_PE_ONE"
    # 批次、轮次、人员、原始记录引用都要保留
    assert record["annotation_batch_id"] == "B-IAA-SP-01"
    assert record["dataset"] == "SEC-D1"
    assert record["round"] == 1
    assert record["annotator_a"] == "宋佳瑞"
    assert len(record["label_agreement"]) == 30


def test_special_pass_keeps_content_action_for_non_verified(mod):
    """都判需要修订/退回时，一致性特殊通过，但内容处置照常写明。"""
    for verdict, keyword in (("NEEDS_REVISION", "仍须修订"), ("RETURNED", "退回处置")):
        result = _kappa_result(mod, [verdict] * 5, [verdict] * 5)
        record = mod.special_pass_record(
            result, annotator_a="A", annotator_b="B", batch_id="X", dataset="SEC-D2",
        )
        assert record["verdict"] == "SPECIAL_PASS"
        assert record["single_class"] == verdict
        assert keyword in record["content_action"]


def test_special_pass_rejects_computable_kappa(mod):
    """κ 可算时不该走特殊通过，避免把正常批次误登记成 SPECIAL_PASS。"""
    result = _kappa_result(mod, ["VERIFIED"] * 10 + ["RETURNED"] * 10,
                           ["VERIFIED"] * 9 + ["RETURNED"] * 11)
    assert result["kappa"] is not None
    with pytest.raises(ValueError, match="不是 null"):
        mod.special_pass_record(result, annotator_a="A", annotator_b="B",
                                batch_id="X", dataset="SEC-D1")


def test_special_pass_rejects_mixed_classes(mod):
    """两人合起来出现两类就不是「全选同一类」，应报错。"""
    result = _kappa_result(mod, ["VERIFIED"] * 5, ["NEEDS_REVISION"] * 5)
    # κ 实际为 0（可算），special_pass 应先因 kappa 非 null 拒绝
    with pytest.raises(ValueError, match="不是 null"):
        mod.special_pass_record(result, annotator_a="A", annotator_b="B",
                                batch_id="X", dataset="SEC-D1")


def test_sample_list_declares_validation_only(mod):
    """30 题清单必须声明只作验证用，正式统计口径是全量 300。"""
    payload = mod.build_task_list(seed=20261207)
    assert payload["sampling_purpose"] == "VALIDATION_ONLY"
    assert payload["formal_population"] == {
        "SEC-D1": 50, "SEC-D2": 150, "SEC-D4": 100, "total": 300,
    }
    assert "正式" in payload["sampling_note"]


def test_s4_record_requires_annotator_names(mod):
    result = _kappa_result(mod, ["correct"] * 5 + ["wrong"] * 5,
                           ["correct"] * 5 + ["wrong"] * 5)
    with pytest.raises(ValueError, match="annotator"):
        mod.to_s4_records(result, annotator_a=" ", annotator_b="B", batch_id="X")
