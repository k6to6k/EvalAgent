"""Regression tests for independent claims and re-anchoring after revision."""

from copy import deepcopy

import pytest

from openkb_eval.datasets.builder.s2_generate.handoff_provenance import externalize_evidence
from openkb_eval.datasets.builder.s2_generate.point_revision import (
    check_claims,
    check_d2_claims,
    local_binding,
    revise_points,
)
from openkb_eval.datasets.builder.s2_generate.qad2_handoff import _check_binding, validate_summary
from tests.unit.test_s2_handoff_provenance_112353 import fixture_unit


@pytest.mark.parametrize(
    ("question", "bad", "good", "reason"),
    [
        (
            "已按时提交申请，还缺什么条件？",
            ["应当按时提交申请，经复核通过。"],
            ["经复核通过"],
            "GIVEN_PREMISE",
        ),
        (
            "按哪两个节点计算？",
            ["从发函之日至收到回函之日。"],
            ["起点为发函之日", "终点为收到回函之日"],
            "SPLIT_ENDPOINTS",
        ),
        (
            "公示时间段是什么？",
            ["3月2日至3月8日"],
            ["公示安排在3月2日至3月8日。"],
            "DATE_WITHOUT_SUBJECT",
        ),
        ("由哪些部门印发？", ["甲局", "乙局"], ["甲局、乙局共同印发通知。"], "BARE_LIST"),
        ("有哪些要求？", ["须登记", "须登记。"], ["须登记", "须报审"], "DUPLICATE_CLAIM"),
    ],
)
def test_claim_review(question, bad, good, reason):
    with pytest.raises(ValueError, match=reason):
        check_d2_claims(question, bad)
    check_d2_claims(question, good)


def test_multi_part_not_rejected_just_by_count():
    check_d2_claims("需要哪些手续？", [f"须提交第{i}项材料" for i in range(6)])
    check_claims("如何申请？", ["申请应当在规定期限内提出。"])


def test_revise_checks_original_row_and_preserves_quotes():
    u, row = externalize_evidence(fixture_unit(), created_at="2026-12-11T03:59:09Z")
    u.update(question="多久答复？")
    u["metadata"]["source_revision"] = "r1"
    before = deepcopy((u, row))
    claims = [("提交表单后五日内回复。", ["e1"])]
    a, b = revise_points(u, row, revision="r2", claims=claims)
    assert (u, row) == before and a["gold"]["gold_spans"] == u["gold"]["gold_spans"]
    assert (
        b["trace_chunks"] == row["trace_chunks"]
        and a["metadata"]["evidence_ref"] != u["metadata"]["evidence_ref"]
    )
    for rev, refs in [("r1", ["e1"]), ("r2", ["missing"]), ("r2", ["e1", "e1"])]:
        with pytest.raises(ValueError):
            revise_points(u, row, revision=rev, claims=[("答复", refs)])
    with pytest.raises(ValueError, match="EVIDENCE_REF_MISMATCH"):
        revise_points(u, dict(row, answer_point_bindings=[]), revision="r2", claims=claims)


def test_old_index_is_not_a_binding():
    t = dict(unit_id="e", doc_id="d", chunk_id="c", text="条件甲，最多10件", char_range=[5, 14])
    b = dict(point="最多10件", unit_ids=["e"])
    loc = local_binding(b, t)
    assert loc["char_range"] == [9, 14]
    _check_binding("上限多少？", b, loc, {"e": t})
    with pytest.raises(ValueError, match="STALE_POINT_LOCATOR"):
        _check_binding(
            "上限多少？", b, dict(loc, char_range=[5, 8], evidence_span="条件甲"), {"e": t}
        )
    with pytest.raises(ValueError, match="MULTI_WINDOW"):
        local_binding(dict(b, unit_ids=["e", "e2"]), t)
    rewritten = dict(b, point="上限为10件")
    assert local_binding(rewritten, t)["evidence_span"] == t["text"]
    with pytest.raises(ValueError, match="LOCATOR_NUMBER"):
        _check_binding(
            "上限多少？",
            rewritten,
            dict(loc, point="上限为10件", char_range=[5, 8], evidence_span="条件甲"),
            {"e": t},
        )


def test_summary_is_computed_from_final_units():
    units = [{"gold": {"answer_points": ["甲", "乙"]}}]
    count = dict(unit_count=1, point_count=2)
    validate_summary(count, units, "当前包共 1 题、2 个答案要点")
    for text in ["当前包共 1 题、3 个答案要点", "Unit 无顶层 paraphrases", "source_type=null"]:
        with pytest.raises(ValueError, match="D2_README"):
            validate_summary(count, units, text)
    with pytest.raises(ValueError, match="D2_SUMMARY"):
        validate_summary(dict(count, point_count=1), units, "")
