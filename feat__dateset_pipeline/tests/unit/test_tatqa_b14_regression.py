"""郑松屹 B17 静态回归对应的固定官方 TAT-QA 测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks
from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import convert_context

REPO_ROOT = Path(__file__).resolve().parents[2]
OFFICIAL_TRAIN = REPO_ROOT / "benchmarks/tatqa_raw/tatqa_dataset_train.json"
SNAPSHOT = datetime(2026, 10, 30, tzinfo=UTC)

EXPECTED_UNITS = {
    "eaf92f5c-0a32-4cad-9919-067ae4c20978": None,
    "55a6d4e1-749a-4f1f-a17f-057574f0a67b": "thousand",
    "6ac88a2b-8bf4-4f1e-b5ac-94c398025cc6": "thousand",
    "07a4ef02-b519-4377-bee3-43a5c301ccd9": "thousand",
    "a1b216be-dfad-406d-8082-6e85ccde7d52": "million",
    "14515128-fc06-4c72-863c-996d81214fe9": None,
    "e8d97ec8-c820-48d8-b35b-6606d1837c68": "percent",
}
DUPLICATE_PARAGRAPHS = {
    "5f46a008-12b7-4c0d-b9e5-4b8e31cb0ba8": 3,
    "55a6d4e1-749a-4f1f-a17f-057574f0a67b": 5,
    "2871c709-66f8-407b-8230-8d42b00bf3da": 1,
    "140fe0b2-83b5-4b5b-8336-109148b5fe75": 2,
}


def _entries() -> list[dict[str, object]]:
    if not OFFICIAL_TRAIN.is_file():
        pytest.skip("官方 TAT-QA 固定快照未随开源代码仓分发")
    return json.loads(OFFICIAL_TRAIN.read_text(encoding="utf-8"))


def _entry(native_id: str) -> dict[str, object]:
    return next(entry for entry in _entries() if entry["table"]["uid"] == native_id)  # type: ignore[index]


def _text(native_id: str) -> str:
    return convert_context(_entry(native_id), snapshot_at=SNAPSHOT).text


def _unit(text: str) -> str | None:
    return next(
        (line.removeprefix("Unit: ") for line in text.splitlines() if line.startswith("Unit: ")),
        None,
    )


@pytest.mark.parametrize(("native_id", "expected_unit"), EXPECTED_UNITS.items())
def test_b14_c01_c05_c06_c07_c08_c13_c14_units(native_id: str, expected_unit: str | None) -> None:
    text = _text(native_id)
    assert _unit(text) == expected_unit
    if expected_unit is None:
        assert "Unit:" not in text


def test_mixed_question_scales_are_explicitly_not_a_document_unit() -> None:
    text = _text("e8d97ec8-c820-48d8-b35b-6606d1837c68")
    assert "Scale: mixed" in text
    assert "Unit: million" not in text


@pytest.mark.parametrize(
    ("native_id", "order", "tail"),
    [
        ("71477cc4-dfb0-4b37-8dd5-802eb26c7d2b", 5, "taxes."),
        ("140fe0b2-83b5-4b5b-8336-109148b5fe75", 7, "Golden Ridge."),
    ],
)
def test_b14_c03_c11_short_tails_survive_conversion_and_chunking(
    native_id: str, order: int, tail: str
) -> None:
    entry = _entry(native_id)
    paragraph = next(p for p in entry["paragraphs"] if p["order"] == order)  # type: ignore[index]
    document = convert_context(entry, snapshot_at=SNAPSHOT)
    assert paragraph["text"] in document.text
    config = PipelineConfig(
        batch_id="B-2026-11-18",
        data_root=Path("unused"),
        scenario_mix={"cross_domain": 1.0},
        seed_quota=2,
        chunk_tokens=64,
        overlap_tokens=16,
        min_quality=0.5,
        operator="test",
    )
    chunks, _, _, _, _ = _build_chunks([document], config, None)
    matching = [chunk for chunk in chunks if tail in chunk.text]
    assert matching
    assert any(
        f"[PARAGRAPH order={order}]" in chunk.text
        and paragraph["text"] in chunk.text
        and chunk.text.endswith("[/PARAGRAPH]")
        for chunk in matching
    )


@pytest.mark.parametrize(("native_id", "order"), DUPLICATE_PARAGRAPHS.items())
def test_b14_c02_c04_c09_c12_context_note_are_not_duplicated(native_id: str, order: int) -> None:
    entry = _entry(native_id)
    paragraph = next(p for p in entry["paragraphs"] if p["order"] == order)  # type: ignore[index]
    assert _text(native_id).count(paragraph["text"]) == 1


def test_same_text_in_different_official_paragraphs_is_not_deduplicated() -> None:
    entry = _entry("991d23d7-f32d-4954-8e1d-87ad22470fcf")
    document = convert_context(entry, snapshot_at=SNAPSHOT)
    config = PipelineConfig(
        batch_id="B-2026-11-19",
        data_root=Path("unused"),
        scenario_mix={"cross_domain": 1.0},
        seed_quota=2,
        chunk_tokens=64,
        overlap_tokens=16,
        min_quality=0.5,
        operator="test",
    )
    chunks, _, _, _, _ = _build_chunks([document], config, None)
    for order in (8, 11):
        paragraph = next(p for p in entry["paragraphs"] if p["order"] == order)  # type: ignore[index]
        token_count = len(paragraph["text"].split())
        paragraph_chunks = [c for c in chunks if f"[PARAGRAPH order={order}]" in c.text]
        assert paragraph_chunks
        assert all(
            any(c.token_start <= index < c.token_end for c in paragraph_chunks)
            for index in range(token_count)
        )


def test_b14_c10_all_ten_official_paragraphs_survive_conversion() -> None:
    entry = _entry("d0cdf7d2-84af-467b-ac8e-87c72247054a")
    text = convert_context(entry, snapshot_at=SNAPSHOT).text
    assert len(entry["paragraphs"]) == 10
    for paragraph in entry["paragraphs"]:  # type: ignore[union-attr]
        assert text.count(paragraph["text"]) == 1
        assert f"[PARAGRAPH order={paragraph['order']}]" in text
