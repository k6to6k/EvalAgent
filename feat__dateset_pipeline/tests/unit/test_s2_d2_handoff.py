"""Offline D2 regression: layer separation and original per-unit time claims."""

import json

import pytest

from openkb_eval.datasets.builder.s2_generate.qad2_handoff import (
    check_d2_package,
    check_point_scope,
    check_projection,
    check_times,
)
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import text_sha256

UTC = "2026-12-14T10:00:00Z"
NEXT = "2026-12-14T10:00:01Z"
UNITS = [
    {"unit_id": k, "metadata": {"created_at": t}}
    for k, t in [("QAD2-0001", UTC), ("QAD2-0002", NEXT)]
]
CLAIM = dict(
    field="metadata.created_at",
    kind="historical_trace_generated_at",
    independently_verified_creation_time=False,
    limitation="Not independently verified.",
)
TIMES = {"QAD2-0001": UTC, "QAD2-0002": NEXT}
ENTRIES = [{"case_id": k, "value": v} for k, v in TIMES.items()]


def test_both_per_unit_formats_match_by_id():
    check_times(dict(CLAIM, value=TIMES), UNITS)
    check_times(dict(CLAIM, entries=ENTRIES[::-1]), UNITS)


@pytest.mark.parametrize(
    "bad",
    [
        dict(entries=ENTRIES[:1]),
        dict(entries=ENTRIES * 2),
        dict(value=TIMES, entries=ENTRIES),
        dict(value={**TIMES, "QAD2-0002": UTC}),
        dict(value=TIMES, independently_verified_creation_time="false"),
        dict(value=TIMES, limitation=" "),
        dict(value=TIMES, independently_verified_creation_time=True),
        dict(value=TIMES, field="generated_at"),
    ],
)
def test_invalid_time_claim(bad):
    with pytest.raises(ValueError):
        check_times({**CLAIM, **bad}, UNITS)


def test_projection():
    uid = "QAD2-0001"
    gold = dict(
        answer_points=["Revenue: 12"],
        gold_spans=[dict(doc_id="d", span="Revenue: 12")],
        gold_doc_ids=["d"],
        ranking_annotations=[],
        relevance_grades=[dict(doc_id="d", grade=3)],
    )
    case = dict(
        gold,
        case_id=uid,
        dataset_id="QA-D2",
        question="What revenue?",
        evaluation_k=5,
        paraphrases=["Revenue?", "How much revenue?"],
        source="synthetic",
        scenario="cross_domain",
        ranking_annotations=[],
        relevance_grades=[dict(doc_id="d", grade=3)],
        difficulty="easy",
    )
    candidate = dict(case=case, trace=dict(case_id=uid, generated_at=UTC, source_dataset="TAT-QA"))
    ctx = dict(
        doc_id="d",
        text="Revenue: 12",
        domain="finance",
        sha256=text_sha256("Revenue: 12"),
        acl_context=dict(completeness="full_document"),
    )
    unit = dict(
        unit_id=uid,
        dataset="QA-D2",
        domain="finance",
        question=case["question"],
        gold=gold,
        contexts=[ctx],
        difficulty="easy",
        evaluation_k=5,
        track="PUBLIC",
        source="synthetic",
        scenario="跨域",
        paraphrases=case["paraphrases"],
        metadata=dict(created_at=UTC, paraphrases=case["paraphrases"]),
    )
    check_projection(unit, candidate)
    for change in [
        dict(source_type=None),
        dict(source="human"),
        dict(gold=dict(gold, ranking_annotations={})),
        dict(paraphrases=[]),
        dict(scenario="cross_domain"),
        dict(domain="a0b1c2d3"),
        dict(domain="hr", contexts=[dict(ctx, domain="hr")]),
        dict(contexts=[dict(ctx, domain="e78f8b29")]),
        dict(question="Wrong?"),
    ]:
        with pytest.raises(ValueError):
            check_projection({**unit, **change}, candidate)


def test_non_d2_not_subject_to_d2_rules(tmp_path):
    (tmp_path / "source-envelope.s2.json").write_text(json.dumps({"units": [{"dataset": "QA-D1"}]}))
    assert check_d2_package(tmp_path) == []


def test_scope_guard_flags_question_echo_and_invented_numbers():
    with pytest.raises(ValueError, match="D2_QUESTION_ECHO_REVIEW"):
        check_point_scope(
            "北京市属国有企事业单位应当向谁提交申请？", "市属国有企事业单位", "向主管部门提交申请"
        )
    with pytest.raises(ValueError, match="D2_POINT_SCOPE_REVIEW"):
        check_point_scope(
            "需经哪个机构公布？", "经学校申报及评审后公布", "经学校申报及评审后由市教委公布"
        )
    with pytest.raises(ValueError, match="D2_POINT_NUMBER_REVIEW"):
        check_point_scope("最高补贴多少？", "年度最高补贴30万元", "年度最高补贴20万元")
    check_point_scope("最高补贴多少？", "年度最高补贴20万元", "年度最高补贴20万元")
