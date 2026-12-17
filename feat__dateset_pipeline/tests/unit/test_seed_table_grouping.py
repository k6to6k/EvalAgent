"""种子组包测试：同一文档的表格、正文与元数据必须进同一个 seed（祖堃 H02 复核③）。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import _build_chunks
from openkb_eval.datasets.builder.s1_corpus.sampling import select_seeds
from tests.helpers.synthetic_s1 import synthetic_document

NOW = datetime(2026, 11, 1, tzinfo=UTC)


def _config(root: Path) -> PipelineConfig:
    return PipelineConfig(
        batch_id="B-2026-11-06",
        data_root=root,
        scenario_mix={"cross_domain": 1.0},
        seed_quota=1,
        chunk_tokens=8,
        overlap_tokens=2,
        min_quality=0.1,
        operator="陈宇",
        mode="tatqa_public",
    )


def test_seed_includes_table_and_text_chunks(tmp_path: Path) -> None:
    """含表格的文档：seed 必须同时含表格 chunk 与独立正文 chunk（长正文不并入表格）。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    document.text = (
        "Context(paragraph order=2): Some concluding sentence.\n"
        "[TABLE_START]\n|  | 2019 | 2018 |\n| --- | --- | --- |\n| A | 1 | 2 |\n[TABLE_END]\n"
        + "ordinary words "
        * 60  # 长正文（>32 token），独立滑窗不并入表格
    )
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()

    chunks, _, _, _, _ = _build_chunks([document], _config(tmp_path), None)
    assert any("[TABLE_START]" in chunk.text for chunk in chunks), "应存在表格 chunk"
    assert any("[TABLE_START]" not in chunk.text for chunk in chunks), "长正文应独立成 chunk"

    seeds, shortfalls = select_seeds(chunks, 1, {"cross_domain": 1.0}, 7, NOW)
    assert shortfalls == {}
    assert len(seeds) == 1
    seed = seeds[0]
    assert len(seed.chunk_ids) == len(chunks), "同一文档的全部 chunk 都应进 seed"
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    assert any("[TABLE_START]" in by_id[cid].text for cid in seed.chunk_ids), "seed 必须含表格"


def test_short_table_context_is_merged_into_table(tmp_path: Path) -> None:
    """表格前后的短引导段/紧随段应并入表格块，不被质量门误杀（祖堃 SEED-000002）。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    document.text = (
        "Unit: million\n"
        "[TABLE_START]\n|  | 2019 | 2018 |\n| --- | --- | --- |\n| A | 1 | 2 |\n[TABLE_END]\n"
        "17. Income Taxes\nIncome before income taxes was as follows:"  # 短紧随段，应并入表格
    )
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()

    chunks, _, below, _, _ = _build_chunks([document], _config(tmp_path), None)
    assert below == 0, "短上下文不应被质量门丢弃"
    table_chunks = [c for c in chunks if "[TABLE_START]" in c.text]
    assert table_chunks, "应存在表格 chunk"
    assert any("Income Taxes" in c.text for c in table_chunks), "紧随短段应并入表格"


def test_notional_paragraph_not_duplicated(tmp_path: Path) -> None:
    """Context 取用的引导段不应在正文中重复出现（祖堃 SEED-000001）。"""
    from openkb_eval.datasets.builder.s1_corpus.tatqa_adapter import context_to_text

    context = {
        "table": {"uid": "u1", "table": [["", "2019"], ["A", "1"]]},
        "paragraphs": [
            {"uid": "p1", "order": 1, "text": "fair value presented on gross basis."},
            {"uid": "p2", "order": 2, "text": "notional amount was as follows:"},
        ],
        "questions": [],
    }
    text = context_to_text(context)
    assert text.count("notional amount") == 1, "引导段不应重复"
    assert "fair value presented" in text, "另一段正文应保留"


def test_seed_quality_is_min_of_doc_chunks(tmp_path: Path) -> None:
    """种子质量分取同文档各 chunk 的最低分，不因组包虚高。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    document.text = (
        "short\n[TABLE_START]\n| A | B |\n| --- | --- |\n| 1 | 2 |\n[TABLE_END]\n" + "word " * 20
    )
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()

    chunks, _, _, _, _ = _build_chunks([document], _config(tmp_path), None)
    seeds, _ = select_seeds(chunks, 1, {"cross_domain": 1.0}, 7, NOW)
    assert seeds[0].quality_score == min(chunk.quality_score for chunk in chunks)


def test_seed_orders_paragraphs_before_window_offsets(tmp_path: Path) -> None:
    """p1 前窗→p1 尾窗→p2，不能按 token_start 把 p2 插到 p1 中间。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    p1 = " ".join(f"p1w{index}" for index in range(12))
    p2 = "p2 complete"
    document.text = (
        "Unit: million\n"
        "[TABLE_START]\n| A | B |\n| --- | --- |\n| 1 | 2 |\n[TABLE_END]\n"
        f"[PARAGRAPH order=1]\n{p1}\n[/PARAGRAPH]\n"
        f"[PARAGRAPH order=2]\n{p2}\n[/PARAGRAPH]"
    )
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()
    chunks, _, _, _, _ = _build_chunks([document], _config(tmp_path), None)
    seeds, _ = select_seeds(chunks, 1, {"cross_domain": 1.0}, 7, NOW)
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    paragraph_orders = [
        int(by_id[cid].text.split("[PARAGRAPH order=", 1)[1].split("]", 1)[0])
        for cid in seeds[0].chunk_ids
        if "[PARAGRAPH order=" in by_id[cid].text
    ]

    assert paragraph_orders == sorted(paragraph_orders)
    assert paragraph_orders == [1, 1, 2]
    assert [
        by_id[cid].token_start
        for cid in seeds[0].chunk_ids
        if "[PARAGRAPH order=1]" in by_id[cid].text
    ] == [0, 6]


def test_seed_puts_table_chunk_after_body_paragraphs(tmp_path: Path) -> None:
    """表格 chunk 排在正文段之后（末尾），与祖堃修订样例一致。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    document.text = (
        "Unit: million\n"
        "[TABLE_START]\n| A | B |\n| --- | --- |\n| 1 | 2 |\n[TABLE_END]\n"
        "[PARAGRAPH order=1]\nfirst paragraph body words\n[/PARAGRAPH]\n"
        "[PARAGRAPH order=2]\nsecond paragraph body\n[/PARAGRAPH]"
    )
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()
    chunks, _, _, _, _ = _build_chunks([document], _config(tmp_path), None)
    seeds, _ = select_seeds(chunks, 1, {"cross_domain": 1.0}, 7, NOW)
    by_id = {chunk.chunk_id: chunk for chunk in chunks}

    table_positions = [
        index for index, cid in enumerate(seeds[0].chunk_ids) if "[TABLE_START]" in by_id[cid].text
    ]

    assert table_positions, "seed 应包含表格 chunk"
    assert table_positions[-1] == len(seeds[0].chunk_ids) - 1, "表格 chunk 应排在末尾"
    for cid in seeds[0].chunk_ids[: table_positions[0]]:
        assert "[TABLE_START]" not in by_id[cid].text


def test_official_short_paragraph_exception_does_not_hide_low_seed_score(tmp_path: Path) -> None:
    """官方短段可保留，但 seed 分仍如实取最低分，不伪称达到 min_quality。"""
    document = synthetic_document(1, target_datasets=["QA-D2"])
    document.scenario = "cross_domain"
    document.text = "[PARAGRAPH order=1]\nshort ����\n[/PARAGRAPH]"
    import hashlib

    document.provenance.content_sha256 = hashlib.sha256(document.text.encode()).hexdigest()
    config = _config(tmp_path).model_copy(update={"min_quality": 0.5})
    chunks, _, _, below_quality, _ = _build_chunks([document], config, None)

    assert below_quality == 0
    assert any(chunk.quality_score < config.min_quality for chunk in chunks)
    seeds, _ = select_seeds(chunks, 1, {"cross_domain": 1.0}, 7, NOW)
    assert seeds[0].quality_score < config.min_quality
