"""BEIR 语料下载脚本（benchmarks/fetch.py）单测。

不触外网：用 file:// URL 指向本地构造的 zip；禁商用与摘要不符用例直接走清单逻辑。
"""

from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FETCH_PATH = ROOT / "benchmarks" / "fetch.py"

_spec = importlib.util.spec_from_file_location("beir_fetch", FETCH_PATH)
assert _spec is not None and _spec.loader is not None
beir_fetch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(beir_fetch)


def _make_manifest(download_url: str) -> dict[str, Any]:
    return {
        "corpora": [
            {
                "corpus_id": "fiqa",
                "name": "FiQA-2018",
                "license": "CC-BY-4.0",
                "commercial_ok": True,
                "bundled": False,
                "path": "benchmarks/fiqa",
                "source_url": "https://sites.google.com/view/fiqa/home",
                "download_url": download_url,
                "retrieval_method": "download",
                "version": "FiQA-2018",
            }
        ]
    }


def _make_corpus_zip(tmp_path: Path, members: dict[str, str]) -> Path:
    zip_path = tmp_path / "fiqa.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return zip_path


@pytest.fixture()
def corpus_zip(tmp_path: Path) -> Path:
    """最小 FiQA 形态压缩包（corpus + queries + qrels）。"""
    return _make_corpus_zip(
        tmp_path,
        {
            "corpus.jsonl": '{"_id":"d1","title":"t","text":"x"}\n',
            "queries.jsonl": '{"_id":"q1","text":"question"}\n',
            "qrels/test.tsv": "query-id\tcorpus-id\tscore\nq1\td1\t1\n",
        },
    )


class TestNormalFetch:
    def test_download_extract_and_checksum_manifest(
        self, corpus_zip: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "benchmarks" / "fiqa"
        manifest = _make_manifest(corpus_zip.as_uri())

        assert beir_fetch.fetch("fiqa", manifest, dest) == 0
        assert (dest / "corpus.jsonl").is_file()
        assert (dest / "queries.jsonl").is_file()
        assert (dest / "qrels" / "test.tsv").is_file()

        checksum = json.loads(
            (tmp_path / "benchmarks" / "fiqa.sha256.json").read_text(encoding="utf-8")
        )
        assert checksum["corpus_id"] == "fiqa"
        assert checksum["license"] == "CC-BY-4.0"
        assert checksum["version"] == "FiQA-2018"
        assert checksum["source_url"].startswith("https://")
        assert checksum["download_url"].startswith("file://")
        assert len(checksum["archive"]["sha256"]) == 64
        assert {entry["path"] for entry in checksum["files"]} == {
            "corpus.jsonl",
            "queries.jsonl",
            "qrels/test.tsv",
        }

        assert beir_fetch.verify("fiqa", manifest, dest) == 0

    def test_fetch_refuses_nonempty_dest(self, corpus_zip: Path, tmp_path: Path) -> None:
        dest = tmp_path / "benchmarks" / "fiqa"
        dest.mkdir(parents=True)
        (dest / "occupied.txt").write_text("occupied", encoding="utf-8")
        manifest = _make_manifest(corpus_zip.as_uri())

        assert beir_fetch.fetch("fiqa", manifest, dest) == 5


class TestFailure:
    def test_missing_archive_returns_nonzero(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.zip"
        manifest = _make_manifest(missing.as_uri())

        assert beir_fetch.fetch("fiqa", manifest, tmp_path / "fiqa") == 5
        assert not (tmp_path / "fiqa" / "corpus.jsonl").exists()

    def test_verify_detects_tampered_file(self, corpus_zip: Path, tmp_path: Path) -> None:
        dest = tmp_path / "fiqa"
        manifest = _make_manifest(corpus_zip.as_uri())
        assert beir_fetch.fetch("fiqa", manifest, dest) == 0

        (dest / "corpus.jsonl").write_text("tampered\n", encoding="utf-8")

        assert beir_fetch.verify("fiqa", manifest, dest) == 5

    def test_verify_without_manifest_returns_nonzero(self, tmp_path: Path) -> None:
        manifest = _make_manifest("file:///nonexistent.zip")
        assert beir_fetch.verify("fiqa", manifest, tmp_path / "fiqa") == 5

    def test_zip_slip_member_rejected(self, tmp_path: Path) -> None:
        zip_path = _make_corpus_zip(
            tmp_path, {"../evil.txt": "pwned", "corpus.jsonl": "{}\n"}
        )
        manifest = _make_manifest(zip_path.as_uri())
        dest = tmp_path / "fiqa"

        assert beir_fetch.fetch("fiqa", manifest, dest) == 5
        assert not (tmp_path / "evil.txt").exists()


class TestBlockedCorpus:
    """SciFact / MS MARCO 禁商用拦截：真实 manifest 条目，不允许自动获取。"""

    @pytest.mark.parametrize("corpus_id", ["beir-scifact", "beir-msmarco"])
    def test_blocked_corpus_returns_nonzero(
        self, corpus_id: str, tmp_path: Path
    ) -> None:
        manifest = beir_fetch.load_manifest()

        assert beir_fetch.fetch(corpus_id, manifest, tmp_path / corpus_id) == 3


class TestLicenseSummaryConflict:
    """摘要不符：commercial_ok 标记与许可摘要（CC BY-NC / 限非商业）自相矛盾必拒绝。"""

    @pytest.mark.parametrize(
        "license_key,commercial_ok",
        [
            ("CC-BY-NC-2.0", True),
            ("CC BY-NC 4.0", True),
            ("限非商业研究", True),
            ("CC-BY-4.0", False),
        ],
    )
    def test_conflicting_entry_rejected_before_download(
        self, license_key: str, commercial_ok: bool, tmp_path: Path
    ) -> None:
        corpus_zip = _make_corpus_zip(tmp_path, {"corpus.jsonl": "{}\n"})
        manifest = _make_manifest(corpus_zip.as_uri())
        entry = manifest["corpora"][0]
        entry["license"] = license_key
        entry["commercial_ok"] = commercial_ok

        assert beir_fetch.fetch("fiqa", manifest, tmp_path / "fiqa") == 4
        assert not (tmp_path / "fiqa" / "corpus.jsonl").exists()

    def test_real_manifest_entries_are_consistent(self) -> None:
        """登记在册的条目自身必须通过摘要一致性校验（防回归）。"""
        manifest = beir_fetch.load_manifest()
        for corpus in manifest["corpora"]:
            assert beir_fetch.validate_entry(corpus) == []


class TestCliList:
    def test_list_blocks_all_corpora_pending_license_review(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """fiqa 许可复核未结案前，全部语料均不得自动获取。"""
        assert beir_fetch.main(["--list"]) == 0
        out = capsys.readouterr().out
        for corpus_id in ("fiqa", "beir-scifact", "beir-msmarco"):
            assert f"{corpus_id}            禁止自动获取" in out or (
                corpus_id in out and "禁止自动获取" in out
            )
        assert "未核定" in out


class TestFiqaLicensePending:
    """2026-10-29 复核后 fiqa 许可待定：原 CC-BY-4.0 / commercial_ok=true 无依据。"""

    def test_fiqa_not_marked_commercial(self) -> None:
        manifest = beir_fetch.load_manifest()
        fiqa = next(c for c in manifest["corpora"] if c["corpus_id"] == "fiqa")

        assert fiqa["commercial_ok"] is False
        assert fiqa["license"] is None
        assert fiqa["license_status"] == "pending_review"

    def test_conflict_evidence_recorded(self) -> None:
        manifest = beir_fetch.load_manifest()
        fiqa = next(c for c in manifest["corpora"] if c["corpus_id"] == "fiqa")

        evidence = fiqa["evidence_conflict"]
        assert len(evidence) >= 4
        assert any("non-commercial" in item for item in evidence)
        assert any("cc-by-sa-4.0" in item for item in evidence)

    def test_fetch_refuses_pending_corpus(self, tmp_path: Path) -> None:
        manifest = beir_fetch.load_manifest()

        assert beir_fetch.fetch("fiqa", manifest, tmp_path / "fiqa") == 3
        assert not (tmp_path / "fiqa" / "corpus.jsonl").exists()
