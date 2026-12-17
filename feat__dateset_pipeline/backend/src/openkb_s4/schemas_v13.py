"""Versioned HTTP request shapes, independent from historical REVIEW v2."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VerificationBatchCreate(StrictModel):
    import_id: str
    dataset: str
    assignee_ids: list[str] = Field(default_factory=list)
    unit_assignees: dict[str, str] = Field(default_factory=dict, max_length=2200)
    manual_version: str = Field(default="manual-v1.3", min_length=1, max_length=100)
    profile_version: str = Field(default="s4-v1.3", min_length=1, max_length=100)
    profile_revision_id: str | None = None


class ObservationBatchCreate(StrictModel):
    import_id: str
    dataset: str
    annotator_a: str
    annotator_b: str
    unit_ids: list[str] | None = Field(default=None, min_length=1, max_length=3000)
    group_name: str | None = Field(default=None, max_length=80)
    carry_primary: StrictBool = False
    seed: int = 42
    manual_version: str = Field(default="manual-v1.3", min_length=1, max_length=100)
    profile_version: str = Field(default="s4-v1.3", min_length=1, max_length=100)
    profile_revision_id: str | None = None
    parent_id: str | None = None
    expanded_count: int | None = Field(default=None, ge=1)


class TaskPauseInput(StrictModel):
    paused: StrictBool


class DraftInput(StrictModel):
    phase: Literal["BLIND", "REVIEW"]
    version: int = Field(ge=0)
    payload: dict[str, Any]


class SubmitInput(StrictModel):
    draft_version: int | None = Field(default=None, ge=0)
    phase: Literal["BLIND", "REVIEW"]
    content_revision: str
    profile_version: str = "s4-v1.3"
    payload: dict[str, Any]
    base_submission_id: str | None = Field(default=None, min_length=1, max_length=36)


class QualityActionCreate(StrictModel):
    batch_id: str
    kind: Literal["CALIBRATION", "EXPAND", "RETURN_TO_S2", "S2_ACK", "DISAGREEMENT_REVIEW"]
    reason: str = Field(min_length=1)
    evidence: dict[str, Any] = Field(default_factory=dict)
    related_batch_id: str | None = None


class ReplacementInput(StrictModel):
    user_id: str
    reason: str = Field(min_length=1)
    seat: Literal["V", "A", "B"] | None = None


class NewRoundInput(StrictModel):
    profile_revision_id: str | None = None
    reason: str = Field(min_length=1)
    assignee_ids: list[str] = Field(default_factory=list)
    annotator_a: str | None = None
    annotator_b: str | None = None


class IssueCreate(StrictModel):
    category: Literal["QUESTION", "FACT", "EVIDENCE", "TIME", "ACCESS", "MISSING", "CORRECTION"] | None = None
    checked_scope: str = Field(default="", max_length=2000)
    parent_id: str | None = None
    unit_index_id: str
    reason: str = Field(min_length=1)


class IssueResolve(StrictModel):
    reason: str = Field(min_length=1)
    evidence: dict[str, Any] = Field(default_factory=dict)


class RevisionCreate(StrictModel):
    second_verifier_id: str | None = None
    unit_index_id: str
    verifier_id: str
    candidate: dict[str, Any]
    reason: str = Field(min_length=1)


class RevisionVerify(StrictModel):
    outcome: Literal["PASS", "FAIL"]
    reason: str = Field(min_length=1)
    evidence: dict[str, Any] = Field(min_length=1)
