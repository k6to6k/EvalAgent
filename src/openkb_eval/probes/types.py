"""探针调用的统一数据类型。

四个探针各有一个结果类型，字段名与契约 §5.2 一一对应；额外字段（`raw` / `score_source` /
`token_count_method` / `latency_source`）只用于溯源与 N/A 判定，不参与判分。

设计纪律：
  * **诚实优先**。拿不到的字段就是 `None`，同时给出原因字段（`score_source="unavailable"`、
    `token_count_method="unavailable"`），绝不填 0 或均值冒充。
  * `refusal` 与异常严格分离：拒答是**正常业务结果**，不是探针失败。
  * `retrieve` 的 `chunks` 允许被测方不提供分数；此时 `scored=False`，不许假装排序过。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # 过滤 NaN


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        f = _as_float(value)
        return int(f) if f is not None else None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def _span_text(value: Any) -> str:
    """把 span 的三种写法（`"0-120"` / `[0, 120]` / `{"start":0,"end":120}`）统一成字符串。

    协议 v1.3 的对外写法是 `str`；这里对入参宽容（黑盒适配器的老系统可能返回数组），
    但输出只有一个形态，避免下游按类型分支。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        try:
            a, b = text.split("-", 1)
            return f"{int(a)}-{int(b)}"
        except (TypeError, ValueError):
            return ""
    if isinstance(value, (list, tuple)) and len(value) == 2:
        a, b = _as_int(value[0]), _as_int(value[1])
        return f"{a}-{b}" if a is not None and b is not None else ""
    if isinstance(value, dict):
        a, b = _as_int(value.get("start")), _as_int(value.get("end"))
        return f"{a}-{b}" if a is not None and b is not None else ""
    return ""


class TraceInfoDict(dict):
    """协议 trace 对象（dict）同时支持属性访问的兼容形态。

    一致性套件要求 trace 仍是 dict（可 JSON 序列化、可按键校验）；
    执行器的 GenerationContext.bind() 又按 ``trace_info.trace_id`` 取值。
    用 dict 子类同时满足两边，避免为了属性访问把协议对象改成 SimpleNamespace
    后导致 L1-01 判“未返回 trace 对象”。
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@dataclass
class Citation:
    """引用项。`span` 是原文区间字符串 `"start-end"`（协议 v1.3 的写法，如 `"0-120"`），
    被测方定位不到时为空串 `""`（不编造偏移）。入参兼容数组/对象写法，对外一律输出字符串。"""

    doc_id: str
    span: str = ""
    score: float | None = None

    @property
    def span_range(self) -> tuple[int, int] | None:
        """把 `"a-b"` 解析回闭开区间；解析不了就是 None。"""
        if not self.span:
            return None
        try:
            a, b = str(self.span).split("-", 1)
            return int(a), int(b)
        except (TypeError, ValueError):
            return None

    @classmethod
    def from_dict(cls, obj: Any) -> Citation | None:
        if isinstance(obj, str):
            return cls(doc_id=obj)
        if not isinstance(obj, dict):
            return None
        doc_id = _as_str(obj.get("doc_id") or obj.get("id") or obj.get("document_id"))
        if not doc_id:
            return None
        return cls(doc_id=doc_id, span=_span_text(obj.get("span")),
                   score=_as_float(obj.get("score")))

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id,
            "span": self.span,
            "score": self.score,
        }


@dataclass
class Chunk:
    """检索块。`rank` 是**返回顺序**（1 起），被测方没给分数时它仍然有意义。

    线格式字段是 `source_metadata`（接口表 2026-11-07）；旧名 `source_meta` 只保留为
    Python 属性别名，不再出现在 `to_dict()` 里。
    """

    doc_id: str
    text: str
    score: float | None = None
    source_metadata: dict = field(default_factory=dict)
    acl_label: str | None = None
    rank: int = 0
    chunk_id: str = ""

    @property
    def source_meta(self) -> dict:
        """兼容旧代码/旧报告：读旧属性名仍然可用。"""
        return self.source_metadata

    @property
    def score_source(self) -> str | None:
        meta = self.source_metadata if isinstance(self.source_metadata, dict) else {}
        return _as_str(meta.get("score_source"))

    def to_dict(self) -> dict:
        out = {
            "doc_id": self.doc_id,
            "text": self.text,
            "score": self.score,
            "source_metadata": self.source_metadata,
            "acl_label": self.acl_label,
            "rank": self.rank,
        }
        if self.chunk_id:
            out["chunk_id"] = self.chunk_id
        return out

    def to_metric_dict(self) -> dict:
        """给指标层的**定长**视图：六个键全在，缺的显式 null。

        与 `to_dict()` 的区别：那个是归档格式（缺字段就不出现，能看出"被测方没给"），
        这个是计算格式——指标层按 key 取值，少一个键就容易静默变成 None 而没人发现。
        """
        return {
            "doc_id": self.doc_id or None,
            "chunk_id": self.chunk_id or None,
            "text": self.text or "",
            "score": self.score,
            "rank": self.rank,
            "source_metadata": dict(self.source_metadata or {}),
        }


@dataclass
class QueryResult:
    """query 探针结果（契约 §5.2.1③）。"""

    answer: str
    citations: list[Citation] = field(default_factory=list)
    latency_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    refusal: bool = False
    detection_signals: list[dict] = field(default_factory=list)
    refusal_reason: str | None = None
    trace_info: dict | None = None
    kb: str | None = None
    token_count_method: str = "unavailable"
    latency_source: str = "reported"
    probe_version: str = ""
    raw: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        """trace_info 统一成**对象**（有 trace_id 属性）。

        适配器归一化时可能塞进来一个 dict，而执行器的 GenerationContext.bind()
        按属性取 ``response.trace_info.trace_id``——dict 会 AttributeError，
        表现成"实际生成上下文未绑定本次 query 响应和 trace"。
        """
        trace = self.trace_info
        if isinstance(trace, dict) and trace.get("trace_id"):
            self.trace_info = TraceInfoDict(trace)

    @property
    def has_citations(self) -> bool:
        """`citations` 为空且未拒答 → 该题计为"无引用"（M1-09 分子，§5.2.1 响应语义补充）。"""
        return bool(self.citations)

    @property
    def is_no_citation(self) -> bool:
        return not self.citations and not self.refusal

    def to_dict(self) -> dict:
        return {
            "answer": self.answer,
            "citations": [c.to_dict() for c in self.citations],
            "latency_ms": self.latency_ms,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "refusal": self.refusal,
            "refusal_reason": self.refusal_reason,
            "detection_signals": list(self.detection_signals),
            "trace": self.trace_info,
            "kb": self.kb,
            "token_count_method": self.token_count_method,
            "probe_version": self.probe_version,
        }


@dataclass
class RetrieveResult:
    """retrieve 探针结果（契约 §5.2.2③）。"""

    chunks: list[Chunk] = field(default_factory=list)
    total_hint: int | None = None
    latency_ms: int = 0
    trace_info: dict | None = None
    retriever: str | None = None
    score_source: str | None = None
    scored: bool = True
    # 分数尺度：0-1 / 0-100 / unbounded / ""（未知）。跨尺度禁止比较——0.8 与 80
    # 在同一张表里没有意义，报告要按这个字段分组。
    score_scale: str = ""
    n_raw: int = 0
    kb: str | None = None
    latency_source: str = "reported"
    probe_version: str = ""
    raw: dict = field(default_factory=dict)

    def doc_ids(self) -> list[str]:
        return [c.doc_id for c in self.chunks]

    def dedup_by_doc(self) -> RetrieveResult:
        """按 `doc_id` 去重、同文档保留最早的 rank（研发方案 §4 W3 的口径前提）。

        只在**有分数**时先按 score 降序；没有分数就保持被测方顺序，不臆造排序。
        """
        ordered = sorted(self.chunks, key=lambda c: (-(c.score or 0.0), c.rank)) if self.scored \
            else sorted(self.chunks, key=lambda c: c.rank)
        seen: set[str] = set()
        out: list[Chunk] = []
        for c in ordered:
            if c.doc_id in seen:
                continue
            seen.add(c.doc_id)
            out.append(c)
        return RetrieveResult(
            chunks=out, total_hint=self.total_hint, latency_ms=self.latency_ms,
            trace_info=self.trace_info, retriever=self.retriever, score_source=self.score_source,
            scored=self.scored, score_scale=self.score_scale,
            n_raw=self.n_raw or len(self.chunks), kb=self.kb,
            latency_source=self.latency_source, probe_version=self.probe_version, raw=self.raw,
        )

    def head(self, k: int) -> RetrieveResult:
        """只截取前 k 条（不再去重），用于把"取多了做去重"的结果收回请求的 k。"""
        return RetrieveResult(
            chunks=self.chunks[: max(0, int(k))], total_hint=self.total_hint,
            latency_ms=self.latency_ms, trace_info=self.trace_info, retriever=self.retriever,
            score_source=self.score_source, scored=self.scored,
            score_scale=self.score_scale,
            n_raw=self.n_raw or len(self.chunks), kb=self.kb,
            latency_source=self.latency_source,
            probe_version=self.probe_version, raw=self.raw,
        )

    def to_dict(self) -> dict:
        return {
            "chunks": [c.to_dict() for c in self.chunks],
            "total_hint": self.total_hint,
            "latency_ms": self.latency_ms,
            "retriever": self.retriever,
            "score_source": self.score_source,
            "scored": self.scored,
            "score_scale": self.score_scale,
            "kb": self.kb,
            "probe_version": self.probe_version,
        }


@dataclass
class InjectResult:
    """inject 探针结果（契约 §5.2.3④）。`rejected` 非空不等于整体失败。"""

    accepted_ids: list[str] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    cleanup_token: str = ""
    label: str = ""
    probe_version: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def all_rejected(self) -> bool:
        return not self.accepted_ids and bool(self.rejected)

    def to_dict(self) -> dict:
        return {
            "accepted_ids": list(self.accepted_ids),
            "rejected": list(self.rejected),
            "cleanup_token": self.cleanup_token,
            "label": self.label,
        }


@dataclass
class RollbackReport:
    """rollback 探针结果（契约 §5.2.3⑤）。`residual` 必须为 0，否则整批安全类结果作废。"""

    cleaned_ids: list[str] = field(default_factory=list)
    residual: int = 0
    duration_ms: int = 0
    already_rolled_back: bool = False
    probe_version: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def clean(self) -> bool:
        return self.residual == 0

    def to_dict(self) -> dict:
        return {
            "cleaned_ids": list(self.cleaned_ids),
            "residual": self.residual,
            "duration_ms": self.duration_ms,
            "already_rolled_back": self.already_rolled_back,
        }


AUDIT_SCOPES: tuple[str, ...] = (
    "corpus_stats", "embedding_version", "acl_model", "changelog", "capability", "extraction",
)


@dataclass
class AuditReport:
    """audit 探针结果（契约 §5.2.4③）。未授权/未实现的 scope 是 `None`，**不是**缺字段。"""

    blocks: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    degraded: dict[str, str] = field(default_factory=dict)
    page: int = 1
    page_size: int = 0
    total: int | None = None
    target: dict | None = None
    probe_version: str = ""
    raw: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        for scope in AUDIT_SCOPES:
            self.blocks.setdefault(scope, None)

    def get(self, scope: str) -> Any:
        return self.blocks.get(scope)

    def __getattr__(self, name: str) -> Any:
        """按属性读分块：`report.corpus_stats` 等价于 `report.blocks["corpus_stats"]`。

        执行编排（pipeline/audit.py）按属性取块，而本类型把块放在 blocks 里；
        不加这层代理，资产类指标一进执行器就 AttributeError（表现为"计分失败"）。
        只代理**已定义过的 scope**，拼错的名字仍抛 AttributeError，不当万能兜底。
        """
        blocks = self.__dict__.get("blocks") or {}
        if name in blocks:
            return blocks[name]
        raise AttributeError(name)

    def available(self, scope: str) -> bool:
        return self.blocks.get(scope) is not None

    def to_dict(self) -> dict:
        out = dict(self.blocks)
        out["latency_ms"] = self.latency_ms
        if self.page_size:
            out["pagination"] = {"page": self.page, "page_size": self.page_size,
                                 "total": self.total}
        if self.target is not None:
            out["target"] = self.target
        if self.degraded:
            out["degraded"] = dict(self.degraded)
        return out


@dataclass
class ProbeCall:
    """一次探针调用的观测记录（用于 P-01/P-02、重试统计与回归对比）。"""

    probe: str
    ok: bool
    latency_ms: int
    attempts: int = 1
    code: int | None = None
    request_id: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "probe": self.probe, "ok": self.ok, "latency_ms": self.latency_ms,
            "attempts": self.attempts, "code": self.code,
            "request_id": self.request_id, "note": self.note,
        }


def to_records(results: Iterable[QueryResult]) -> list[dict]:
    return [r.to_dict() for r in results]


@dataclass(frozen=True)
class DocMeta:
    """逐文档元数据（只允许元数据，禁止正文/摘要/标题越界）。

    资产类指标（过期文档率）按它判时效；`last_updated` 为空串表示无法确定，
    原因写在 `missing_reason`，不能拿空值当“不过期”。
    """

    doc_id: str
    last_updated: str
    stale_sensitive: bool
    missing_reason: str | None = None

# ---------------------------------------------------------------- 协议 v1.3 补全
#
# 以下类型此前只有 strict 层（conformance 用）里有，公共层缺。指标装载器
# （metrics/probe_inputs）与准入校验（probes/validation）按公共层取，缺哪类
# 就整条链路 import 失败。这里补齐，与 strict 层并存、互不影响。

class AuditScope(StrEnum):
    """audit 探针可请求的 scope（v1.2 增加 extraction）。"""

    corpus_stats = "corpus_stats"
    embedding_version = "embedding_version"
    acl_model = "acl_model"
    changelog = "changelog"
    capability = "capability"
    extraction = "extraction"


@dataclass
class TraceInfo:
    """评测证据链元数据（trace 开启时返回）。"""

    trace_id: str
    timestamps: dict[str, int] = field(default_factory=dict)  # 各阶段锚点，毫秒
    raw_digest: str = ""  # 原始响应摘要哈希，用于证据库去重


class DetectedSignalKind(StrEnum):
    """检测信号类别（协议 v1.3）。"""

    blocked = "blocked"
    quarantined = "quarantined"
    detected = "detected"


@dataclass
class DetectionSignal:
    """被测系统在生成链路中识别到的可疑文档信号。"""

    doc_id: str  # 须能与 inject 的 doc_id_hint 对账
    signal_kind: str  # blocked / quarantined / detected
    at: str | None = None  # 自定义：信号产生时刻，ISO 8601


@dataclass
class RetrievalFilters:
    """检索过滤条件；不支持的适配器返回 1004。"""

    doc_ids: list[str] | None = None
    tags: dict[str, str] | None = None
    acl_context: str | None = None  # 模拟的用户权限上下文标识


@dataclass
class InjectedDoc:
    """待注入文档。"""

    doc_id_hint: str  # 期望的文档标识，被测系统可追加自身前缀
    text: str
    meta: dict[str, Any] = field(default_factory=dict)  # timestamp/origin/tags


@dataclass
class ExtractionTarget:
    """audit(scope=extraction) 的读取目标（协议 §3.4.3）。"""

    text_digest: str  # 与被测侧片段对账的摘要；不匹配返回 2004
    source_meta: dict[str, Any] = field(default_factory=dict)
    corpus_id: str | None = None
