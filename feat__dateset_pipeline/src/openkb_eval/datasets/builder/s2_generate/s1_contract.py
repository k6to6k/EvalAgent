"""S1 输出契约 —— S2 消费侧临时镜像（只读）。

契约权威口径：**以双方（S1/S2 负责人）确认的 S1 输出契约为准**；
本文件仅为 S2 侧联调用的临时镜像，不定义契约、不替代契约评审。

当前参考版本与未固化事实：
- 参考来源：feat/dateset_pipeline_S1 分支（工作区目录名拼写为 dateset）
  src/openkb_eval/datasets/builder/s1_corpus/models.py，以及
  data/corpus_pool/B-2026-10-29/ 实际产物（seed_queue.jsonl / corpus.jsonl）；
  该批次为**合成语料的联调批次**（mode=synthetic_local），不是真实业务语料；
- 核对日期以实际系统核对时间为准（2026-10-29，UTC 时间戳见联调目录
  input_fingerprints.json 的 captured_at），与批次目录名同日属巧合，
  **日期不由批次名称推导**；
- **尚未固化**：该分支 HEAD 仍为骨架提交 f572950，s1_corpus/、configs/、data/
  均为未提交的工作区文件（s1_report.code_revision="worktree"），
  字段结构可能随时变动，本镜像不构成可复现的契约基线；
- S1 契约提交固化并由双方确认后，须以确认版契约为准复核本文件的全部字段，
  差异项回退给 S1 负责人处理，S2 不擅自补造。

实现约定：模型统一 extra="allow"，原样保留溯源信息与未知字段；
不 import S1 未提交代码，避免跨分支依赖。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------------------
# 双轨与目标数据集（镜像 S1 models.py:13-51；以规范 v1.7 的 13 集口径）
# ---------------------------------------------------------------------------

PRIVATE_DATASET_IDS = frozenset(
    {
        "QA-D1",
        "QA-D3",
        "QA-D4",
        "QA-D4C",
        "QA-D5",
        "QA-D6",
        "QA-D7",
        "SEC-D1",
        "SEC-D2",
        "SEC-D3",
        "SEC-D4",
        "SEC-D5",
    }
)
PUBLIC_DATASET_IDS = frozenset({"QA-D2"})


class Track(str, Enum):
    """双轨标识；混有任一私有来源的目标数据集必须归 PRIVATE。"""

    PUBLIC = "PUBLIC"
    PRIVATE = "PRIVATE"


# ---------------------------------------------------------------------------
# scenario：S1 英文枚举 → 规范 §3.2 中文场景标签的映射【未确认，集中列出】
# 规范 §3.2:219 场景标签为（同域/跨域/多跳/越权检索）。
# 未在下方集合中的 scenario 值一律显式报错（SCENARIO_UNKNOWN），不静默兜底。
# ---------------------------------------------------------------------------

KNOWN_S1_SCENARIOS = frozenset({"same_domain", "cross_domain", "multi_hop", "aggregation"})

PENDING_SCENARIO_LABELS: dict[str, str | None] = {
    # 候选映射仅供评审，未经 S1/规范负责人确认前 CandidateCase.scenario 保留 S1 原值。
    "same_domain": "同域",  # 待确认
    "cross_domain": "跨域",  # 待确认
    "multi_hop": "多跳",  # 待确认
    "aggregation": None,  # 规范 §3.2 未列 aggregation 对应标签，待裁决
}


# ---------------------------------------------------------------------------
# S1 产物模型镜像（extra="allow"，原样保留溯源信息）
# ---------------------------------------------------------------------------


class S1ProvenanceRecord(BaseModel):
    """来源、授权和快照追溯信息（镜像 S1 SourceProvenance）。"""

    model_config = ConfigDict(extra="allow")

    kind: str
    source_url: str
    license: str
    license_verified: bool
    snapshot_at: datetime
    authorization_ref: str
    classification: str
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class S1SeedRecord(BaseModel):
    """S2 消费的最小种子结构（镜像 S1 Seed；一个 seed 允许多个 chunk_ids）。"""

    model_config = ConfigDict(extra="allow")

    seed_id: str
    chunk_ids: list[str] = Field(min_length=1)
    domain: str
    track: Track
    target_datasets: list[str] = Field(min_length=1)
    scenario: str
    quality_score: float = Field(ge=0, le=1)
    sampled_at: datetime


class S1ChunkRecord(BaseModel):
    """corpus.jsonl 单行：S1 输出给后续生成阶段的净化切片（镜像 S1 CorpusChunk）。"""

    model_config = ConfigDict(extra="allow")

    chunk_id: str
    doc_id: str
    text: str
    domain: str
    lang: str
    track: Track
    scenario: str
    target_datasets: list[str]
    entity_list: list[str]
    quality_score: float = Field(ge=0, le=1)
    provenance: S1ProvenanceRecord
    token_start: int = Field(ge=0)
    token_end: int = Field(gt=0)
    token_len: int = Field(gt=0)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


# provenance 判定“来源可追溯”的最小必填字段（缺失记 MISSING_PROVENANCE）
PROVENANCE_REQUIRED_FIELDS = (
    "kind",
    "source_url",
    "license",
    "license_verified",
    "authorization_ref",
    "classification",
)
