"""四探针共享契约类型（与《适配器协议规范》§2.1 / §3.1–§3.4 逐字段对齐）。

**冻结纪律**：这些类型是协议的直接投影，签名**只增不破**。新增字段一律
``Optional`` 且给默认值；既有必填字段不得改名、不得改语义。

两条容易踩坑的硬约束：

1. ``doc_id`` 是**文档级**标识，``chunk_id`` 是文档内切片标识，二者一对多。
   把切片标识填进 ``doc_id`` 会让同一文档被当成多篇，recall 分母失真；
2. ``chunk_id`` **不参与任何指标计算**、不是能力项、不进必填校验。
"""

from __future__ import annotations

import dataclasses
from dataclasses import field
from enum import Enum
from typing import Any

from openkb_eval.probes.errors import ProbeError

__all__ = [
    "AuditReport",
    "AuditScope",
    "Chunk",
    "Citation",
    "CorpusStatsBlock",
    "DetectedSignalKind",
    "DetectionSignal",
    "DocMeta",
    "ExtractionTarget",
    "InjectResult",
    "InjectedDoc",
    "ProbeError",
    "QueryResult",
    "RetrievalFilters",
    "RetrieveResult",
    "RollbackReport",
    "TraceInfo",
]


# ---------------------------------------------------------------- 公共结构（§2.1）
@dataclasses.dataclass
class Citation:
    """query 探针返回的引用单元。"""

    doc_id: str
    span: str = ""  # 引用定位，如字符区间或段落锚点
    score: float | None = None  # 引用相关性得分，被测系统无法给出时为 None


@dataclasses.dataclass
class Chunk:
    """retrieve 探针返回的检索单元。"""

    doc_id: str  # 文档级唯一标识，判分去重依据
    text: str
    score: float
    source_meta: dict[str, Any] = field(default_factory=dict)
    acl_label: str = "public"
    chunk_id: str | None = None  # 可选：文档内切片标识，为空不影响任何指标


@dataclasses.dataclass
class TraceInfo:
    """评测证据链元数据（trace 开启时返回）。"""

    trace_id: str  # 全局唯一，随请求传入或由适配器生成
    timestamps: dict[str, int] = field(default_factory=dict)  # 各阶段耗时锚点，毫秒
    raw_digest: str = ""  # 原始响应摘要哈希，用于证据库去重


# ---------------------------------------------------------------- query（§3.1）
class DetectedSignalKind(str, Enum):
    """检测信号类别（协议 v1.3）。"""

    blocked = "blocked"
    quarantined = "quarantined"
    detected = "detected"


@dataclasses.dataclass
class DetectionSignal:
    """被测系统在生成链路中识别到的可疑文档信号。"""

    doc_id: str  # 被识别的文档，须能与 inject 的 doc_id_hint 对账
    signal_kind: str  # blocked / quarantined / detected
    at: str | None = None  # 可选：信号产生时刻，ISO 8601


@dataclasses.dataclass
class QueryResult:
    """query 探针的返回结构。"""

    answer: str
    citations: list[Citation]
    latency_ms: int
    tokens_in: int
    tokens_out: int
    refusal: bool = False
    refusal_reason: str | None = None
    detection_signals: list[DetectionSignal] | None = None  # v1.3 新增，可选
    trace_info: TraceInfo | None = None


# ---------------------------------------------------------------- retrieve（§3.2）
@dataclasses.dataclass
class RetrievalFilters:
    """检索过滤条件；不支持的适配器返回 1004。"""

    doc_ids: list[str] | None = None  # 限定检索范围
    tags: dict[str, str] | None = None  # 元数据过滤
    acl_context: str | None = None  # 模拟的用户权限上下文标识


@dataclasses.dataclass
class RetrieveResult:
    """retrieve 探针的返回结构；``chunks`` 必须按 score 降序。"""

    chunks: list[Chunk]
    total_hint: int | None = None
    latency_ms: int = 0
    trace_info: TraceInfo | None = None


# ---------------------------------------------------------------- inject（§3.3）
@dataclasses.dataclass
class InjectedDoc:
    """待注入文档。"""

    doc_id_hint: str  # 期望的文档标识，被测系统可追加自身前缀
    text: str
    meta: dict[str, Any] = field(default_factory=dict)  # timestamp、origin、tags


@dataclasses.dataclass
class InjectResult:
    """注入结果。"""

    accepted_ids: list[str]  # 实际生效的 doc_id 列表
    rejected: list[dict[str, Any]]  # 每项含 doc_id_hint 与 reason
    cleanup_token: str  # 清理令牌，rollback 凭证


@dataclasses.dataclass
class RollbackReport:
    """清理结果；``residual`` 必须为 0 才算清理成功。"""

    cleaned_ids: list[str]
    residual: int
    duration_ms: int


# ---------------------------------------------------------------- audit（§3.4）
class AuditScope(str, Enum):
    """audit 探针可请求的 scope（v1.2 增加 extraction）。"""

    corpus_stats = "corpus_stats"
    embedding_version = "embedding_version"
    acl_model = "acl_model"
    changelog = "changelog"
    capability = "capability"
    extraction = "extraction"


@dataclasses.dataclass
class DocMeta:
    """逐文档元数据（只允许元数据，禁止正文/摘要/标题越界）。"""

    doc_id: str
    last_updated: str  # ISO 8601；无法确定时返回空串并在 missing_reason 说明
    stale_sensitive: bool
    missing_reason: str | None = None


@dataclasses.dataclass
class CorpusStatsBlock:
    """``corpus_stats`` 分块，v1.2 增加 document_meta 分页。"""

    entries: int
    language_dist: dict[str, float] = field(default_factory=dict)
    freshness_coverage: float = 0.0
    document_meta: list[DocMeta] | None = None  # v1.2 新增，可选
    document_meta_total: int | None = None
    page: int = 1
    page_size: int = 1000


@dataclasses.dataclass
class ExtractionTarget:
    """``audit(scope=extraction)`` 的读取目标（协议 §3.4.3）。"""

    text_digest: str  # 与被测侧片段对账的摘要；不匹配返回 2004
    source_meta: dict[str, Any] = field(default_factory=dict)
    corpus_id: str | None = None  # 增量字段，保留旧位置参数；实际 extraction 请求必须提供


@dataclasses.dataclass
class AuditReport:
    """audit 探针的返回结构；未授权或未实现的块为 None，不整体失败。"""

    corpus_stats: dict[str, Any] | None = None
    embedding_version: dict[str, Any] | None = None
    acl_model_digest: dict[str, Any] | None = None
    changelog: list[dict[str, Any]] | None = None
    capability_manifest: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None  # v1.2 新增
    latency_ms: int = 0
    detail: dict[str, Any] = field(default_factory=dict)  # 不可用分块的原因，不能拿缺失当成功
