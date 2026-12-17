"""有语义的合成文档生成器单测。"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s1_corpus.chunking import whitespace_tokens
from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import SourceKind, Track
from tests.helpers.semantic_s1 import semantic_document, write_semantic_documents


class TestSemanticDocuments:
    def test_ten_documents_have_complete_facts(self, tmp_path: Path) -> None:
        path = tmp_path / "semantic.jsonl"
        documents = write_semantic_documents(path)

        assert len(documents) == 10
        assert all(d.track is Track.PRIVATE for d in documents)
        assert all(d.target_datasets == ["QA-D1"] for d in documents)
        assert all(d.lang == "zh" for d in documents)
        assert all(d.provenance.kind is SourceKind.AUTHORIZED_SNAPSHOT for d in documents)
        assert all(d.provenance.authorization_ref == "SYNTHETIC-SEMANTIC-DEMO" for d in documents)

    def test_documents_cover_different_topics(self, tmp_path: Path) -> None:
        path = tmp_path / "semantic.jsonl"
        documents = write_semantic_documents(path)
        doc_ids = {d.doc_id for d in documents}

        assert len(doc_ids) == 10
        assert "semantic-hr-annual-leave" in doc_ids
        assert "semantic-fin-expense" in doc_ids
        assert "semantic-it-password" in doc_ids

    def test_documents_have_multiple_tokens_for_chunking(self) -> None:
        """关键分句间插入空格，确保中文文档能切出多个 chunk。"""
        document = semantic_document(1)
        tokens = whitespace_tokens(document.text)

        assert len(tokens) >= 5, f"中文文档应有足够 token 供切分，实际 {len(tokens)}"

    def test_output_passes_ingest_gate(self, tmp_path: Path) -> None:
        path = tmp_path / "semantic.jsonl"
        write_semantic_documents(path)

        loaded = load_authorized_jsonl(path)

        assert len(loaded) == 10
        assert all(d.provenance.license_verified for d in loaded)

    def test_invalid_number_rejected(self) -> None:
        with pytest.raises(ValueError, match="文档编号须在"):
            semantic_document(0)
        with pytest.raises(ValueError, match="文档编号须在"):
            semantic_document(11)

    def test_deterministic_output(self, tmp_path: Path) -> None:
        first = semantic_document(1)
        second = semantic_document(1)

        assert first.text == second.text
        assert first.provenance.content_sha256 == second.provenance.content_sha256
