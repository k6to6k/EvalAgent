"""classify_corpus .txt 支持与 limitations PII 误报登记 的回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.insurance_classifier import classify_corpus


def test_classify_corpus_includes_txt_files(tmp_path: Path) -> None:
    """healthcare 域入池实际场景：目录内 .txt 必须参与分类（2026-11-21 修复）。"""
    (tmp_path / "须知.md").write_text("# 须知\n\n正常条款正文，长度足够。", encoding="utf-8")
    (tmp_path / "须知.txt").write_text("# 须知\n\n正常条款正文，长度足够。", encoding="utf-8")
    results = classify_corpus(tmp_path)
    assert len(results) == 2
    assert {r.path.suffix for r in results} == {".md", ".txt"}
    assert all(r.category == "A" for r in results)


def test_classify_corpus_skips_non_corpus_files(tmp_path: Path) -> None:
    """registry/校验和等非语料文件不参与分类。"""
    (tmp_path / "正文.md").write_text("# 正文\n\n正常条款内容。", encoding="utf-8")
    (tmp_path / "source_registry.json").write_text("{}", encoding="utf-8")
    (tmp_path / "checksums.sha256").write_text("x", encoding="utf-8")
    results = classify_corpus(tmp_path)
    assert len(results) == 1
    assert results[0].path.suffix == ".md"


def test_report_limitations_register_pii_tab_false_positive(tmp_path: Path) -> None:
    """s1_report limitations 必须登记 PII tab 小数误报模式（郑松屹 B24 复核点名项）。"""
    from openkb_eval.datasets.builder.s1_corpus.cli import main

    repo = tmp_path / "repo"
    (repo / "configs").mkdir(parents=True)
    (repo / "data/corpus_pool/input").mkdir(parents=True)
    cfg = {
        "batch_id": "B-2026-11-30",
        "data_root": "run",
        "scenario_mix": {"same_domain": 1.0},
        "seed_quota": 1,
        "random_seed": 20261030,
        "chunk_tokens": 8,
        "overlap_tokens": 2,
        "min_quality": 0.1,
        "operator": "陈宇",
        "mode": "insurance_private",
    }
    import yaml

    from tests.helpers.synthetic_s1 import synthetic_document, write_jsonl_atomic  # noqa

    (repo / "configs/c.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    from openkb_eval.datasets.builder.io import write_jsonl_atomic as _wj

    doc = synthetic_document(
        1,
        scenario="same_domain",
        text="条款正文 " * 60,
        target_datasets=["QA-D1"],
    )
    _wj(repo / "data/corpus_pool/input/in.jsonl", [doc])
    code = main([
        "--repo-root", str(repo),
        "--config", "configs/c.yaml",
        "--input", "data/corpus_pool/input/in.jsonl",
        "--run", "B-2026-11-30",
    ])
    assert code == 0
    report = json.loads((repo / "run/corpus_pool/B-2026-11-30/s1_report.json").read_text(encoding="utf-8"))
    joined = "\n".join(report["limitations"])
    assert "tab" in joined and "误命中" in joined
