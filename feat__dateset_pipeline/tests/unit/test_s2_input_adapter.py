"""S1 → S2 输入适配测试。

测试样例为独立合成数据：字段结构镜像 feat/dateset_pipeline_S1 分支
data/corpus_pool/B-2026-10-29/ 的实际产物（seed_queue.jsonl / corpus.jsonl），
但不读取、不依赖该未提交工作目录；覆盖单 chunk、多 chunk、缺引用、重复 ID、
空正文、错误轨归属、来源缺失、未知 scenario 与批次汇总口径。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate import (
    InputErrorCode,
    S1BatchReader,
    SkipReason,
)

BATCH_ID = "B-TEST-S2"


def make_provenance(**overrides: object) -> dict[str, object]:
    prov: dict[str, object] = {
        "kind": "authorized_snapshot",
        "source_url": "synthetic://authorized/1",
        "license": "INTERNAL",
        "license_verified": True,
        "snapshot_at": "2026-10-26T00:00:00Z",
        "authorization_ref": "SYNTHETIC-DEMO-ONLY",
        "classification": "synthetic",
        "content_sha256": "a" * 64,
    }
    prov.update(overrides)
    return prov


def make_chunk(
    chunk_id: str,
    doc_id: str | None = None,
    text: str = "synthetic policy about annual leave and attendance rules",
    track: str = "PRIVATE",
    scenario: str = "same_domain",
    provenance: dict[str, object] | None = None,
    target_datasets: list[str] | None = None,
) -> dict[str, object]:
    return {
        "chunk_id": chunk_id,
        "doc_id": doc_id or chunk_id.split("#")[0],
        "text": text,
        "domain": "synthetic",
        "lang": "en",
        "track": track,
        "scenario": scenario,
        "target_datasets": target_datasets or ["QA-D1"],
        "entity_list": ["rule"],
        "quality_score": 1.0,
        "quality_rule_score": 1.0,
        "quality_model_score": None,
        "token_start": 0,
        "token_end": 32,
        "token_len": 32,
        "content_sha256": "b" * 64,
        "text_sha256": "c" * 64,
        "provenance": provenance if provenance is not None else make_provenance(),
    }


def make_seed(
    seed_id: str,
    chunk_ids: list[str],
    track: str = "PRIVATE",
    target_datasets: list[str] | None = None,
    scenario: str = "same_domain",
) -> dict[str, object]:
    return {
        "seed_id": seed_id,
        "chunk_ids": chunk_ids,
        "domain": "synthetic",
        "track": track,
        "target_datasets": target_datasets or ["QA-D1"],
        "scenario": scenario,
        "quality_score": 1.0,
        "sampled_at": "2026-10-27T09:17:47.055231Z",
    }


_DEFAULT_REPORT = object()  # 哨兵：缺省写最小 s1_report（batch_id 取自报告，需求 86095）


def write_batch(
    tmp_path: Path,
    seeds: list[dict[str, object] | str],
    chunks: list[dict[str, object]],
    *,
    report: dict[str, object] | None | object = _DEFAULT_REPORT,
) -> Path:
    """写测试批次目录；缺省附带最小 s1_report.json（batch_id=BATCH_ID）。

    report=None 表示不写 s1_report（构造"报告缺失"场景）；
    传 dict 则按传入内容写（可自定义 batch_id/mode）。
    """
    batch_dir = tmp_path / BATCH_ID
    batch_dir.mkdir(parents=True, exist_ok=True)
    with (batch_dir / "seed_queue.jsonl").open("w", encoding="utf-8") as handle:
        for seed in seeds:
            line = seed if isinstance(seed, str) else json.dumps(seed, ensure_ascii=False)
            handle.write(line + "\n")
    with (batch_dir / "corpus.jsonl").open("w", encoding="utf-8") as handle:
        for chunk in chunks:
            handle.write(json.dumps(chunk, ensure_ascii=False) + "\n")
    if report is None:
        return batch_dir
    payload = (
        report
        if isinstance(report, dict)
        else {"schema_version": "1.0", "batch_id": BATCH_ID, "mode": "synthetic_local"}
    )
    (batch_dir / "s1_report.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return batch_dir


def check(
    tmp_path: Path,
    seeds: list[dict[str, object] | str],
    chunks: list[dict[str, object]],
    max_seeds: int = 10,
) -> object:
    batch_dir = write_batch(tmp_path, seeds, chunks)
    reader = S1BatchReader(
        batch_dir=batch_dir,
        dataset_id="QA-D1",
        max_seeds=max_seeds,
        checked_at=datetime(2026, 10, 29, 0, 0, 0),
    )
    return reader.check()


def codes_of(outcome: object, status: str = "error") -> list[str]:
    return [r.code for r in outcome.records if r.status == status and r.code]


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_single_chunk_seed_passes(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert outcome.summary.scanned == 1
    assert outcome.summary.valid == 1
    assert outcome.summary.selected == 1
    assert outcome.summary.complete is True
    assert outcome.summary.error == 0
    ctx = outcome.selected[0]
    assert ctx.seed.seed_id == "SEED-000001"
    assert ctx.doc_ids == ["doc-a"]
    assert ctx.chunks[0].doc_id == "doc-a"
    assert ctx.chunks[0].provenance.license == "INTERNAL"
    assert any(r.status == "ok" for r in outcome.records)


def test_multi_chunk_seed_preserves_order_no_auto_multihop(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-b#c2", "doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a"), make_chunk("doc-b#c2", "doc-b")],
    )
    ctx = outcome.selected[0]
    assert [c.chunk_id for c in ctx.chunks] == ["doc-b#c2", "doc-a#c1"]  # 输入顺序保留
    assert ctx.doc_ids == ["doc-b", "doc-a"]
    # 多 chunk 不自动判多跳：scenario 原样保留，不产生 hop 类字段
    assert ctx.seed.scenario == "same_domain"
    assert not hasattr(ctx, "hop_count")
    # 不把全部输入文档自动写入 gold：本模块只提供证据池，gold 由生成阶段决定
    assert ctx.evidence_doc_ids == frozenset({"doc-a", "doc-b"})
    assert set(ctx.doc_texts) == {"doc-a", "doc-b"}


# ---------------------------------------------------------------------------
# 数据错误
# ---------------------------------------------------------------------------


def test_missing_chunk_ref(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c9"])],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert InputErrorCode.MISSING_CHUNK_REF.value in codes_of(outcome)
    assert outcome.summary.valid == 0
    assert outcome.summary.complete is False


def test_duplicate_seed_id(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"]), make_seed("SEED-000001", ["doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert InputErrorCode.DUPLICATE_SEED_ID.value in codes_of(outcome)
    assert outcome.summary.valid == 1  # 首个正常
    assert outcome.summary.error == 1


def test_duplicate_chunk_ref_within_seed(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1", "doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert InputErrorCode.DUPLICATE_CHUNK_REF.value in codes_of(outcome)


def test_empty_text(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a", text="   ")],
    )
    assert InputErrorCode.EMPTY_TEXT.value in codes_of(outcome)


def test_public_track_seed_targeting_private_dataset(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"], track="PUBLIC")],
        chunks=[make_chunk("doc-a#c1", "doc-a", track="PUBLIC", target_datasets=["QA-D2"])],
    )
    assert InputErrorCode.TRACK_CONFLICT.value in codes_of(outcome)


def test_seed_chunk_track_mismatch(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"], track="PRIVATE")],
        chunks=[make_chunk("doc-a#c1", "doc-a", track="PUBLIC", target_datasets=["QA-D2"])],
    )
    assert InputErrorCode.TRACK_CONFLICT.value in codes_of(outcome)


def test_missing_provenance(tmp_path: Path) -> None:
    prov = make_provenance(license="   ")  # 来源缺失：不得补造
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a", provenance=prov)],
    )
    assert InputErrorCode.MISSING_PROVENANCE.value in codes_of(outcome)


def test_unknown_scenario_errors(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"], scenario="novel_scenario")],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert InputErrorCode.SCENARIO_UNKNOWN.value in codes_of(outcome)


def test_json_parse_error_keeps_file_and_line(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=["{not-valid-json"],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    record = next(r for r in outcome.records if r.status == "error")
    assert record.seed_id is None  # 无法解析 seed_id：保留文件名与行号
    assert record.source_file.endswith("seed_queue.jsonl")
    assert record.line_no == 1
    assert InputErrorCode.JSON_PARSE.value in codes_of(outcome)


def test_corpus_duplicate_chunk_id(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"])],
        chunks=[make_chunk("doc-a#c1", "doc-a"), make_chunk("doc-a#c1", "doc-a")],
    )
    codes = codes_of(outcome)
    assert InputErrorCode.CORPUS_DUPLICATE_CHUNK_ID.value in codes
    assert InputErrorCode.MISSING_CHUNK_REF.value in codes  # 引用歧义的种子不得进入生成
    assert outcome.summary.complete is False


# ---------------------------------------------------------------------------
# 跳过（合法但不适用）与配额
# ---------------------------------------------------------------------------


def test_inapplicable_target_recorded_as_skip(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[make_seed("SEED-000001", ["doc-a#c1"], target_datasets=["QA-D2"])],
        chunks=[make_chunk("doc-a#c1", "doc-a", track="PUBLIC", target_datasets=["QA-D2"])],
    )
    assert outcome.summary.skipped == 1
    assert outcome.summary.error == 0
    assert outcome.summary.valid == 0
    assert outcome.summary.complete is True  # 跳过不是数据错误
    record = next(r for r in outcome.records if r.status == "skip")
    assert record.code == SkipReason.INAPPLICABLE_TARGET.value


def test_max_seeds_limits_selected_not_valid(tmp_path: Path) -> None:
    seeds = [make_seed(f"SEED-{i:06d}", [f"doc-{i}#c1"]) for i in range(1, 4)]
    chunks = [make_chunk(f"doc-{i}#c1", f"doc-{i}") for i in range(1, 4)]
    outcome = check(tmp_path, seeds=seeds, chunks=chunks, max_seeds=2)
    assert outcome.summary.valid == 3
    assert outcome.summary.selected == 2  # max_seeds 是输入规模上限，不是产出配额
    assert len(outcome.selected) == 2
    assert [ctx.seed.seed_id for ctx in outcome.selected] == ["SEED-000001", "SEED-000002"]
    assert outcome.summary.quota["status"] == "not_configured"
    assert outcome.summary.quota["configured"] is False


def test_only_passed_inputs_forwarded(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[
            make_seed("SEED-000001", ["doc-a#c1"]),
            make_seed("SEED-000002", ["doc-z#c1"]),
        ],  # 缺引用
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    assert [ctx.seed.seed_id for ctx in outcome.selected] == ["SEED-000001"]
    assert outcome.summary.applicable == 2
    assert outcome.summary.error == 1
    assert outcome.summary.complete is False


def test_summary_counts_semantics(tmp_path: Path) -> None:
    outcome = check(
        tmp_path,
        seeds=[
            make_seed("SEED-000001", ["doc-a#c1"]),  # ok
            make_seed("SEED-000001", ["doc-a#c1"]),  # 重复 seed_id
            make_seed("SEED-000003", ["doc-b#c1"]),  # 缺引用
            make_seed("SEED-000004", ["doc-a#c1"], target_datasets=["QA-D2"]),  # 跳过
        ],
        chunks=[make_chunk("doc-a#c1", "doc-a")],
    )
    s = outcome.summary
    assert s.scanned == 4
    assert s.applicable == 3  # 目标含 QA-D1 且可解析（含出错者），不含跳过
    assert s.skipped == 1
    assert s.error == 2
    assert s.valid == 1
    assert s.selected == 1
    assert s.error_code_counts == {"DUPLICATE_SEED_ID": 1, "MISSING_CHUNK_REF": 1}
    assert s.skip_reason_counts == {"INAPPLICABLE_TARGET": 1}
    assert s.complete is False
