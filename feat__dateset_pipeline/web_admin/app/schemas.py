"""Pydantic v2 请求/响应模型（对齐《接口设计说明书》第 7 章）。

请求模型做入参校验；响应模型仅约束对外字段形状，ORM 行在路由层显式组装，
避免把内部列名（下划线/snake）直接泄漏给前端。
"""
from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator


# ---- 枚举 ----
class Track(str, Enum):
    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


class GroupName(str, Enum):
    retrieval_qa = "retrieval_qa"
    security = "security"
    quality = "quality"


class CaseStatus(str, Enum):
    pending = "pending"
    stored = "stored"
    deleted = "deleted"


class Difficulty(str, Enum):
    easy = "easy"
    medium = "medium"
    hard = "hard"


class Answerable(str, Enum):
    answerable = "answerable"
    unanswerable = "unanswerable"


# ---- 批次编号规则 ----
# 兼容两种形态：B-YYYY-MM-DD（历史批次）与 B-YYYY-MM-DD-NN（同日多批次序号，01-99），
# 与总览驾驶舱/批次台账口径（如 B-2026-11-29-01）一致。
BATCH_ID_PATTERN = r"^B-\d{4}-\d{2}-\d{2}(-\d{2})?$"


class CorpusKind(str, Enum):
    public = "public"
    business = "business"


class ChangeType(str, Enum):
    patch = "patch"
    minor = "minor"
    major = "major"


# ---- gold / 标注 ----
class GoldPoint(BaseModel):
    doc_key: str = Field(description="文档级稳定键（非被测系统 doc_id）")
    grade: int = Field(ge=2, le=3, description="相关性等级 2/3")
    span: str | None = None


class AnnotationSubmit(BaseModel):
    gold: list[GoldPoint] = Field(default_factory=list)
    answerable: Answerable = Answerable.answerable
    difficulty: Difficulty | None = None
    notes: str | None = None


class CaseCreate(BaseModel):
    question: str = Field(min_length=1)
    paraphrases: list[str] = Field(default_factory=list)
    difficulty: Difficulty | None = None
    scenario: str | None = None
    answerable: Answerable = Answerable.answerable
    source: Literal["BEIR_NATIVE", "SELF_GEN"] = "SELF_GEN"
    gold: list[GoldPoint] = Field(default_factory=list)


class CaseUpdate(BaseModel):
    """修订题目。version 为乐观锁：须等于当前题目 annotation_version。"""
    version: str | None = Field(default=None, description="乐观锁版本号")
    question: str | None = None
    paraphrases: list[str] | None = None
    difficulty: Difficulty | None = None
    scenario: str | None = None
    answerable: Answerable | None = None
    gold: list[GoldPoint] | None = None


class BatchAnnotateItem(BaseModel):
    case_id: str
    annotation: AnnotationSubmit


class BatchAnnotateRequest(BaseModel):
    items: list[BatchAnnotateItem] = Field(min_length=1)


class VersionPublishRequest(BaseModel):
    change_type: ChangeType
    cases_add: list[str] = Field(default_factory=list)
    cases_retire: list[str] = Field(default_factory=list)
    cases_revise: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    approver: str | None = None
    has_double_approval: bool = False


class ExportRequest(BaseModel):
    format: Literal["jsonl", "json"] = "jsonl"
    include_deleted: bool = False


class CorpusCreate(BaseModel):
    name: str = Field(min_length=1)
    kind: CorpusKind
    doc_count: int = Field(ge=0)
    license: str | None = None
    commercial_ok: bool = False
    origin: str | None = None
    file_path: str | None = None


class ExtractQuestionsRequest(BaseModel):
    target_dataset_id: str = Field(min_length=1)
    count: int = Field(ge=1, le=500)
    strategy: str = Field(default="synthetic")


class DatasetCreate(BaseModel):
    dataset_code: str = Field(pattern=r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])$")
    version: str = Field(pattern=r"^v\d+\.\d+\.\d+$")
    name: str = Field(min_length=1, max_length=100)
    dimension: Literal["quality", "security"]
    track: Track
    group_name: GroupName


class DatasetMetadataUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ProductionBatchCreate(BaseModel):
    batch_id: str = Field(pattern=BATCH_ID_PATTERN, description="批次编号：B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN（同日多批次序号）")
    dataset_code: str = Field(pattern=r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])$")
    plan_file: str = Field(min_length=1, max_length=300)
    policy_file: str = Field(min_length=1, max_length=300)

    @field_validator("plan_file", "policy_file")
    @classmethod
    def json_only(cls, value: str) -> str:
        if not value.endswith(".json") or value.startswith(("/", "../")) or ".." in Path(value).parts:
            raise ValueError("只允许受控目录内的相对 JSON 文件路径")
        return value


class QuarantineCreate(BaseModel):
    batch_id: str = Field(pattern=BATCH_ID_PATTERN, description="关联批次编号：B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN")
    dataset_code: str = Field(pattern=r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])$")
    unit_refs: list[str] = Field(default_factory=list, max_length=500)
    reason: str = Field(min_length=1, max_length=500)


class QuarantineAction(BaseModel):
    action: Literal["rebatch", "retire"]
    new_batch_id: str | None = Field(default=None, pattern=BATCH_ID_PATTERN, description="重入新批次编号：B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN，且不得与原批次相同")
    reason: str = Field(min_length=1, max_length=500)


class ReconciliationRequest(BaseModel):
    batch_id: str = Field(pattern=BATCH_ID_PATTERN, description="对账批次编号：B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN")
    reference: dict = Field(default_factory=dict)
    quotas: dict[str, int] = Field(default_factory=dict)
    plan: dict[str, int] = Field(default_factory=dict)
