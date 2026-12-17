"""BEIR → S1 授权 JSONL 转换单测；不读真实 47MB 语料，全部用小 fixture。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.errors import ConfigurationError, CorpusIngestError
from openkb_eval.datasets.builder.s1_corpus import beir
from openkb_eval.datasets.builder.s1_corpus.ingest import load_authorized_jsonl
from openkb_eval.datasets.builder.s1_corpus.models import SourceKind, Track

SNAPSHOT = datetime(2026, 10, 28, tzinfo=timezone.utc)


def _write_corpus(
    root: Path,
    rows: list[dict[str, str]],
    *,
    license_key: str = "CC-BY-4.0",
    commercial_ok: bool = True,
) -> Path:
    """构造 benchmarks/fiqa/fiqa 目录、SHA256 清单与语料登记清单。"""
    corpus_dir = root / "fiqa" / "fiqa"
    corpus_dir.mkdir(parents=True)
    payload = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
    (corpus_dir / "corpus.jsonl").write_bytes(payload)
    checksum = {
        "corpus_id": "fiqa",
        "license": license_key,
        "downloaded_at": "2026-10-28T00:00:00+00:00",
        "files": [
            {
                "path": "fiqa/corpus.jsonl",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
            }
        ],
    }
    (root / "fiqa.sha256.json").write_text(json.dumps(checksum), encoding="utf-8")
    registry = {
        "corpora": [
            {
                "corpus_id": "fiqa",
                "license": license_key,
                "commercial_ok": commercial_ok,
                "license_status": "verified" if commercial_ok else "pending_review",
            }
        ]
    }
    (root / "manifest.json").write_text(json.dumps(registry), encoding="utf-8")
    return corpus_dir


def _rows(count: int) -> list[dict[str, str]]:
    return [
        {"_id": str(index), "title": f"title{index}", "text": f"body {index} " + "word " * 80}
        for index in range(count)
    ]


class TestConvert:
    def test_convert_writes_public_qa_d2_documents(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(12))
        dest = tmp_path / "out.jsonl"

        documents = beir.convert(corpus_dir, dest, limit=10, snapshot_at=SNAPSHOT)

        assert len(documents) == 10
        assert dest.is_file()
        first = documents[0]
        assert first.doc_id == "fiqa-0"
        assert first.track is Track.PUBLIC
        assert first.target_datasets == ["QA-D2"]
        assert first.scenario == "cross_domain"
        assert first.domain == "finance" and first.lang == "en"
        assert first.provenance.kind is SourceKind.BEIR
        assert first.provenance.license == "CC-BY-4.0"
        assert first.provenance.license_verified is True
        assert first.provenance.classification == "public"
        assert first.entity_list == []
        assert first.text.startswith("title0\n")
        expected = hashlib.sha256(first.text.encode("utf-8")).hexdigest()
        assert first.provenance.content_sha256 == expected

    def test_selection_is_deterministic(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(5))
        first = beir.convert(corpus_dir, tmp_path / "a.jsonl", limit=3, snapshot_at=SNAPSHOT)
        second = beir.convert(corpus_dir, tmp_path / "b.jsonl", limit=3, snapshot_at=SNAPSHOT)

        assert [d.doc_id for d in first] == [d.doc_id for d in second]
        assert (tmp_path / "a.jsonl").read_bytes() == (tmp_path / "b.jsonl").read_bytes()

    def test_output_passes_existing_ingest_gate(self, tmp_path: Path) -> None:
        """转换产物必须能直接被现有 ingest 硬门接受，不绕校验。"""
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        dest = tmp_path / "out.jsonl"
        beir.convert(corpus_dir, dest, limit=3, snapshot_at=SNAPSHOT)

        loaded = load_authorized_jsonl(dest)

        assert len(loaded) == 3
        assert all(d.track is Track.PUBLIC for d in loaded)

    def test_empty_title_uses_body_only(self, tmp_path: Path) -> None:
        rows = [{"_id": "1", "title": "", "text": "only body " + "x " * 40}]
        corpus_dir = _write_corpus(tmp_path, rows)

        documents = beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

        assert documents[0].text.startswith("only body")
        assert "\n" not in documents[0].text.split("only body")[0]


class TestRejections:
    def test_checksum_mismatch_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        (corpus_dir / "corpus.jsonl").write_text('{"_id":"9","text":"tampered"}\n', encoding="utf-8")

        with pytest.raises(CorpusIngestError, match="完整性校验失败"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)
        assert not (tmp_path / "o.jsonl").exists()

    def test_missing_checksum_manifest_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        (tmp_path / "fiqa.sha256.json").unlink()

        with pytest.raises(ConfigurationError, match="缺少 SHA256 清单"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

    @pytest.mark.parametrize("license_key", ["CC-BY-NC-2.0", "CC-BY-SA-4.0", "unknown"])
    def test_non_distributable_license_rejected(
        self, tmp_path: Path, license_key: str
    ) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3), license_key=license_key)

        with pytest.raises(CorpusIngestError):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

    def test_unregistered_corpus_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        renamed = corpus_dir.rename(tmp_path / "fiqa" / "scifact")

        with pytest.raises(ConfigurationError, match="未登记的 BEIR 语料"):
            beir.convert(renamed, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

    def test_insufficient_documents_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(2))

        with pytest.raises(CorpusIngestError, match="可用文档不足"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=10, snapshot_at=SNAPSHOT)

    def test_duplicate_doc_id_rejected(self, tmp_path: Path) -> None:
        rows = [{"_id": "1", "text": "a " * 50}, {"_id": "1", "text": "b " * 50}]
        corpus_dir = _write_corpus(tmp_path, rows)

        with pytest.raises(CorpusIngestError, match="重复 doc_id"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=2, snapshot_at=SNAPSHOT)

    def test_invalid_limit_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))

        with pytest.raises(ConfigurationError, match="limit"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=0, snapshot_at=SNAPSHOT)

    def test_corpus_id_mismatch_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        manifest_path = tmp_path / "fiqa.sha256.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["corpus_id"] = "other"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with pytest.raises(CorpusIngestError, match="corpus_id"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

    def test_pending_license_rejected_before_conversion(self, tmp_path: Path) -> None:
        """清单 commercial_ok 非 true 时拒绝转换（fiqa 2026-10-29 现状）。"""
        corpus_dir = _write_corpus(tmp_path, _rows(3), commercial_ok=False)

        with pytest.raises(CorpusIngestError, match="许可未获准自动获取"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)
        assert not (tmp_path / "o.jsonl").exists()

    def test_missing_registry_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        (tmp_path / "manifest.json").unlink()

        with pytest.raises(ConfigurationError, match="缺少语料清单"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)

    def test_corpus_absent_from_registry_rejected(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        (tmp_path / "manifest.json").write_text('{"corpora": []}', encoding="utf-8")

        with pytest.raises(CorpusIngestError, match="未登记该语料"):
            beir.convert(corpus_dir, tmp_path / "o.jsonl", limit=1, snapshot_at=SNAPSHOT)


class TestCli:
    def test_cli_uses_manifest_snapshot_time(self, tmp_path: Path) -> None:
        corpus_dir = _write_corpus(tmp_path, _rows(3))
        dest = tmp_path / "out.jsonl"

        assert beir.main(["--corpus-dir", str(corpus_dir), "--dest", str(dest), "--limit", "2"]) == 0
        rows = [json.loads(line) for line in dest.read_text(encoding="utf-8").splitlines()]
        assert rows[0]["provenance"]["snapshot_at"].startswith("2026-10-28")

    def test_cli_returns_nonzero_on_failure(self, tmp_path: Path) -> None:
        missing = tmp_path / "fiqa" / "fiqa"

        assert beir.main(["--corpus-dir", str(missing), "--dest", str(tmp_path / "o.jsonl")]) == 2
