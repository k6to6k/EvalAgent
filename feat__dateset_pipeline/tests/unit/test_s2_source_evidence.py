"""Regression checks for source reproducibility and short review citations."""

from copy import deepcopy

import pytest

from openkb_eval.datasets.builder.s2_generate.handoff_provenance import externalize_evidence
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import text_sha256
from openkb_eval.datasets.builder.s2_generate.source_evidence import (
    QUOTE_REVIEW_CHARS,
    index_sources,
    quote_windows,
)


def source(text):
    return {"doc_id": "d", "chunk_id": "c", "text": text, "text_sha256": text_sha256(text)}


def trace(text, part, number):
    start = text.index(part)
    return {
        "unit_id": str(number),
        "doc_id": "d",
        "chunk_id": "c",
        "text": part,
        "chunk_text_sha256": text_sha256(text),
        "char_range": [start, start + len(part)],
    }


def candidate(text, parts):
    return {
        "unit_id": "QAD1-0001",
        "contexts": [{"doc_id": "d", "text": text}],
        "gold": {
            "gold_doc_ids": ["d"],
            "answer_points": parts,
            "gold_spans": [{"doc_id": "d", "span": p} for p in parts],
        },
        "metadata": {
            "trace_chunks": [trace(text, p, i) for i, p in enumerate(parts)],
            "answer_point_bindings": [
                {"point": p, "unit_ids": [str(i)]} for i, p in enumerate(parts)
            ],
        },
    }


@pytest.mark.parametrize("gap,merge", [("", True), ("； ", True), ("。其他事项另办。", False)])
def test_short_quotes_preserve_binding_and_exact_separator(gap, merge):
    parts = ["省内业务在当地备案", "跨省业务向主管部门备案。"]
    text = gap.join(parts)
    unit = candidate(text, parts)
    before = deepcopy(unit)
    result, row = externalize_evidence(
        unit, created_at="2026-12-14T08:00:00Z", sources=index_sources([source(text)])
    )
    assert unit == before
    assert [s["span"] for s in result["gold"]["gold_spans"]] == ([text] if merge else parts)
    assert result["gold"]["answer_points"] == parts
    assert row["trace_chunks"] == before["metadata"]["trace_chunks"]
    assert row["answer_point_bindings"] == before["metadata"]["answer_point_bindings"]


def test_extra_trace_and_precise_locator_do_not_expand_quote():
    text = "申请由学校受理。材料由档案室保管。"
    unit = candidate(text, [text[:8]])
    unit["gold"]["gold_spans"][0].update(start=0, end=8)
    unit["metadata"]["trace_chunks"].append(trace(text, text[8:], 1))
    result, _ = externalize_evidence(
        unit, created_at="2026-12-14T08:00:00Z", sources=index_sources([source(text)])
    )
    assert result["gold"] == unit["gold"]


def test_long_quotes_are_never_cut_or_joined_across_unrelated_text():
    parts = ["甲" * (QUOTE_REVIEW_CHARS - 2), "乙方自行办理。"]
    text = "".join(parts)
    idx = index_sources([source(text)])
    assert quote_windows([trace(text, p, i) for i, p in enumerate(parts)], idx) == [
        ("d", p) for p in parts
    ]
    with pytest.raises(ValueError, match="GOLD_QUOTE_TOO_LONG_REVIEW_REQUIRED"):
        externalize_evidence(
            candidate(text, [text]), created_at="2026-12-14T08:00:00Z", sources=idx
        )


def test_do_not_join_reverse_order_or_different_blocks():
    parts = ["甲方自行办理。", "乙方自行办理。"]
    text = "".join(parts)
    a, b = (trace(text, p, i) for i, p in enumerate(parts))
    idx = index_sources([source(text), {**source(text), "chunk_id": "c2"}])
    assert len(quote_windows([b, a], idx)) == 2
    assert len(quote_windows([a, {**b, "chunk_id": "c2"}], idx)) == 2


@pytest.mark.parametrize(
    "labels", [("**住院治疗**：", "**门急诊治疗**："), ("住院治疗：", "门急诊治疗：")]
)
def test_parallel_benefits_require_the_source_labels(labels):
    parts = [
        "保险期满治疗未结束，最长延至保单满期后第30日（含）",
        "保险期满治疗未结束，最长延至保单满期后第15日（含）",
    ]
    labelled = [label + part for label, part in zip(labels, parts, strict=True)]
    text = "保险责任延续 - " + " - ".join(labelled)
    idx = index_sources([source(text)])
    for missing in (0, 1):
        excerpts = labelled.copy()
        excerpts[missing] = parts[missing]
        with pytest.raises(ValueError, match=f"GOLD_QUOTE_SUBJECT_MISSING:span={missing + 1}"):
            externalize_evidence(
                candidate(text, excerpts), created_at="2026-12-14T08:00:00Z", sources=idx
            )
    unit = candidate(text, labelled)
    result, _ = externalize_evidence(unit, created_at="2026-12-14T08:00:00Z", sources=idx)
    assert [s["span"] for s in result["gold"]["gold_spans"]] == labelled


def test_quote_inside_longer_trace_cannot_drop_label():
    text = "**住院治疗**：最长延至第30日（含）"
    unit = candidate(text, [text])
    unit["gold"]["gold_spans"][0]["span"] = "最长延至第30日（含）"
    with pytest.raises(ValueError, match="GOLD_QUOTE_SUBJECT_MISSING"):
        externalize_evidence(
            unit, created_at="2026-12-14T08:00:00Z", sources=index_sources([source(text)])
        )


def test_shared_quote_may_support_multiple_points_but_not_omit_one():
    text = "资料由学校受理，并交档案室保管。"
    unit = candidate(text, [text])
    points = ["学校受理", "交档案室保管"]
    unit["gold"]["answer_points"] = points
    unit["metadata"]["answer_point_bindings"] = [{"point": p, "unit_ids": ["0"]} for p in points]
    idx = index_sources([source(text)])
    result, _ = externalize_evidence(unit, created_at="2026-12-14T08:00:00Z", sources=idx)
    assert len(result["gold"]["gold_spans"]) == 1
    unit["gold"]["gold_spans"][0]["span"] = "资料由学校受理"
    with pytest.raises(ValueError, match="GOLD_QUOTE_POINT_UNCOVERED:point=2"):
        externalize_evidence(unit, created_at="2026-12-14T08:00:00Z", sources=idx)


def test_duplicate_gold_quote_fails_before_s3_deduplication():
    text = "申请人提交原件。"
    unit = candidate(text, [text])
    unit["gold"]["gold_spans"] *= 2
    with pytest.raises(ValueError, match="GOLD_QUOTE_DUPLICATE"):
        externalize_evidence(
            unit, created_at="2026-12-14T08:00:00Z", sources=index_sources([source(text)])
        )


def test_unknown_duplicate_or_shifted_source_is_rejected():
    text = "申请人提交原件。"
    block = source(text)
    with pytest.raises(ValueError, match="DUPLICATE"):
        index_sources([block, block])
    with pytest.raises(ValueError, match="EMPTY"):
        index_sources([])
    idx = index_sources([block])
    selected = trace(text, "提交", 1)
    with pytest.raises(ValueError, match="SOURCE_BLOCK_NOT_FOUND"):
        quote_windows([{**selected, "doc_id": "elsewhere"}], idx)
    with pytest.raises(ValueError, match="SOURCE_TRACE_TEXT_MISMATCH"):
        quote_windows([{**selected, "char_range": [0, 2]}], idx)
