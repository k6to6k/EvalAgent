"""QA-D1 候选 Case 模型与引用级校验测试（规范 v1.7 §3.2 / §3.7）。

StaticCandidateSource 是静态候选测试替身（FakeProvider 性质）：
仅用于驱动模型与校验逻辑，其输出不作为真实 LLM 产出。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.input_adapter import SeedContext
from openkb_eval.datasets.builder.s2_generate.models import (
    CandidateCase,
    CandidateErrorCode,
    CandidateTrace,
    CaseIdAllocator,
    GoldSpan,
    ProvenanceEntry,
    RankingAnnotation,
    RelevanceGrade,
    validate_candidate,
)
from openkb_eval.datasets.builder.s2_generate.s1_contract import (
    S1ChunkRecord,
    S1ProvenanceRecord,
    S1SeedRecord,
    Track,
)

FIXED_TS = datetime(2026, 10, 29, 0, 0, 0)


def make_provenance() -> S1ProvenanceRecord:
    return S1ProvenanceRecord(
        kind="authorized_snapshot",
        source_url="synthetic://authorized/1",
        license="INTERNAL",
        license_verified=True,
        snapshot_at=FIXED_TS,
        authorization_ref="SYNTHETIC-DEMO-ONLY",
        classification="synthetic",
        content_sha256="a" * 64,
    )


def make_chunk(chunk_id: str, doc_id: str, text: str) -> S1ChunkRecord:
    return S1ChunkRecord(
        chunk_id=chunk_id,
        doc_id=doc_id,
        text=text,
        domain="synthetic",
        lang="en",
        track=Track.PRIVATE,
        scenario="same_domain",
        target_datasets=["QA-D1"],
        entity_list=["rule"],
        quality_score=1.0,
        provenance=make_provenance(),
        token_start=0,
        token_end=16,
        token_len=16,
        content_sha256="b" * 64,
        text_sha256="c" * 64,
    )


def make_context(seed_id: str = "SEED-000001") -> SeedContext:
    return SeedContext(
        seed=S1SeedRecord(
            seed_id=seed_id,
            chunk_ids=["doc-a#c1", "doc-b#c1"],
            domain="synthetic",
            track=Track.PRIVATE,
            target_datasets=["QA-D1"],
            scenario="same_domain",
            quality_score=1.0,
            sampled_at=FIXED_TS,
        ),
        chunks=[
            make_chunk("doc-a#c1", "doc-a", "annual leave is 10 days after 5 years"),
            make_chunk("doc-b#c1", "doc-b", "unused leave expires on december 31"),
        ],
        doc_ids=["doc-a", "doc-b"],
    )


def make_case(**overrides: object) -> CandidateCase:
    payload: dict[str, object] = {
        "case_id": "QAD1-0001",
        "dataset_id": "QA-D1",
        "question": "工作满 5 年的员工年假有几天？",
        "paraphrases": ["入职满五年的年假天数是多少？", "工龄五年可休几天年假？"],
        "gold_doc_ids": ["doc-a"],
        "gold_spans": [GoldSpan(doc_id="doc-a", span="annual leave is 10 days")],
        "relevance_grades": [RelevanceGrade(doc_id="doc-a", grade=3)],
        "scenario": "same_domain",
        "difficulty": "easy",
        "source": "synthetic",
        "evaluation_k": 5,
    }
    payload.update(overrides)
    return CandidateCase.model_validate(payload)


# ---------------------------------------------------------------------------
# 结构校验（pydantic 层）
# ---------------------------------------------------------------------------


def test_valid_candidate() -> None:
    case = make_case()
    assert case.dataset_id == "QA-D1"
    assert case.evaluation_k == 5  # §3.2:224 单跳源题固定 5
    assert case.source == "synthetic"
    assert case.ranking_annotations is None  # 可选字段，QA-D1 可延后


@pytest.mark.parametrize("question", ["", "x" * 8193])
def test_question_length_bounds(question: str) -> None:
    with pytest.raises(ValidationError):
        make_case(question=question)


@pytest.mark.parametrize("paraphrases", [["唯一一句"], ["a", "b", "c", "d"], ["a", "a"]])
def test_paraphrases_count_and_uniqueness(paraphrases: list[str]) -> None:
    with pytest.raises(ValidationError):
        make_case(paraphrases=paraphrases)


def test_enum_violations() -> None:
    with pytest.raises(ValidationError):
        make_case(difficulty="medium ")  # type: ignore[arg-type]
    # source 词表不混用：BEIR_NATIVE 是元数据级标记，不是用例级 source 取值
    with pytest.raises(ValidationError):
        make_case(source="BEIR_NATIVE")  # type: ignore[arg-type]


@pytest.mark.parametrize("grade", [1, 4])
def test_grade_values(grade: int) -> None:
    with pytest.raises(ValidationError):
        make_case(relevance_grades=[RelevanceGrade(doc_id="doc-a", grade=grade)])


def test_grades_must_cover_exactly_gold_docs() -> None:
    case = make_case(
        gold_doc_ids=["doc-a", "doc-b"],
        gold_spans=[
            GoldSpan(doc_id="doc-a", span="annual leave"),
            GoldSpan(doc_id="doc-b", span="december 31"),
        ],
        relevance_grades=[
            RelevanceGrade(doc_id="doc-a", grade=3),
            RelevanceGrade(doc_id="doc-b", grade=2),
        ],
    )
    # 漏一篇
    with pytest.raises(ValidationError, match="恰好覆盖"):
        CandidateCase.model_validate(
            case.model_dump() | {"relevance_grades": [RelevanceGrade(doc_id="doc-a", grade=3)]}
        )
    # 多一篇
    with pytest.raises(ValidationError, match="恰好覆盖"):
        CandidateCase.model_validate(
            case.model_dump()
            | {
                "relevance_grades": [
                    RelevanceGrade(doc_id="doc-a", grade=3),
                    RelevanceGrade(doc_id="doc-b", grade=2),
                    RelevanceGrade(doc_id="doc-c", grade=2),
                ]
            }
        )


def test_ranking_annotations_must_not_overlap_gold() -> None:
    with pytest.raises(ValidationError, match="不得与 gold_doc_ids 重复"):
        make_case(ranking_annotations=[RankingAnnotation(doc_id="doc-a", grade=1)])


def test_span_dangling_and_coverage() -> None:
    with pytest.raises(ValidationError, match="非 gold 文档"):
        make_case(gold_spans=[GoldSpan(doc_id="doc-b", span="december 31")])
    case = make_case(
        gold_doc_ids=["doc-a", "doc-b"],
        gold_spans=[
            GoldSpan(doc_id="doc-a", span="annual leave"),
            GoldSpan(doc_id="doc-b", span="december 31"),
        ],
        relevance_grades=[
            RelevanceGrade(doc_id="doc-a", grade=3),
            RelevanceGrade(doc_id="doc-b", grade=2),
        ],
    )
    with pytest.raises(ValidationError, match="未覆盖全部 gold 文档"):
        CandidateCase.model_validate(
            case.model_dump() | {"gold_spans": [GoldSpan(doc_id="doc-a", span="annual leave")]}
        )


def test_all_grade3_with_basis_allowed() -> None:
    # 需求 83879：取消“多篇 gold 全为 grade=3 即拒收”硬限制，允许有依据的全 3 标注；
    # “不得机械为所有输入文档默认赋 grade=3”是生成侧约束，模型层仍保留
    # grade 枚举 {2,3}、gold↔grades 一一对应与证据引用检查（见其余用例）。
    case = make_case(
        gold_doc_ids=["doc-a", "doc-b"],
        gold_spans=[
            GoldSpan(doc_id="doc-a", span="annual leave"),
            GoldSpan(doc_id="doc-b", span="december 31"),
        ],
        relevance_grades=[
            RelevanceGrade(doc_id="doc-a", grade=3),
            RelevanceGrade(doc_id="doc-b", grade=3),
        ],
    )
    assert [g.grade for g in case.relevance_grades] == [3, 3]
    # 3/2 混合分级同样合法
    make_case(
        gold_doc_ids=["doc-a", "doc-b"],
        gold_spans=[
            GoldSpan(doc_id="doc-a", span="annual leave"),
            GoldSpan(doc_id="doc-b", span="december 31"),
        ],
        relevance_grades=[
            RelevanceGrade(doc_id="doc-a", grade=3),
            RelevanceGrade(doc_id="doc-b", grade=2),
        ],
    )


@pytest.mark.parametrize("case_id", ["QAD1-12", "QA-D1-0001", "qad1-0001", "QAD1-00001"])
def test_case_id_format(case_id: str) -> None:
    with pytest.raises(ValidationError):
        make_case(case_id=case_id)


def test_dataset_and_evaluation_k_constraints() -> None:
    with pytest.raises(ValidationError, match="仅面向"):
        make_case(dataset_id="QA-D2")
    with pytest.raises(ValidationError, match="evaluation_k"):
        make_case(evaluation_k=10)


def test_unknown_scenario_rejected_in_model() -> None:
    with pytest.raises(ValidationError, match="scenario 未知值"):
        make_case(scenario="novel_scenario")


# ---------------------------------------------------------------------------
# 溯源记录（与 Case 字段分开组织）
# ---------------------------------------------------------------------------


def make_trace(case_id: str = "QAD1-0001") -> CandidateTrace:
    return CandidateTrace(
        case_id=case_id,
        seed_id="SEED-000001",
        batch_id="B-2026-10-29",
        chunk_ids=["doc-a#c1", "doc-b#c1"],
        doc_ids=["doc-a", "doc-b"],
        dataset_id="QA-D1",
        provenance_snapshot=[
            ProvenanceEntry(
                chunk_id="doc-a#c1",
                doc_id="doc-a",
                kind="authorized_snapshot",
                license="INTERNAL",
                classification="synthetic",
                license_verified=True,
            ),
            ProvenanceEntry(
                chunk_id="doc-b#c1",
                doc_id="doc-b",
                kind="authorized_snapshot",
                license="INTERNAL",
                classification="synthetic",
                license_verified=True,
            ),
        ],
        model_name=None,  # FakeProvider 未接真实模型
        model_version=None,
        template_id="qa_d1_v0",
        template_version="0.1.0",
        pipeline_version="s2-generate/0.1.0",
        generated_at=FIXED_TS,
    )


def test_trace_fields_and_no_s4_s5_fields() -> None:
    trace = make_trace()
    forbidden = {"iaa_record", "kappa", "locked", "version", "changelog", "created_at"}
    assert forbidden.isdisjoint(CandidateTrace.model_fields)
    # 三个“来源”词表分开：构建方式 / 元数据级 SELF_GEN / S1 provenance.kind
    assert trace.build_method == "s2_llm_generate"
    assert trace.dataset_source_mark == "SELF_GEN"
    assert {p.kind for p in trace.provenance_snapshot} == {"authorized_snapshot"}
    assert trace.generated_at == FIXED_TS  # S2 生成时间，非 S5 发布 created_at


def test_case_id_allocator() -> None:
    allocator = CaseIdAllocator()
    assert allocator.next_id() == "QAD1-0001"
    assert allocator.next_id() == "QAD1-0002"
    assert allocator.reserve("QAD1-0001") is False  # 冲突
    assert allocator.reserve("QAD1-9999") is True
    assert allocator.assigned_count == 3


def test_case_id_allocator_exhaustion() -> None:
    allocator = CaseIdAllocator(start=9999)
    assert allocator.next_id() == "QAD1-9999"
    with pytest.raises(ValueError, match="耗尽"):
        allocator.next_id()


def test_case_id_allocator_rerun_behavior_and_compat() -> None:
    # 已知限制：新实例（重跑）会从 0001 重新编号，与已落盘候选撞号——
    # 不宣称跨运行/跨批唯一（跨批唯一依赖 S5 入库校验）。
    first = CaseIdAllocator()
    rerun = CaseIdAllocator()
    assert first.next_id() == rerun.next_id() == "QAD1-0001"
    # 兼容方案：from_existing_ids 以已落盘 case_id 初始化，next_id 自动跳号
    compat = CaseIdAllocator.from_existing_ids(["QAD1-0001", "QAD1-0002"])
    assert compat.next_id() == "QAD1-0003"
    assert compat.reserve("QAD1-0001") is False  # 已占用


# ---------------------------------------------------------------------------
# 引用级校验（validate_candidate）
# ---------------------------------------------------------------------------


def test_validate_candidate_happy_path() -> None:
    ctx = make_context()
    case = make_case()
    issues = validate_candidate(
        case,
        doc_ids=set(ctx.doc_ids),
        evidence_doc_ids=ctx.evidence_doc_ids,
        doc_texts=ctx.doc_texts,
    )
    assert issues == []


def test_gold_not_in_input_vs_not_evidence() -> None:
    ctx = make_context()
    base = dict(
        doc_ids=set(ctx.doc_ids),
        evidence_doc_ids=ctx.evidence_doc_ids,
        doc_texts=ctx.doc_texts,
    )
    # 不在输入中
    case = make_case(
        gold_doc_ids=["doc-x"],
        gold_spans=[GoldSpan(doc_id="doc-x", span="anything")],
        relevance_grades=[RelevanceGrade(doc_id="doc-x", grade=3)],
    )
    issues = validate_candidate(case, **base)
    assert [i.code for i in issues] == [CandidateErrorCode.GOLD_DOC_NOT_IN_INPUT]
    # 在输入中但未被选为证据（证据收窄到 doc-b）
    narrowed = ctx.with_evidence(["doc-b"])
    case2 = make_case()  # gold=doc-a
    issues2 = validate_candidate(
        case2,
        doc_ids=set(ctx.doc_ids),
        evidence_doc_ids=narrowed.evidence_doc_ids,
        doc_texts=ctx.doc_texts,
    )
    assert [i.code for i in issues2] == [CandidateErrorCode.GOLD_DOC_NOT_EVIDENCE]


def test_span_text_not_found() -> None:
    ctx = make_context()
    case = make_case(gold_spans=[GoldSpan(doc_id="doc-a", span="not in the source text")])
    issues = validate_candidate(case, set(ctx.doc_ids), ctx.evidence_doc_ids, ctx.doc_texts)
    assert [i.code for i in issues] == [CandidateErrorCode.SPAN_TEXT_NOT_FOUND]


def test_case_id_duplicate_detected() -> None:
    ctx = make_context()
    allocator = CaseIdAllocator()
    allocator.reserve("QAD1-0001")
    issues = validate_candidate(
        make_case(), set(ctx.doc_ids), ctx.evidence_doc_ids, ctx.doc_texts, allocator
    )
    assert [i.code for i in issues] == [CandidateErrorCode.CASE_ID_DUPLICATE]


# ---------------------------------------------------------------------------
# 静态候选测试替身（FakeProvider 性质；输出不作真实产出）
# ---------------------------------------------------------------------------


class StaticCandidateSource:
    """从 SeedContext 生成静态候选的测试替身：选首个文档为证据并出固定题。

    span 使用证据原文中的完整事实片段（整句），不是截断碎片；
    该片段通过 validate_candidate 的原文子串匹配，仅证明“片段在证据原文中出现”，
    不构成 S3 反向验证 / NLI 蕴含等内容正确性验证。
    """

    FULL_FACT_SPAN = "annual leave is 10 days after 5 years"  # doc-a 原文完整句子

    def build(self, ctx: SeedContext, case_id: str) -> tuple[CandidateCase, CandidateTrace]:
        evidence_doc = ctx.doc_ids[0]
        narrowed = ctx.with_evidence([evidence_doc])
        span_text = self.FULL_FACT_SPAN
        assert span_text in narrowed.doc_texts[evidence_doc]
        case = CandidateCase(
            case_id=case_id,
            dataset_id="QA-D1",
            question="工作满 5 年的员工年假有几天？（静态候选测试替身输出，非真实 LLM 产出）",
            paraphrases=["入职满五年的年假天数是多少？", "工龄五年可休几天年假？"],
            gold_doc_ids=[evidence_doc],
            gold_spans=[GoldSpan(doc_id=evidence_doc, span=span_text)],
            relevance_grades=[RelevanceGrade(doc_id=evidence_doc, grade=3)],
            scenario=ctx.seed.scenario,
            difficulty="easy",
            source="synthetic",
        )
        trace = CandidateTrace(
            case_id=case_id,
            seed_id=ctx.seed.seed_id,
            batch_id="B-2026-10-29",
            chunk_ids=[c.chunk_id for c in ctx.chunks],
            doc_ids=ctx.doc_ids,
            dataset_id="QA-D1",
            provenance_snapshot=[
                ProvenanceEntry(
                    chunk_id=c.chunk_id,
                    doc_id=c.doc_id,
                    kind=c.provenance.kind,
                    license=c.provenance.license,
                    classification=c.provenance.classification,
                    license_verified=c.provenance.license_verified,
                )
                for c in ctx.chunks
            ],
            model_name=None,
            model_version=None,
            template_id="qa_d1_v0",
            template_version="0.1.0",
            pipeline_version="s2-generate/0.1.0",
            generated_at=FIXED_TS,
        )
        return case, trace


def test_static_candidate_source_end_to_end() -> None:
    ctx = make_context()
    source = StaticCandidateSource()
    case, trace = source.build(ctx, "QAD1-0001")
    issues = validate_candidate(
        case, set(ctx.doc_ids), ctx.evidence_doc_ids, ctx.doc_texts, CaseIdAllocator()
    )
    assert issues == []
    assert trace.seed_id == "SEED-000001"
    assert trace.chunk_ids == ["doc-a#c1", "doc-b#c1"]
