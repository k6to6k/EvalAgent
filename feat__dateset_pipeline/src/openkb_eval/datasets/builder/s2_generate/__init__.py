"""S2 LLM 生成候选题（QA-D1：候选模型 + S1 输入适配 + 生成闭环）。

范围约束（需求 83858/83879/83916）：不改批次状态机 / CLI / S3 / S4 / S5，
不扩展全部数据集；真实模型仅提供入口（OpenAICompatProvider），本轮不调用付费模型。
"""

from __future__ import annotations

from openkb_eval.datasets.builder.s2_generate.check_report import (
    BatchCheckSummary,
    SeedCheckRecord,
    write_check_report,
)
from openkb_eval.datasets.builder.s2_generate.facts import (
    FACTS_FILENAME,
    FACTS_INTERFACE_VERSION,
    FACTS_REVIEW_STATUS,
    FACTS_SOURCE,
    AnswerPoint,
    CaseFacts,
    check_facts_consistency,
    load_facts_file,
    render_facts_mapping,
)
from openkb_eval.datasets.builder.s2_generate.generate import (
    CANDIDATES_FILENAME,
    FAILURES_FILENAME,
    PENDING_ITEMS,
    SUMMARY_FILENAME,
    GenerationFailureCode,
    GenerationFailureRecord,
    GenerationPipeline,
    GenerationResult,
    GenerationSummary,
    build_fake_pipeline,
    exact_dedup_key,
    load_existing_case_ids,
    normalize_text,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import (
    InputErrorCode,
    S1BatchReader,
    S2InputCheckOutcome,
    SeedContext,
    SkipReason,
)
from openkb_eval.datasets.builder.s2_generate.models import (
    AttemptRecord,
    CandidateCase,
    CandidateErrorCode,
    CandidateIssue,
    CandidateTrace,
    CaseIdAllocator,
    validate_candidate,
)
from openkb_eval.datasets.builder.s2_generate.parsing import (
    ParsedGeneration,
    ParseErrorCode,
    ParseFailure,
    parse_provider_output,
)
from openkb_eval.datasets.builder.s2_generate.prompts import (
    PROMPT_TEMPLATE_ID,
    PROMPT_TEMPLATE_VERSION,
    fingerprint_prompt,
    render_qa_d1_prompt,
)
from openkb_eval.datasets.builder.s2_generate.provider import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MODEL_NAME,
    ENV_MODEL_VERSION,
    FakeMode,
    FakeProvider,
    LLMProvider,
    OpenAICompatProvider,
    ProviderNotConfigured,
)
from openkb_eval.datasets.builder.s2_generate.s1_contract import (
    KNOWN_S1_SCENARIOS,
    PENDING_SCENARIO_LABELS,
)

__all__ = [
    "AnswerPoint",
    "AttemptRecord",
    "CaseFacts",
    "FACTS_FILENAME",
    "FACTS_INTERFACE_VERSION",
    "FACTS_REVIEW_STATUS",
    "FACTS_SOURCE",
    "BatchCheckSummary",
    "CANDIDATES_FILENAME",
    "CandidateCase",
    "CandidateErrorCode",
    "CandidateIssue",
    "CandidateTrace",
    "CaseIdAllocator",
    "ENV_API_KEY",
    "ENV_BASE_URL",
    "ENV_MODEL_NAME",
    "ENV_MODEL_VERSION",
    "FAILURES_FILENAME",
    "FakeMode",
    "FakeProvider",
    "GenerationFailureCode",
    "GenerationFailureRecord",
    "GenerationPipeline",
    "GenerationResult",
    "GenerationSummary",
    "InputErrorCode",
    "KNOWN_S1_SCENARIOS",
    "LLMProvider",
    "OpenAICompatProvider",
    "PENDING_ITEMS",
    "PENDING_SCENARIO_LABELS",
    "ParseErrorCode",
    "ParseFailure",
    "ParsedGeneration",
    "PROMPT_TEMPLATE_ID",
    "PROMPT_TEMPLATE_VERSION",
    "ProviderNotConfigured",
    "S1BatchReader",
    "S2InputCheckOutcome",
    "SUMMARY_FILENAME",
    "SeedCheckRecord",
    "SeedContext",
    "SkipReason",
    "build_fake_pipeline",
    "exact_dedup_key",
    "fingerprint_prompt",
    "load_existing_case_ids",
    "normalize_text",
    "parse_provider_output",
    "render_qa_d1_prompt",
    "validate_candidate",
    "check_facts_consistency",
    "load_facts_file",
    "render_facts_mapping",
    "write_check_report",
]
