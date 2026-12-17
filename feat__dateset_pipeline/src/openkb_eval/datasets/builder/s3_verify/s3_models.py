"""S3 production contracts; these do not replace the frozen dataset schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class StrictModel(BaseModel):
    """Reject coerced model decisions and unknown response fields."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Document(StrictModel):
    """Immutable document snapshot supplied separately from candidates."""

    doc_id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class CorpusChunk(BaseModel):
    """S1 chunk identifiers and literal text; retain compatibility with metadata."""

    model_config = ConfigDict(strict=True, extra="allow")
    chunk_id: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    text_sha256: str | None = None


class ReverseAnswer(StrictModel):
    """Blind answer: no proposed answer or generation history is supplied."""

    answer: str = Field(min_length=1)
    answerable: bool


class Comparison(StrictModel):
    """Coverage in the exact order of the proposed answer points."""

    coverage: list[bool] = Field(min_length=1)
    contradicts: bool


class NliDecision(StrictModel):
    """A three-way classification, not just an entailment confidence."""

    label: Literal["entailment", "neutral", "contradiction"]
    confidence: float = Field(ge=0.0, le=1.0)


class S3Config(StrictModel):
    """Serializable, non-secret runtime configuration."""

    pipeline_version: str = "s3/1.0.0"
    generation_model: str = Field(min_length=1)
    verification_model: str = Field(min_length=1)
    verification_revision: str | None = None
    nli_model: str = Field(min_length=1)
    nli_backend: Literal["llm", "transformers"] = "llm"
    nli_revision: str | None = None
    nli_max_tokens: int = Field(default=512, ge=32)
    nli_device: str = "cpu"
    batch_threshold: float | None = Field(default=0.90, gt=0.0, le=1.0)
    nli_confidence: float = Field(default=0.90, gt=0.0, le=1.0)
    request_max_tokens: int | None = Field(default=None, ge=1)
    output_limit_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    max_evidence_chars: int = Field(default=24000, ge=100)
    max_answer_chars: int = Field(default=8192, ge=1)
    minimum_passed: int = Field(default=1, ge=1)
    scenario_map: dict[str, str] = Field(default_factory=dict)
    max_model_calls: int | None = Field(default=None, ge=1)
    max_total_tokens: int | None = Field(default=None, ge=1)
    request_token_ceiling: int | None = Field(default=None, ge=1)
    budget_ledger_path: str | None = None
    budget_scope: str = "s3-diagnostic"
    diagnostic_only: bool = False

    @model_validator(mode="after")
    def independent_models(self) -> S3Config:
        """Prevent accidental reuse of the generation model."""
        if self.generation_model.strip().casefold() == self.verification_model.strip().casefold():
            raise ValueError("generation and verification models must differ")
        if self.nli_backend == "transformers" and not self.nli_revision:
            raise ValueError("local NLI requires an explicit model revision")
        return self


class Verdict(StrictModel):
    """Per-line audit record; no question text, answers or provider errors."""

    line: int
    case_id: str | None = None
    dataset_id: str | None = None
    status: Literal["PASS", "FAIL", "UNDETERMINED", "ERROR"]
    reasons: list[str]
    reverse_passed: bool | None = None
    nli_passed: bool | None = None
    nli_decisions: list[NliDecision] = Field(default_factory=list)
    candidate_sha256: str
    evidence_sha256: str | None = None
    batch_id: str | None = None
    run_id: str | None = None
    verification_model: str | None = None
    verification_revision: str | None = None
    nli_model: str | None = None
    nli_revision: str | None = None
    pipeline_version: str | None = None
    evidence_scope: Literal["full_documents", "seed_chunks"] = "full_documents"
    input_checks_passed: bool | None = None
    provenance_checks_passed: bool | None = None
    warnings: list[str] = Field(default_factory=list)
    effective_scenario: str | None = None

    @computed_field
    def decision(self) -> Literal["PASS", "FAIL", "UNDETERMINED"]:
        """Three-way S2 decision; runtime ERROR is a subtype of unknown."""
        return "UNDETERMINED" if self.status == "ERROR" else self.status
