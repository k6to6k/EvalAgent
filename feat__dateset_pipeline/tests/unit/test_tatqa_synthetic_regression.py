"""不依赖官方快照的最小 TAT-QA 边界回归。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks
from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import context_to_text, convert_context

SNAPSHOT = datetime(2026, 10, 30, tzinfo=UTC)


def _context(long_text: str) -> dict[str, object]:
    return {
        "table": {
            "uid": "synthetic-mixed-units",
            "table": [
                ["", "2020"],
                ["Revenue (in millions)", "$12"],
                ["Subscribers (in thousands)", "34"],
            ],
        },
        "paragraphs": [
            {"uid": "p1", "order": 1, "text": "Synthetic title."},
            {"uid": "p2", "order": 2, "text": long_text},
        ],
        "questions": [
            {"scale": "million", "answer_type": "span", "answer_from": "table"},
            {"scale": "percent", "answer_type": "arithmetic", "answer_from": "table"},
        ],
    }


def test_mixed_table_units_never_collapse_to_one_unit() -> None:
    text = context_to_text(_context("short paragraph"))

    assert "Unit:" not in text
    assert "Scale: mixed" in text
    assert "Revenue (in millions)" in text
    assert "Subscribers (in thousands)" in text


def test_single_quantity_unit_with_percent_questions_stays_explicit() -> None:
    context = _context("short paragraph")
    context["table"]["table"] = [
        ["", "2020"],
        ["Revenue (in millions)", "$12"],
    ]
    text = context_to_text(context)

    assert "Unit: million" in text
    assert "Scale: mixed" in text


def test_paragraph_markers_do_not_consume_body_window_coordinates() -> None:
    body = " ".join(f"w{index}" for index in range(115))
    document = convert_context(_context(body), snapshot_at=SNAPSHOT)
    config = PipelineConfig(
        batch_id="B-2026-11-21",
        data_root=Path("unused"),
        scenario_mix={"cross_domain": 1.0},
        seed_quota=2,
        chunk_tokens=64,
        overlap_tokens=16,
        min_quality=0.5,
        operator="test",
    )

    chunks, _, _, _, _ = _build_chunks([document], config, None)
    paragraph_chunks = [chunk for chunk in chunks if "[PARAGRAPH order=2]" in chunk.text]

    assert paragraph_chunks
    assert all(
        any(chunk.token_start <= index < chunk.token_end for chunk in paragraph_chunks)
        for index in range(115)
    )
    assert all(chunk.token_len == chunk.token_end - chunk.token_start for chunk in paragraph_chunks)
    assert any("w114" in chunk.text for chunk in paragraph_chunks)
