"""Authoritative S2 D1/D2 contract regression."""

import hashlib

import pytest

from openkb_eval.datasets.builder.s2_generate.receiver_contract import (
    CONTRACT_DIR,
    ENVELOPE_SHA,
    UNIT_SHA,
    _check_paraphrase_direction,
    project_unit,
)


def test_pinned_authoritative_schema_bytes():
    envelope = (CONTRACT_DIR / "source-envelope.schema.json").read_bytes()
    unit = (CONTRACT_DIR / "unit.schema.json").read_bytes()
    assert hashlib.sha256(envelope).hexdigest() == ENVELOPE_SHA
    assert hashlib.sha256(unit).hexdigest() == UNIT_SHA


def test_projection_is_explicit_and_rejects_legacy_fields():
    unit = {
        "unit_id": "QAD2-0001",
        "dataset": "QA-D2",
        "difficulty": "easy",
        "question": "Q?",
        "contexts": [
            {
                "doc_id": "d",
                "text": "A",
                "sha256": hashlib.sha256(b"A").hexdigest(),
                "acl_context": {"completeness": "full_document"},
            }
        ],
        "gold": {
            "gold_doc_ids": ["d"],
            "answer_points": ["A"],
            "gold_spans": [{"doc_id": "d", "span": "A"}],
            "relevance_grades": {"d": 3},
            "ranking_annotations": {},
        },
        "metadata": {"created_at": "2026-12-14T10:00:00Z"},
        "source_type": None,
        "track": "PUBLIC",
        "evaluation_k": 5,
    }
    result = project_unit(unit, source="synthetic", paraphrases=["Q one?", "Q two?"])
    assert "source_type" not in result and result["source"] == "synthetic"
    assert result["scenario"] == "跨域" and result["metadata"]["scenario"] == "cross_domain"
    assert result["gold"]["relevance_grades"] == [{"doc_id": "d", "grade": 3}]
    assert result["gold"]["ranking_annotations"] == []
    with pytest.raises(ValueError):
        project_unit({**unit, "source_type": "BEIR"}, source="synthetic", paraphrases=["a", "b"])


def test_paraphrase_direction_and_scope_guards():
    with pytest.raises(ValueError, match="HANDOFF_PARAPHRASE_DIRECTION_REVIEW"):
        _check_paraphrase_direction("这样处理符合当地规定吗？", ["是否违反当地规定？"])
    with pytest.raises(ValueError, match="HANDOFF_PARAPHRASE_DIRECTION_REVIEW"):
        _check_paraphrase_direction("财政部门还要继续处理吗？", ["是否终止办理？"])
    with pytest.raises(ValueError, match="HANDOFF_PARAPHRASE_SCOPE_REVIEW"):
        _check_paraphrase_direction("按哪两个节点计算？", ["处理期限从何日起算到何日截止？"])
    _check_paraphrase_direction("这样处理符合当地规定吗？", ["这样做是否符合当地规定？"])
