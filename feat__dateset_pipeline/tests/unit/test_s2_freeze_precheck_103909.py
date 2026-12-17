"""103909：冻结任务预检（task_freeze_precheck）规则回归——零模型调用。

F1 THEME 限制集重叠（T053 复现锚）/F2 比较题版本证据/F3 穷举题证据结构/
F4 档位题单位与端点冲突/F5 目标单元缺失。
"""
from __future__ import annotations

from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (
    DISPOSITION_PASS,
    DISPOSITION_RETURN,
    precheck_frozen_batch,
    precheck_task_spec,
)


def _pre(**kw):
    params = dict(
        task_id="T001",
        knowledge_point="",
        angle="",
        keep_chunks=[],
        restriction_chunks=[],
        contextual_chunks=[],
        target_unit_ids=["ev-abc-0001"],
        chunk_text=lambda cid: "",
    )
    params.update(kw)
    return precheck_task_spec(**params)


# F1 THEME 限制集重叠（97190-②；T053 复现）
def test_f1_restriction_overlap_returns():
    chunks = {"c1": "计划一等待期30天", "c2": "计划二无等待期"}
    r = _pre(knowledge_point="计划一与计划二等待期对比",
             keep_chunks=["c1"], restriction_chunks=["c1"],
             chunk_text=chunks.get)
    assert r.disposition == DISPOSITION_RETURN
    assert r.findings[0]["code"] == "THEME_RESTRICTION_OVERLAP"


def test_f1_no_overlap_passes():
    chunks = {"c1": "计划一：等待期30天；计划二：无等待期", "c9": "无关背景"}
    r = _pre(knowledge_point="计划一与计划二等待期对比",
             keep_chunks=["c1"], restriction_chunks=["c9"],
             chunk_text=chunks.get)
    assert r.disposition == DISPOSITION_PASS


# F2 比较题版本证据缺失
def test_f2_missing_version_evidence_returns():
    chunks = {"c1": "计划一（新保）：等待期一般住院30天、重疾90天"}
    r = _pre(knowledge_point="计划一与计划二的等待期区别",
             keep_chunks=["c1"], chunk_text=chunks.get)
    assert r.disposition == DISPOSITION_RETURN
    assert any(f["code"] == "COMPARE_VERSION_EVIDENCE_MISSING" for f in r.findings)


def test_f2_both_versions_present_passes():
    chunks = {"c1": "计划一：一般住院30天；计划二：主险无等待期"}
    r = _pre(knowledge_point="计划一与计划二的等待期区别",
             keep_chunks=["c1"], chunk_text=chunks.get)
    assert r.disposition == DISPOSITION_PASS


# F3 穷举题证据结构
def test_f3_exhaustive_without_structure_returns():
    r = _pre(knowledge_point="昂贵医院完整名单包含哪些机构",
             keep_chunks=["c1"], chunk_text={"c1": "昂贵医院包括多家私立机构，范围以清单为准"}.get)
    assert any(f["code"] == "EXHAUSTIVE_LIST_EVIDENCE_MISSING" for f in r.findings)


def test_f3_table_structure_passes():
    table = "| 医院 | 范围 |\n| 和睦家 | 京沪 |\n| 百汇 | 沪 |\n| 莱佛士 | 京 |"
    r = _pre(knowledge_point="昂贵医院完整名单包含哪些机构",
             keep_chunks=["c1"], chunk_text={"c1": table}.get)
    assert r.disposition == DISPOSITION_PASS


# F4 档位题单位与端点冲突
def test_f4_boundary_conflict_returns():
    evidence = "| 0-3次 | 0% |\n| 4-10次 | 标准涨幅 |\n| 10次以上 | +12% |"
    r = _pre(knowledge_point="门诊理赔次数分档续保涨幅",
             keep_chunks=["c1"], chunk_text={"c1": evidence}.get)
    assert any(f["code"] == "TIER_BOUNDARY_CONFLICT" for f in r.findings)
    assert r.disposition == DISPOSITION_RETURN


def test_f4_inclusive_endpoint_passes():
    evidence = "| 0-3次 | 0% |\n| 4-10次 | 标准涨幅 |\n| 10次及以上（含10次） | +12% |"
    r = _pre(knowledge_point="门诊理赔次数分档续保涨幅",
             keep_chunks=["c1"], chunk_text={"c1": evidence}.get)
    assert r.disposition == DISPOSITION_PASS


def test_f4_unit_anchors_missing_returns():
    r = _pre(knowledge_point="各档位保额与保费比例",
             keep_chunks=["c1"], chunk_text={"c1": "保额按所选计划确定，详见条款"}.get)
    assert any(f["code"] == "TIER_UNIT_EVIDENCE_MISSING" for f in r.findings)


# F5 目标单元缺失
def test_f5_target_unit_required():
    r = _pre(knowledge_point="等待期", keep_chunks=["c1"],
             chunk_text={"c1": "等待期30天"}.get, target_unit_ids=[])
    assert any(f["code"] == "TARGET_UNIT_REQUIRED" for f in r.findings)


# 批次级入口
def test_precheck_frozen_batch_summary():
    chunks = {"c1": "计划一：30天；计划二：无等待期"}
    specs = [
        {"task_id": "T001", "knowledge_point": "计划一与计划二等待期对比",
         "keep_chunks": ["c1"], "restriction_chunks": [], "contextual_chunks": [],
         "target_unit_ids": ["u1"]},
        {"task_id": "T002", "knowledge_point": "等待期对比计划一计划二",
         "keep_chunks": ["c2"], "restriction_chunks": ["c1"], "contextual_chunks": [],
         "target_unit_ids": []},
    ]
    out = precheck_frozen_batch(specs, chunk_text=chunks.get)
    assert out["total"] == 2 and out["passed"] == 1 and out["returned"] == 1
    assert out["reports"][1]["task_id"] == "T002"


# F6 知识点证据错位（cannot_generate 根因）
def test_f6_knowledge_point_only_in_context_returns():
    chunks = {
        "c1": "转保确认项：过去2年住院超7天；过去6个月CT核磁异常；过去1年医疗费超1万",
        "c9": "新保健康告知（1条）：过去3个月内就医或检查且存在明确诊断、用药、治疗",
    }
    r = _pre(knowledge_point="新保1条健康告知与转保3条确认项的内容差异对比",
             keep_chunks=["c1"], contextual_chunks=["c9"], chunk_text=chunks.get)
    assert any(f["code"] == "KNOWLEDGE_POINT_ONLY_IN_CONTEXT" for f in r.findings)
    assert r.disposition == DISPOSITION_RETURN


def test_f6_target_covers_knowledge_point_passes():
    chunks = {
        "c1": "新保健康告知（1条）：过去3个月内就医或检查；转保确认项3条：住院/检查/费用",
        "c9": "其他背景",
    }
    r = _pre(knowledge_point="新保1条健康告知与转保3条确认项的内容差异对比",
             keep_chunks=["c1"], contextual_chunks=["c9"], chunk_text=chunks.get)
    assert r.disposition == DISPOSITION_PASS
