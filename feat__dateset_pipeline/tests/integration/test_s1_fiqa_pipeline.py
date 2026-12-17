"""FiQA 小 fixture 的 S1 端到端集成验证；不访问网络或真实语料本体。"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from openkb_eval.datasets.builder.io import read_json, read_jsonl


def _prepare_repo(repo: Path) -> None:
    source_root = Path(__file__).resolve().parents[2]
    repo.mkdir()
    shutil.copytree(source_root / "configs", repo / "configs")
    shutil.copy(source_root / "Makefile", repo / "Makefile")
    for name in ("scenario_mix.yaml", "fiqa_s1.yaml"):
        config_path = repo / "configs" / name
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["data_root"] = str(repo / "data")
        config_path.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )


def _write_fiqa_fixture(repo: Path, count: int = 12) -> Path:
    corpus_dir = repo / "benchmarks" / "fiqa" / "fiqa"
    corpus_dir.mkdir(parents=True)
    rows = [
        {
            "_id": str(index),
            "title": f"finance topic {index}",
            "text": f"financial discussion {index} " + "token " * 90,
        }
        for index in range(count)
    ]
    payload = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
    (corpus_dir / "corpus.jsonl").write_bytes(payload)
    manifest = {
        "corpus_id": "fiqa",
        "license": "CC-BY-4.0",
        "downloaded_at": "2026-10-28T00:00:00+00:00",
        "files": [
            {
                "path": "fiqa/corpus.jsonl",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "bytes": len(payload),
            }
        ],
    }
    (repo / "benchmarks" / "fiqa.sha256.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    registry = {
        "corpora": [
            {
                "corpus_id": "fiqa",
                "license": "CC-BY-4.0",
                "commercial_ok": True,
                "license_status": "verified",
            }
        ]
    }
    (repo / "benchmarks" / "manifest.json").write_text(json.dumps(registry), encoding="utf-8")
    return corpus_dir


def test_fiqa_to_s1_produces_four_public_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(repo)
    corpus_dir = _write_fiqa_fixture(repo)
    input_path = repo / "data/corpus_pool/input/fiqa_s1_10.jsonl"

    convert = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.beir",
            "--corpus-dir",
            str(corpus_dir),
            "--dest",
            str(input_path),
            "--limit",
            "10",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert convert.returncode == 0, convert.stderr

    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.cli",
            "--repo-root",
            str(repo),
            "--config",
            "configs/fiqa_s1.yaml",
            "--input",
            "data/corpus_pool/input/fiqa_s1_10.jsonl",
            "--run",
            "B-2026-10-30",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr

    batch = repo / "data/corpus_pool/B-2026-10-30"
    for name in ("corpus.jsonl", "seed_queue.jsonl", "s1_report.json", "pii_mask_log.jsonl", "dedup_map.jsonl"):
        assert (batch / name).is_file(), name

    corpus = read_jsonl(batch / "corpus.jsonl")
    seeds = read_jsonl(batch / "seed_queue.jsonl")
    report = read_json(batch / "s1_report.json")

    assert len(seeds) == 10
    assert all(row["track"] == "PUBLIC" for row in corpus)
    assert all(row["target_datasets"] == ["QA-D2"] for row in corpus)
    assert all(row["provenance"]["kind"] == "beir" for row in corpus)
    assert all(row["provenance"]["license"] == "CC-BY-4.0" for row in corpus)
    assert report["license_distribution"] == {"CC-BY-4.0": 10}
    assert report["target_scenario_mix"] == {"cross_domain": 1.0}
    assert report["counts"]["input_documents"] == 10

    corpus_ids = {row["chunk_id"] for row in corpus}
    for seed in seeds:
        assert set(seed["chunk_ids"]) <= corpus_ids
        assert seed["track"] == "PUBLIC"


def test_fiqa_pipeline_rejects_tampered_corpus(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _prepare_repo(repo)
    corpus_dir = _write_fiqa_fixture(repo)
    (corpus_dir / "corpus.jsonl").write_text('{"_id":"1","text":"tampered"}\n', encoding="utf-8")

    convert = subprocess.run(
        [
            sys.executable,
            "-m",
            "openkb_eval.datasets.builder.s1_corpus.beir",
            "--corpus-dir",
            str(corpus_dir),
            "--dest",
            str(repo / "data/corpus_pool/input/fiqa_s1_10.jsonl"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert convert.returncode == 2
    assert "完整性校验失败" in convert.stderr
    assert not (repo / "data/_meta/batch_state.json").exists()
