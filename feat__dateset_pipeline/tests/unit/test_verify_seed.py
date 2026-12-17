"""verify_seed 单测：限定初筛与失败即拒收，不把 PASS 当人工放行。"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.verify_seed import format_issues, verify_batch


def _write_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")


def _write_batch(
    tmp_path: Path,
    *,
    with_table: bool,
    include_table_in_seed: bool,
    kind: str = "finqa_native",
    classification: str = "public",
) -> None:
    corpus = [
        {
            "chunk_id": "d1#c1",
            "doc_id": "d1",
            "text": "ordinary text",
            "token_start": 0,
            "token_end": 10,
            "domain": "d",
            "lang": "en",
            "track": "PUBLIC",
            "scenario": "cross_domain",
            "target_datasets": ["QA-D2"],
            "entity_list": [],
            "quality_score": 1.0,
            "quality_rule_score": 1.0,
            "token_len": 10,
            "content_sha256": "0" * 64,
            "text_sha256": "0" * 64,
            "provenance": {
                "kind": kind,
                "source_url": "u",
                "license": "MIT",
                "license_verified": True,
                "snapshot_at": "2026-01-01T00:00:00Z",
                "authorization_ref": "a",
                "classification": classification,
                "content_sha256": "0" * 64,
            },
        }
    ]
    if with_table:
        corpus.append(
            {
                **corpus[0],
                "chunk_id": "d1#c2",
                "text": "[TABLE_START]\n| A | B |\n[TABLE_END]",
                "token_start": 10,
                "token_end": 20,
            }
        )
    _write_jsonl(tmp_path / "corpus.jsonl", corpus)
    seed_ids = ["d1#c1"] + (["d1#c2"] if include_table_in_seed else [])
    seed = {
        "seed_id": "SEED-000001",
        "chunk_ids": seed_ids,
        "domain": "d",
        "track": "PUBLIC",
        "target_datasets": ["QA-D2"],
        "scenario": "cross_domain",
        "quality_score": 1.0,
        "sampled_at": "2026-01-01T00:00:00Z",
    }
    _write_jsonl(tmp_path / "seed_queue.jsonl", [seed])


def _replace_excluded_doc(tmp_path: Path, doc_id: str) -> None:
    corpus = [json.loads(line) for line in (tmp_path / "corpus.jsonl").read_text().splitlines()]
    corpus[0]["doc_id"] = doc_id
    corpus[0]["chunk_id"] = f"{doc_id}#c1"
    _write_jsonl(tmp_path / "corpus.jsonl", corpus)
    seed = json.loads((tmp_path / "seed_queue.jsonl").read_text())
    seed["chunk_ids"] = [f"{doc_id}#c1"]
    _write_jsonl(tmp_path / "seed_queue.jsonl", [seed])


def test_pass_when_table_in_seed(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=True, include_table_in_seed=True)
    _write_jsonl(tmp_path / "dedup_map.jsonl", [])
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert verify_batch(tmp_path) == []


def test_fail_when_table_not_in_seed(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=True, include_table_in_seed=False)
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "table_not_in_seed" for issue in issues)


def test_fail_on_missing_chunk(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    seed = json.loads((tmp_path / "seed_queue.jsonl").read_text())
    seed["chunk_ids"] = ["d1#c1", "d1#c999"]
    _write_jsonl(tmp_path / "seed_queue.jsonl", [seed])
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "missing_chunk" for issue in issues)


def test_fail_on_source_mislabeled(tmp_path: Path) -> None:
    _write_batch(
        tmp_path,
        with_table=False,
        include_table_in_seed=False,
        kind="beir",
        classification="synthetic",
    )
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "source_mislabeled" for issue in issues)


def test_excluded_doc_detected_in_real_markdown_layout(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | finqa-ADI-2009-page_49.pdf-1 |\n| 排除决定 | **不放行**，不进入后续 S2 |\n",
        encoding="utf-8",
    )
    _replace_excluded_doc(tmp_path, "finqa-ADI-2009-page_49.pdf-1")
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in issues)


def test_exclusion_parser_is_not_limited_to_finqa(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | tatqa-abc-123 |\n| 排除决定 | 标记为 excluded |\n",
        encoding="utf-8",
    )
    _replace_excluded_doc(tmp_path, "tatqa-abc-123")
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))


def test_unresolved_exclusion_fails_closed(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text("排除决定：不放行", encoding="utf-8")
    assert any(issue.issue_type == "exclusion_unresolved" for issue in verify_batch(tmp_path))


def test_missing_files_fail_instead_of_false_pass(tmp_path: Path) -> None:
    issues = verify_batch(tmp_path)
    assert sum(issue.issue_type == "missing_input" for issue in issues) == 2


def test_empty_seed_file_fails(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "seed_queue.jsonl").write_text("", encoding="utf-8")
    assert any(issue.issue_type == "empty_input" for issue in verify_batch(tmp_path))


def test_invalid_json_fails(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "corpus.jsonl").write_text("{bad json}\n", encoding="utf-8")
    assert any(issue.issue_type == "invalid_json" for issue in verify_batch(tmp_path))


def test_dedup_target_must_resolve_to_actual_corpus_chunk(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    _write_jsonl(
        tmp_path / "dedup_map.jsonl",
        [
            {
                "doc_id": "d2",
                "chunk_ref": "d2#w0-10",
                "kept_doc_id": "d1",
                "kept_chunk_id": "d1#c999",
                "reason": "exact_duplicate",
            }
        ],
    )
    assert any(issue.issue_type == "dedup_target_missing" for issue in verify_batch(tmp_path))


def test_old_unknown_dedup_format_fails(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    _write_jsonl(
        tmp_path / "dedup_map.jsonl",
        [
            {
                "doc_id": "d2",
                "chunk_ref": "d2#w0-10",
                "duplicate_of": "unknown",
                "reason": "exact_duplicate",
            }
        ],
    )
    assert any(issue.issue_type == "dedup_schema_invalid" for issue in verify_batch(tmp_path))


def test_format_pass_states_limited_scope() -> None:
    assert format_issues([]).startswith("PASS：限定自动初筛通过")
    assert "不替代正文与人工复核" in format_issues([])


def test_multiple_exclusion_records_bind_decision_to_correct_doc(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | tatqa-other-123 |\n"
        "| 排除原因 | 其他记录说明 |\n"
        "| doc_id | tatqa-abc-123 |\n"
        "| 排除决定 | **不放行** |\n",
        encoding="utf-8",
    )
    _replace_excluded_doc(tmp_path, "tatqa-other-123")
    assert not any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))
    _replace_excluded_doc(tmp_path, "tatqa-abc-123")
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))


def test_horizontal_exclusion_row_is_supported(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| doc_id | 排除决定 |\n| --- | --- |\n| tatqa-abc-123 | excluded |\n",
        encoding="utf-8",
    )
    _replace_excluded_doc(tmp_path, "tatqa-abc-123")
    assert any(issue.issue_type == "excluded_doc_in_seed" for issue in verify_batch(tmp_path))


def test_unrelated_identifier_in_decision_text_is_not_a_doc_id(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "EXCLUSION_AND_DEDUP.md").write_text(
        "| 排除决定 | stage=excluded |\n", encoding="utf-8"
    )
    assert any(issue.issue_type == "exclusion_unresolved" for issue in verify_batch(tmp_path))


def test_report_dedup_count_must_match(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    _write_jsonl(
        tmp_path / "dedup_map.jsonl",
        [
            {
                "doc_id": "d2",
                "chunk_ref": "d2#w0-10",
                "kept_doc_id": "d1",
                "kept_chunk_id": "d1#c1",
                "reason": "exact_duplicate",
            }
        ],
    )
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert any(issue.issue_type == "dedup_count_mismatch" for issue in verify_batch(tmp_path))


def test_missing_dedup_map_fails_closed(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert any(issue.issue_type == "missing_dedup_map" for issue in verify_batch(tmp_path))


def test_missing_dedup_map_and_report_both_fail(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    issues = verify_batch(tmp_path)
    assert any(issue.issue_type == "missing_dedup_map" for issue in issues)
    assert any(issue.issue_type == "missing_report" for issue in issues)


def test_empty_dedup_map_with_zero_report_count_is_allowed(tmp_path: Path) -> None:
    _write_batch(tmp_path, with_table=False, include_table_in_seed=False)
    _write_jsonl(tmp_path / "dedup_map.jsonl", [])
    (tmp_path / "s1_report.json").write_text(
        json.dumps({"counts": {"duplicate_chunks": 0}}), encoding="utf-8"
    )
    assert verify_batch(tmp_path) == []
