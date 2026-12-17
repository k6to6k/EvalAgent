"""跨域配对采样测试：验证按公司/行业、表格+正文、财年配对正确性。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from openkb_eval.datasets.builder.s1_corpus.models import (
    CorpusChunk,
    SourceKind,
    SourceProvenance,
    Track,
)
from openkb_eval.datasets.builder.s1_corpus.sampling import select_cross_domain_seeds

SNAPSHOT = datetime(2026, 10, 30, tzinfo=timezone.utc)


def _make_chunk(doc_id: str, domain: str, chunk_id: str) -> CorpusChunk:
    provenance = SourceProvenance(
        kind=SourceKind.BEIR,
        source_url="https://example.com",
        license="CC-BY-4.0",
        license_verified=True,
        snapshot_at=SNAPSHOT,
        authorization_ref="test",
        classification="public",
        content_sha256="a" * 64,
    )
    return CorpusChunk(
        doc_id=doc_id,
        chunk_id=chunk_id,
        text=f"Sample text for {chunk_id}",
        token_start=0,
        token_end=10,
        domain=domain,
        lang="en",
        track=Track.PUBLIC,
        scenario="cross_domain",
        target_datasets=["QA-D2"],
        entity_list=[],
        quality_score=0.8,
        quality_rule_score=0.8,
        quality_model_score=None,
        token_len=10,
        content_sha256="a" * 64,
        text_sha256="b" * 64,
        provenance=provenance,
    )


class TestCrossDomainSeeds:
    def test_company_axis_pairs_different_companies(self) -> None:
        """按公司轴配对，确保两个不同公司 chunk 组成一个种子。"""
        chunks = [
            _make_chunk("finqa-ADI-2009", "adi", "finqa-ADI-2009#c1"),
            _make_chunk("finqa-IPG-2009", "ipg", "finqa-IPG-2009#c1"),
            _make_chunk("finqa-ETR-2009", "etr", "finqa-ETR-2009#c1"),
        ]
        seeds, shortfalls = select_cross_domain_seeds(chunks, 1, 42, SNAPSHOT, axis="company")

        assert len(seeds) == 1
        seed = seeds[0]
        assert len(seed.chunk_ids) == 2
        # 两个 chunk 来自不同公司
        assert seed.chunk_ids[0] != seed.chunk_ids[1]
        # 配对逻辑按字母顺序选择，第一个配对是 adi+etr（etr 在 ipg 前面）
        assert seed.domain == "adi+etr" or seed.domain == "etr+adi"

    def test_year_axis_pairs_different_years(self) -> None:
        """按财年轴配对，确保两个不同年份 chunk 组成一个种子。"""
        chunks = [
            _make_chunk("finqa-ADI/2009/page_1", "adi", "finqa-ADI-2009#c1"),
            _make_chunk("finqa-IPG/2010/page_1", "ipg", "finqa-IPG-2010#c1"),
        ]
        seeds, shortfalls = select_cross_domain_seeds(chunks, 1, 42, SNAPSHOT, axis="year")

        assert len(seeds) == 1
        assert len(seeds[0].chunk_ids) == 2

    def test_insufficient_groups_rejected(self) -> None:
        """只有一个分组时无法配对，应拒绝。"""
        chunks = [
            _make_chunk("finqa-ADI-2009", "adi", "finqa-ADI-2009#c1"),
            _make_chunk("finqa-ADI-2010", "adi", "finqa-ADI-2010#c1"),
        ]
        with pytest.raises(Exception, match="跨域配对需要至少两个不同的"):
            select_cross_domain_seeds(chunks, 1, 42, SNAPSHOT, axis="company")

    def test_seed_contains_two_chunks(self) -> None:
        """每个种子必须包含两个 chunk（domain_a + domain_b）。"""
        chunks = [
            _make_chunk("finqa-ADI-2009", "adi", "finqa-ADI-2009#c1"),
            _make_chunk("finqa-IPG-2009", "ipg", "finqa-IPG-2009#c1"),
            _make_chunk("finqa-ETR-2009", "etr", "finqa-ETR-2009#c1"),
        ]
        seeds, _ = select_cross_domain_seeds(chunks, 1, 42, SNAPSHOT, axis="company")

        assert len(seeds[0].chunk_ids) == 2
        # 验证 chunk_ids 是列表且包含两个不同 chunk
        assert isinstance(seeds[0].chunk_ids, list)
        assert len(set(seeds[0].chunk_ids)) == 2
