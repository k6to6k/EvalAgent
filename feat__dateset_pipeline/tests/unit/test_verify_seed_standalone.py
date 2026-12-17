"""离线校验器测试：导入 verify_seed_standalone，不依赖 openkb_eval 包。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_TEST_FILE = Path(__file__).resolve()
_LOCAL_SCRIPT = _TEST_FILE.with_name("verify_seed_standalone.py")
_REPO_SCRIPT = (
    _TEST_FILE.parents[2] / "src/openkb_eval/datasets/builder/s1_corpus/verify_seed_standalone.py"
)
_SCRIPT = _LOCAL_SCRIPT if _LOCAL_SCRIPT.is_file() else _REPO_SCRIPT
_SPEC = importlib.util.spec_from_file_location("s1_verify_seed_standalone_current", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_standalone = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _standalone
_SPEC.loader.exec_module(_standalone)
verify_batch = _standalone.verify_batch
format_issues = _standalone.format_issues
assert Path(_standalone.__file__).resolve() == _SCRIPT.resolve()


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")


def _write_batch(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    provenance = {"classification": "public", "kind": "tatqa_native"}
    _write_jsonl(
        root / "corpus.jsonl",
        [
            {
                "chunk_id": "d1#c1",
                "doc_id": "d1",
                "text": "ordinary text",
                "provenance": provenance,
            },
            {
                "chunk_id": "d1#c2",
                "doc_id": "d1",
                "text": "[TABLE_START]\n| A |\n[TABLE_END]",
                "provenance": provenance,
            },
        ],
    )
    _write_jsonl(
        root / "seed_queue.jsonl", [{"seed_id": "SEED-1", "chunk_ids": ["d1#c1", "d1#c2"]}]
    )
    _write_jsonl(
        root / "dedup_map.jsonl",
        [
            {
                "doc_id": "d2",
                "chunk_ref": "d2#w0-2",
                "kept_doc_id": "d1",
                "kept_chunk_id": "d1#c1",
                "reason": "exact_duplicate",
            }
        ],
    )
    (root / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 1}}), encoding="utf-8"
    )


def test_valid_batch_passes_with_limited_scope(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    assert verify_batch(tmp_path) == []
    assert "不替代正文与人工复核" in format_issues([])


def test_missing_files_fail_instead_of_false_pass(tmp_path: Path) -> None:
    assert sum(issue.issue_type == "missing_input" for issue in verify_batch(tmp_path)) == 2


def test_empty_and_invalid_inputs_fail(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "seed_queue.jsonl").write_text("", encoding="utf-8")
    assert any(issue.issue_type == "empty_input" for issue in verify_batch(tmp_path))
    (tmp_path / "corpus.jsonl").write_text("{bad json}", encoding="utf-8")
    assert any(issue.issue_type == "invalid_json" for issue in verify_batch(tmp_path))


def test_real_markdown_exclusion_is_detected(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | tatqa-abc-123 |\n| 排除决定 | **不放行** |\n", encoding="utf-8"
    )
    corpus = [json.loads(line) for line in (tmp_path / "corpus.jsonl").read_text().splitlines()]
    for chunk in corpus:
        chunk["doc_id"] = "tatqa-abc-123"
    _write_jsonl(tmp_path / "corpus.jsonl", corpus)
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))


def test_table_must_belong_to_same_document(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    _write_jsonl(tmp_path / "seed_queue.jsonl", [{"seed_id": "SEED-1", "chunk_ids": ["d1#c1"]}])
    assert any(issue.issue_type == "table_not_in_seed" for issue in verify_batch(tmp_path))


def test_dedup_old_format_and_missing_target_fail(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    _write_jsonl(
        tmp_path / "dedup_map.jsonl",
        [
            {
                "doc_id": "d2",
                "chunk_ref": "d2#w0-2",
                "duplicate_of": "unknown",
                "reason": "exact_duplicate",
            }
        ],
    )
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "dedup_schema_invalid" for issue in issues)
    assert any(issue.issue_type == "dedup_target_missing" for issue in issues)


def test_dedup_count_must_match_report(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert any(issue.issue_type == "dedup_count_mismatch" for issue in verify_batch(tmp_path))


def test_multiple_exclusion_records_do_not_cross_bind(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | tatqa-other-123 |\n| doc_id | tatqa-abc-123 |\n| 排除决定 | 不放行 |\n",
        encoding="utf-8",
    )
    corpus = [json.loads(line) for line in (tmp_path / "corpus.jsonl").read_text().splitlines()]
    for chunk in corpus:
        chunk["doc_id"] = "tatqa-other-123"
    _write_jsonl(tmp_path / "corpus.jsonl", corpus)
    assert not any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))
    for chunk in corpus:
        chunk["doc_id"] = "tatqa-abc-123"
    _write_jsonl(tmp_path / "corpus.jsonl", corpus)
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))


def test_non_doc_id_excluded_text_fails_closed(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| 排除决定 | stage=excluded |\n", encoding="utf-8"
    )
    assert any(issue.issue_type == "exclusion_unresolved" for issue in verify_batch(tmp_path))


def test_missing_dedup_map_fails_closed(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "dedup_map.jsonl").unlink()
    assert any(issue.issue_type == "missing_dedup_map" for issue in verify_batch(tmp_path))


def test_missing_dedup_map_and_report_both_fail(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    (tmp_path / "dedup_map.jsonl").unlink()
    (tmp_path / "s1_report.json").unlink()
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "missing_dedup_map" for issue in issues)
    assert any(issue.issue_type == "missing_report" for issue in issues)


def test_empty_dedup_map_with_zero_report_count_is_allowed(tmp_path: Path) -> None:
    _write_batch(tmp_path)
    _write_jsonl(tmp_path / "dedup_map.jsonl", [])
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert verify_batch(tmp_path) == []
