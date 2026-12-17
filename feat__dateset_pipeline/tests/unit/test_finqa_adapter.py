"""FinQA 输入适配器单测。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.finqa_adapter import (
    convert_entry,
    convert_file,
    entry_to_text,
    table_to_text,
)
from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import SourceKind, Track

SNAPSHOT = datetime(2026, 10, 30, tzinfo=timezone.utc)


def _sample_entry() -> dict[str, object]:
    return {
        "id": "TEST/2020/page_1.pdf-1",
        "pre_text": ["Revenue increased by 10% in 2020.", "The company expanded into new markets."],
        "post_text": ["Net income reached $1.2 billion.", "Operating margin improved to 15%."],
        "table": [
            ["", "2020", "2019"],
            ["Revenue", "$1000", "$900"],
            ["Net Income", "$120", "$100"],
        ],
        "qa": {
            "question": "What was the revenue growth in 2020?",
            "gold_inds": {"text_0": "Revenue increased by 10% in 2020."},
        },
    }


class TestTableToText:
    def test_table_converts_to_markdown(self) -> None:
        table = [["", "2020", "2019"], ["Revenue", "$1000", "$900"]]
        text = table_to_text(table)

        assert "|  | 2020 | 2019 |" in text
        assert "| --- | --- | --- |" in text
        assert "| Revenue | $1000 | $900 |" in text

    def test_empty_table_returns_empty(self) -> None:
        assert table_to_text([]) == ""


class TestEntryToText:
    def test_merges_pre_table_post(self) -> None:
        entry = _sample_entry()
        text = entry_to_text(entry)

        assert "Revenue increased by 10% in 2020." in text
        assert "| Revenue | $1000 | $900 |" in text
        assert "Net income reached $1.2 billion." in text


class TestConvertEntry:
    def test_convert_produces_public_beir_document(self) -> None:
        entry = _sample_entry()
        doc = convert_entry(entry, snapshot_at=SNAPSHOT)

        assert doc.doc_id == "finqa-TEST-2020-page_1.pdf-1"
        assert doc.track is Track.PUBLIC
        assert doc.provenance.kind is SourceKind.FINQA_NATIVE
        # 许可勘误：FinQA 官方 LICENSE 为 MIT（2026-11-02 官方仓库核验）
        assert doc.provenance.license == "MIT"
        assert doc.provenance.license_verified is True
        # 溯源补充：源数据集与原生 ID（祖堃 H02 复核⑤）
        assert doc.provenance.source_dataset == "FinQA"
        assert doc.provenance.native_id == "TEST/2020/page_1.pdf-1"
        assert doc.target_datasets == ["QA-D2"]
        assert doc.scenario == "cross_domain"
        assert doc.domain == "test"
        assert doc.lang == "en"

    def test_missing_id_rejected(self) -> None:
        entry = _sample_entry()
        entry["id"] = ""

        with pytest.raises(ValueError, match="缺少 id"):
            convert_entry(entry, snapshot_at=SNAPSHOT)

    def test_empty_text_rejected(self) -> None:
        entry = _sample_entry()
        entry["pre_text"] = []
        entry["post_text"] = []
        entry["table"] = []

        with pytest.raises(ValueError, match="正文为空"):
            convert_entry(entry, snapshot_at=SNAPSHOT)


class TestConvertFile:
    def test_convert_file_passes_ingest_gate(self, tmp_path: Path) -> None:
        source = tmp_path / "train.json"
        source.write_text(json.dumps([_sample_entry()]), encoding="utf-8")
        dest = tmp_path / "out.jsonl"

        docs = convert_file(source, dest, limit=1)

        assert len(docs) == 1
        loaded = load_authorized_jsonl(dest)
        assert len(loaded) == 1
        assert loaded[0].track is Track.PUBLIC

    def test_convert_respects_limit(self, tmp_path: Path) -> None:
        entries = [_sample_entry() for _ in range(5)]
        source = tmp_path / "train.json"
        source.write_text(json.dumps(entries), encoding="utf-8")
        dest = tmp_path / "out.jsonl"

        docs = convert_file(source, dest, limit=3)

        assert len(docs) == 3
