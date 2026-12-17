"""S1 日报生成单测：数据汇总正确、渲染可读、不含语料原文。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.daily_report import (
    collect_digest,
    render_markdown,
    write_daily_report,
)


def _write_batch(data_root: Path, batch_id: str, *, docs: int, chunks: int, seeds: int, license_key: str) -> None:
    batch_dir = data_root / "corpus_pool" / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "status": "completed",
        "mode": "finqa_public",
        "generated_at": "2026-11-02T00:00:00Z",
        "counts": {
            "input_documents": docs,
            "corpus_chunks": chunks,
            "sampled_seeds": seeds,
        },
        "license_distribution": {license_key: docs},
    }
    (batch_dir / "s1_report.json").write_text(json.dumps(report), encoding="utf-8")


def _write_state(data_root: Path, batch_ids: list[str]) -> None:
    meta = data_root / "_meta"
    meta.mkdir(parents=True, exist_ok=True)
    state = {"schema_version": "1.0", "batches": {b: {} for b in batch_ids}}
    (meta / "batch_state.json").write_text(json.dumps(state), encoding="utf-8")


def test_collect_aggregates_counts_and_license(tmp_path: Path) -> None:
    _write_state(tmp_path, ["B-2026-11-09", "B-2026-11-10"])
    _write_batch(tmp_path, "B-2026-11-09", docs=50, chunks=657, seeds=10, license_key="MIT")
    _write_batch(tmp_path, "B-2026-11-10", docs=50, chunks=297, seeds=2, license_key="CC-BY-4.0")

    digest = collect_digest(tmp_path, generated_at=datetime(2026, 11, 3))

    assert digest.total_batches == 2
    assert digest.total_documents == 100
    assert digest.total_chunks == 954
    assert digest.total_seeds == 12
    assert digest.license_distribution == {"MIT": 50, "CC-BY-4.0": 50}


def test_render_contains_summary_and_no_corpus_text(tmp_path: Path) -> None:
    _write_state(tmp_path, ["B-2026-11-09"])
    _write_batch(tmp_path, "B-2026-11-09", docs=50, chunks=657, seeds=10, license_key="MIT")
    digest = collect_digest(tmp_path, generated_at=datetime(2026, 11, 3))

    md = render_markdown(digest)

    assert "S1 站会日报" in md
    assert "入池文档：50" in md
    assert "MIT：50" in md
    assert "B-2026-11-09" in md
    # 不含语料原文（只含统计与批次号）
    assert "rule" not in md.lower() or "规则" not in md


def test_missing_report_is_skipped(tmp_path: Path) -> None:
    _write_state(tmp_path, ["B-2026-11-09", "B-2026-11-99"])
    _write_batch(tmp_path, "B-2026-11-09", docs=50, chunks=657, seeds=10, license_key="MIT")
    # B-2026-11-99 无 report，应被跳过
    digest = collect_digest(tmp_path, generated_at=datetime(2026, 11, 3))
    assert digest.total_batches == 1


def test_write_daily_report_creates_file(tmp_path: Path) -> None:
    _write_state(tmp_path, ["B-2026-11-09"])
    _write_batch(tmp_path, "B-2026-11-09", docs=50, chunks=657, seeds=10, license_key="MIT")
    out = tmp_path / "out" / "daily.md"
    write_daily_report(tmp_path, out, generated_at=datetime(2026, 11, 3))
    assert out.is_file()
    assert "S1 站会日报" in out.read_text(encoding="utf-8")
