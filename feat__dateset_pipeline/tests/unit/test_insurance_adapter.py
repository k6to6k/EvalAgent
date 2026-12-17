"""保险语料适配器测试。"""

from __future__ import annotations

from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.insurance_adapter import (
    convert_a_class,
    write_authorized_jsonl,
)
from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceKind,
    Track,
)


def _write_clean(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_clean_file_converts_to_private_sourcedocument(tmp_path: Path) -> None:
    _write_clean(tmp_path, "20款产品/产品A/FAQ.md", "# FAQ\n\n问：如何投保？\n\n答：线上投保。")
    documents, results = convert_a_class(tmp_path)
    assert len(documents) == 1
    assert len(results) == 1
    doc = documents[0]
    assert doc.track is Track.PRIVATE
    assert doc.doc_id.startswith("insurance-")
    assert doc.lang == "zh"
    assert doc.provenance.kind is SourceKind.AUTHORIZED_SNAPSHOT
    assert doc.provenance.license == "INTERNAL"
    assert doc.provenance.native_id.endswith("FAQ.md")
    assert "问：如何投保" in doc.text


def test_sensitive_file_is_excluded(tmp_path: Path) -> None:
    _write_clean(tmp_path, "投保单.md", "身份证：320705198705082044")
    documents, results = convert_a_class(tmp_path)
    assert documents == []
    assert results[0].category == "C"


def test_stable_doc_id_for_same_input(tmp_path: Path) -> None:
    _write_clean(tmp_path, "产品A/说明.md", "# 产品A\n\n正文")
    documents_a, _ = convert_a_class(tmp_path)
    documents_b, _ = convert_a_class(tmp_path)
    assert documents_a[0].doc_id == documents_b[0].doc_id


def test_write_authorized_jsonl_roundtrip(tmp_path: Path) -> None:
    import json

    _write_clean(tmp_path, "产品B/FAQ.md", "# FAQ\n\n问：如何理赔？\n\n答：线上申请。")
    documents, _ = convert_a_class(tmp_path)
    dest = tmp_path / "out" / "insurance.jsonl"
    written = write_authorized_jsonl(documents, dest)
    assert written == 1
    rows = [json.loads(line) for line in dest.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["doc_id"] == documents[0].doc_id
    assert rows[0]["track"] == "PRIVATE"
