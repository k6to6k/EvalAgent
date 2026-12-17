"""TAT-QA 输入适配器单测。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import SourceKind, Track
from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import (
    context_to_text,
    convert_context,
    convert_file,
    table_to_text,
)

SNAPSHOT = datetime(2026, 10, 30, tzinfo=timezone.utc)


def _sample_context() -> dict[str, object]:
    return {
        "table": {
            "uid": "test-uid-1234",
            "table": [
                ["", "2020", "2019"],
                ["Revenue", "$1000", "$900"],
            ],
        },
        "paragraphs": [
            {
                "uid": "para-1",
                "order": 1,
                "text": "Revenue increased by 10% in 2020.",
            },
            {
                "uid": "para-2",
                "order": 2,
                "text": "Net income reached $1.2 billion.",
            },
        ],
        "questions": [
            {
                "uid": "q-1",
                "question": "What was the revenue growth?",
                "answer": 0.1,
                "rel_paragraphs": ["1"],
            }
        ],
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


class TestContextToText:
    def test_merges_table_and_paragraphs(self) -> None:
        context = _sample_context()
        text = context_to_text(context)

        assert "| Revenue | $1000 | $900 |" in text
        assert "Revenue increased by 10% in 2020." in text
        assert "Net income reached $1.2 billion." in text

    def test_paragraphs_sorted_by_order(self) -> None:
        context = _sample_context()
        # 打乱 order
        context["paragraphs"][0]["order"] = 2
        context["paragraphs"][1]["order"] = 1
        text = context_to_text(context)

        # order=1 的应该在前面
        assert text.index("Net income reached") < text.index("Revenue increased")


class TestConvertContext:
    def test_convert_produces_public_beir_document(self) -> None:
        context = _sample_context()
        doc = convert_context(context, snapshot_at=SNAPSHOT)

        assert doc.doc_id == "tatqa-test-uid-1234"
        assert doc.track is Track.PUBLIC
        assert doc.provenance.kind is SourceKind.TATQA_NATIVE
        assert doc.provenance.license == "CC-BY-4.0"
        assert doc.provenance.license_verified is True
        assert doc.provenance.source_dataset == "TAT-QA"
        assert doc.provenance.native_id == "test-uid-1234"
        assert doc.target_datasets == ["QA-D2"]
        assert doc.scenario == "cross_domain"
        assert doc.lang == "en"

    def test_missing_table_uid_rejected(self) -> None:
        context = _sample_context()
        context["table"]["uid"] = ""

        with pytest.raises(ValueError, match="缺少 table.uid"):
            convert_context(context, snapshot_at=SNAPSHOT)

    def test_empty_text_rejected(self) -> None:
        context = _sample_context()
        context["table"]["table"] = []
        context["paragraphs"] = []

        with pytest.raises(ValueError, match="正文为空"):
            convert_context(context, snapshot_at=SNAPSHOT)


class TestConvertFile:
    def test_convert_file_passes_ingest_gate(self, tmp_path: Path) -> None:
        source = tmp_path / "train.json"
        source.write_text(json.dumps([_sample_context()]), encoding="utf-8")
        dest = tmp_path / "out.jsonl"

        docs = convert_file(source, dest, limit=1)

        assert len(docs) == 1
        loaded = load_authorized_jsonl(dest)
        assert len(loaded) == 1
        assert loaded[0].track is Track.PUBLIC

    def test_convert_respects_limit(self, tmp_path: Path) -> None:
        contexts = [_sample_context() for _ in range(5)]
        source = tmp_path / "train.json"
        source.write_text(json.dumps(contexts), encoding="utf-8")
        dest = tmp_path / "out.jsonl"

        docs = convert_file(source, dest, limit=3)

        assert len(docs) == 3
