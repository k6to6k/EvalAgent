"""保险语料分类器测试。"""

from __future__ import annotations

from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.insurance_classifier import (
    classify_corpus,
)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_clean_markdown_is_class_a(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "产品卡片/产品A.md",
        "# 产品A\n\n正文内容\n\n| 列1 | 列2 |\n| --- | --- |\n| 1 | 2 |",
    )
    results = classify_corpus(tmp_path)
    assert len(results) == 1
    assert results[0].category == "A"
    assert results[0].issues == []


def test_file_with_phone_is_class_c(tmp_path: Path) -> None:
    _write(tmp_path, "投保单.md", "联系电话：13812345678")
    results = classify_corpus(tmp_path)
    assert results[0].category == "C"
    assert results[0].sensitive_hits.get("phone") == 1


def test_file_with_id_card_is_class_c(tmp_path: Path) -> None:
    _write(tmp_path, "投保单.md", "身份证：320705198705082044")
    results = classify_corpus(tmp_path)
    assert results[0].category == "C"
    assert results[0].sensitive_hits.get("id_card") == 1


def test_file_with_nan_is_class_b(tmp_path: Path) -> None:
    _write(tmp_path, "表格.md", "| 列1 | 列2 |\n| --- | --- |\n| NaN | 2 |")
    results = classify_corpus(tmp_path)
    assert results[0].category == "B"
    assert "含NaN" in results[0].issues


def test_table_structure_mismatch_is_class_b(tmp_path: Path) -> None:
    _write(tmp_path, "表格.md", "| 列1 | 列2 | 列3 |\n| --- | --- |\n| 1 | 2 |")
    results = classify_corpus(tmp_path)
    assert results[0].category == "B"
    assert "表格结构异常" in results[0].issues


def test_class_c_overrides_class_b(tmp_path: Path) -> None:
    _write(tmp_path, "混合.md", "手机：13812345678\n| 列1 | 列2 |\n| NaN | 2 |")
    results = classify_corpus(tmp_path)
    assert results[0].category == "C"
