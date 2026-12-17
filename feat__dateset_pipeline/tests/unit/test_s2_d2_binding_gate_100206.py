"""100206：绑定完整性门禁回归——负例=本批 S3 回执发现的真实失败件（0/20），正例=补齐件。

根因：check_answer_fields 旧实现仅拦「unit_id=null 且无 chunk/span」，
D2 绑定行含 unit_id 即通过——与其自身 docstring 契约不符。本回归锁死修复。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import check_answer_fields


def _stage(tmp_path, bindings: dict, name="QAD2-0046"):
    stage = tmp_path / "stage"
    d = stage / name
    d.mkdir(parents=True)
    (d / "candidate.json").write_text(json.dumps({
        "case_id": name, "answer_points": ["要点一"], "gold_answer": "答案",
    }, ensure_ascii=False), encoding="utf-8")
    (d / "answer_points_with_bindings.json").write_text(
        json.dumps(bindings, ensure_ascii=False), encoding="utf-8")
    return stage


def test_negative_real_failure_unit_id_only(tmp_path):
    """负例：S3 回执发现的真实形态（point+unit_id，无 chunk/span）→ 必须违规。"""
    bindings = {"case_id": "QAD2-0046", "rows": [
        {"point": "暂扣许可证件", "unit_id": "QAD2-0046"},
    ]}
    stage = _stage(tmp_path, bindings)
    v = check_answer_fields(stage)
    assert any("仅 unit_id 无机器关联" in i for i in v), v


def test_negative_null_unit_id_still_caught(tmp_path):
    """99242 原负例保持：unit_id=null 且无 chunk/span。"""
    bindings = {"case_id": "QAD2-0092", "rows": [
        {"point": "p", "unit_id": None},
    ]}
    stage = _stage(tmp_path, bindings, name="QAD2-0092")
    v = check_answer_fields(stage)
    assert any("unit_id=null" in i for i in v), v


def test_positive_flat_complete_binding(tmp_path):
    """正例：补齐件（doc/chunk/span/char 齐）。"""
    bindings = {"case_id": "QAD2-0046", "rows": [
        {"point": "暂扣许可证件", "unit_id": "QAD2-0046",
         "doc_id": "PUBBJ-fa093286d0c4", "chunk_id": "PUBBJ-fa093286d0c4",
         "evidence_span": "（一）依法作出的暂扣许可证件…",
         "char_start": 2013, "char_end": 2039},
    ]}
    stage = _stage(tmp_path, bindings)
    v = check_answer_fields(stage)
    assert not any("机器关联" in i for i in v), v


def test_positive_d1_nested_binding_still_passes(tmp_path):
    """正例：D1 既有嵌套结构（binding 子对象含 chunk/char_range）不受影响。"""
    bindings = {"case_id": "QAD1-0009", "rows": [
        {"point": "要点", "unit_id": "e00002",
         "binding": {"doc_id": "d", "chunk_id": "d#c935", "char_range": [235, 294]}},
    ]}
    stage = _stage(tmp_path, bindings, name="QAD1-0009")
    v = check_answer_fields(stage)
    assert not any("机器关联" in i for i in v), v


def test_positive_span_only_binding(tmp_path):
    """正例：evidence_span 单独存在（无 chunk_id）也构成机器关联。"""
    bindings = {"case_id": "QAD2-0027", "rows": [
        {"point": "三个月内提出变更申请", "unit_id": "QAD2-0027",
         "evidence_span": "须在三个月内由学校提出变更申请"},
    ]}
    stage = _stage(tmp_path, bindings, name="QAD2-0027")
    v = check_answer_fields(stage)
    assert not any("机器关联" in i for i in v), v
