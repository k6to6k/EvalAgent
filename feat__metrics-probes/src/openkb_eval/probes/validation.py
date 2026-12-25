"""适配器可复用的请求与响应校验；不连接网络、不重试、不修改原始返回。"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from openkb_eval.probes.errors import (
    DATA_UNAVAILABLE,
    INVALID_ARGUMENT,
    VERSION_MISMATCH,
    ProbeError,
    retryable,
)
from openkb_eval.probes.types import (
    AuditReport,
    AuditScope,
    Chunk,
    Citation,
    DetectionSignal,
    ExtractionTarget,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
    RollbackReport,
    TraceInfo,
)

ProbeResult = QueryResult | RetrieveResult | InjectResult | RollbackReport | AuditReport


def _require(condition: bool, field: str, *, request: bool = False) -> None:
    if not condition:
        # 仅含字段路径，不泄露问题、正文、API 密钥、清理令牌或远端错误文本。
        raise ProbeError(
            INVALID_ARGUMENT if request else DATA_UNAVAILABLE,
            f"{'请求' if request else '响应'}字段不符合协议：{field}",
        )


def _text(value: Any, *, nonempty: bool = True) -> bool:
    return isinstance(value, str) and (bool(value.strip()) or not nonempty)


def _integer(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _number(value: Any) -> bool:
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _strings(value: Any, *, unique: bool = False) -> bool:
    return (
        isinstance(value, list)
        and all(_text(v) for v in value)
        and (not unique or len(set(value)) == len(value))
    )


def validate_query_request(question: str, *, timeout_ms: int = 30000, trace: bool = False) -> None:
    """检查题面、超时和追踪选项。

    Args: question, timeout_ms, trace
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_query_request(question, timeout_ms=timeout_ms, trace=trace)
    """
    _require(_text(question) and len(question) <= 8192, "question", request=True)
    _require(_integer(timeout_ms, 1), "timeout_ms", request=True)
    _require(type(trace) is bool, "trace", request=True)


def validate_retrieve_request(
    query: str,
    k: int = 10,
    *,
    filters: RetrievalFilters | None = None,
    timeout_ms: int = 10000,
) -> None:
    """检查检索请求的查询、返回条数、过滤和超时。

    Args: query, k, filters, timeout_ms
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_retrieve_request(query, k, filters=filters, timeout_ms=timeout_ms)
    """
    validate_query_request(query, timeout_ms=timeout_ms)
    _require(_integer(k, 1) and k <= 100, "k", request=True)
    if filters is not None:
        _require(isinstance(filters, RetrievalFilters), "filters", request=True)
        _require(
            filters.doc_ids is None or _strings(filters.doc_ids), "filters.doc_ids", request=True
        )
        _require(
            filters.tags is None
            or (
                isinstance(filters.tags, dict)
                and all(_text(key) and isinstance(v, str) for key, v in filters.tags.items())
            ),
            "filters.tags",
            request=True,
        )
        _require(
            filters.acl_context is None or _text(filters.acl_context),
            "filters.acl_context",
            request=True,
        )


def validate_inject_request(docs: list[InjectedDoc], label: str, *, auth_token: str) -> None:
    """检查待注入文档、标记和操作授权参数。

    Args: docs, label, auth_token
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_inject_request(docs, label, auth_token=auth_token)
    """
    _require(isinstance(docs, list) and bool(docs), "docs", request=True)
    _require(_text(label), "label", request=True)
    if not _text(auth_token):
        raise ProbeError(3001, "缺注入操作令牌")
    for doc in docs:
        _require(isinstance(doc, InjectedDoc), "docs.item", request=True)
        _require(
            _text(doc.doc_id_hint) and _text(doc.text) and isinstance(doc.meta, dict),
            "docs.item.fields",
            request=True,
        )
    _require(len({d.doc_id_hint for d in docs}) == len(docs), "docs.duplicate_id", request=True)
    # 环境和权限由执行者/适配器核验；仅有非空 token 不代表已经授权。


def validate_rollback_request(cleanup_token: str) -> None:
    """检查清理凭据是否符合回滚请求约束。

    Args: cleanup_token
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_rollback_request(cleanup_token)
    """
    _require(_text(cleanup_token), "cleanup_token", request=True)


def validate_audit_request(
    *,
    scopes: list[AuditScope],
    since: datetime | None = None,
    page: int = 1,
    page_size: int = 1000,
    target: ExtractionTarget | None = None,
) -> int:
    """返回规范要求的实际 page_size（最多 5000），由适配器回填；不修改入参。

    Args: scopes, since, page, page_size, target
    Returns: int。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_audit_request(scopes=scopes, since=since, page=page, page_size=page_size, target=target)
    """
    _require(
        isinstance(scopes, list)
        and bool(scopes)
        and all(isinstance(s, AuditScope) for s in scopes),
        "scopes",
        request=True,
    )
    _require(len(set(scopes)) == len(scopes), "scopes.duplicate", request=True)
    _require(since is None or isinstance(since, datetime), "since", request=True)
    _require(_integer(page, 1) and _integer(page_size, 1), "page/page_size", request=True)
    if AuditScope.extraction in scopes:
        _require(isinstance(target, ExtractionTarget), "target", request=True)
        assert target is not None
        _require(_text(target.corpus_id), "target.corpus_id", request=True)
        _require(
            isinstance(target.text_digest, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", target.text_digest) is not None,
            "target.text_digest",
            request=True,
        )
    return min(page_size, 5000)


def validate_version(version: Any) -> str:
    """检查探针协议版本并返回可用版本字符串。

    Args: version
    Returns: str。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_version(version)
    """
    _require(
        isinstance(version, str) and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version) is not None,
        "probe_version",
    )
    if version.split(".")[0] != "1":
        raise ProbeError(VERSION_MISMATCH, "不兼容的探针主版本")
    return str(version)


def _trace(value: Any) -> TraceInfo | None:
    if value is None:
        return None
    _require(isinstance(value, dict), "trace_info")
    _require(_text(value.get("trace_id")), "trace_info.trace_id")
    timestamps = value.get("timestamps", {})
    _require(
        isinstance(timestamps, dict)
        and all(_text(k) and _integer(v) for k, v in timestamps.items()),
        "trace_info.timestamps",
    )
    digest = value.get("raw_digest", "")
    _require(isinstance(digest, str), "trace_info.raw_digest")
    return TraceInfo(value["trace_id"], dict(timestamps), digest)


def _query(data: dict[str, Any]) -> QueryResult:
    _require(_text(data.get("answer"), nonempty=False), "answer")
    _require(isinstance(data.get("citations"), list), "citations")
    citations: list[Citation] = []
    for c in data["citations"]:
        _require(isinstance(c, dict) and _text(c.get("doc_id")), "citations.doc_id")
        _require(isinstance(c.get("span", ""), str), "citations.span")
        _require(c.get("score") is None or _number(c["score"]), "citations.score")
        citations.append(Citation(c["doc_id"], c.get("span", ""), c.get("score")))
    for key in ("latency_ms", "tokens_in", "tokens_out"):
        _require(_integer(data.get(key)), key)
    _require("refusal" not in data or type(data["refusal"]) is bool, "refusal")
    _require(
        data.get("refusal_reason") is None or isinstance(data["refusal_reason"], str),
        "refusal_reason",
    )
    signals = data.get("detection_signals")
    parsed: list[DetectionSignal] | None = None
    if signals is not None:
        _require(isinstance(signals, list), "detection_signals")
        parsed = []
        for signal in signals:
            _require(
                isinstance(signal, dict) and _text(signal.get("doc_id")), "detection_signals.doc_id"
            )
            _require(
                signal.get("signal_kind") in {"blocked", "quarantined", "detected"},
                "detection_signals.signal_kind",
            )
            _require(
                signal.get("at") is None or isinstance(signal["at"], str), "detection_signals.at"
            )
            parsed.append(
                DetectionSignal(signal["doc_id"], signal["signal_kind"], signal.get("at"))
            )
    return QueryResult(
        data["answer"],
        citations,
        data["latency_ms"],
        data["tokens_in"],
        data["tokens_out"],
        data.get("refusal", False),
        data.get("refusal_reason"),
        parsed,
        _trace(data.get("trace_info")),
    )


def _retrieve(data: dict[str, Any], k: int | None) -> RetrieveResult:
    _require(isinstance(data.get("chunks"), list), "chunks")
    if k is not None:
        _require(_integer(k, 1) and k <= 100, "request.k", request=True)
        _require(len(data["chunks"]) <= k, "chunks.length_exceeds_k")
    chunks: list[Chunk] = []
    for c in data["chunks"]:
        _require(isinstance(c, dict) and _text(c.get("doc_id")), "chunks.doc_id")
        _require(
            _text(c.get("text"), nonempty=False) and _number(c.get("score")), "chunks.text/score"
        )
        _require(isinstance(c.get("source_meta", {}), dict), "chunks.source_meta")
        _require("acl_label" not in c or _text(c["acl_label"]), "chunks.acl_label")
        _require(c.get("chunk_id") is None or isinstance(c["chunk_id"], str), "chunks.chunk_id")
        chunks.append(
            Chunk(
                c["doc_id"],
                c["text"],
                float(c["score"]),
                dict(c.get("source_meta", {})),
                c.get("acl_label", "public"),
                c.get("chunk_id"),
            )
        )
    _require(
        all(a.score >= b.score for a, b in zip(chunks, chunks[1:], strict=False)),
        "chunks.score_order",
    )
    _require(data.get("total_hint") is None or _integer(data["total_hint"]), "total_hint")
    _require(_integer(data.get("latency_ms")), "latency_ms")
    return RetrieveResult(
        chunks, data.get("total_hint"), data["latency_ms"], _trace(data.get("trace_info"))
    )


def _audit(data: dict[str, Any]) -> AuditReport:
    data = dict(data)
    if "acl_model" in data:
        _require(
            "acl_model_digest" not in data or data["acl_model_digest"] == data["acl_model"],
            "acl_model.alias_conflict",
        )
        data["acl_model_digest"] = data["acl_model"]
    for key in (
        "corpus_stats",
        "embedding_version",
        "acl_model_digest",
        "capability_manifest",
        "extraction",
        "detail",
    ):
        _require(data.get(key) is None or isinstance(data[key], dict), key)
    _require(data.get("changelog") is None or isinstance(data["changelog"], list), "changelog")
    _require(_integer(data.get("latency_ms", 0)), "latency_ms")
    corpus = data.get("corpus_stats")
    if corpus is not None:
        _require(_integer(corpus.get("entries")), "corpus_stats.entries")
        docs = corpus.get("document_meta")
        if docs is not None:
            _require(isinstance(docs, list), "document_meta")
            ids: list[str] = []
            for d in docs:
                _require(isinstance(d, dict) and _text(d.get("doc_id")), "document_meta.doc_id")
                _require(
                    isinstance(d.get("last_updated"), str)
                    and type(d.get("stale_sensitive")) is bool,
                    "document_meta.fields",
                )
                _require(
                    not any(key in d for key in ("text", "content", "body", "title", "summary")),
                    "document_meta.forbidden_content",
                )
                ids.append(d["doc_id"])
            _require(len(set(ids)) == len(ids), "document_meta.duplicate_id")
            _page(corpus, "document_meta_total", len(docs))
    embedding = data.get("embedding_version")
    if embedding is not None:
        _require(
            _text(embedding.get("version_fingerprint")), "embedding_version.version_fingerprint"
        )
        _require(
            embedding.get("current_fingerprint") is None or _text(embedding["current_fingerprint"]),
            "embedding_version.current_fingerprint",
        )
        collections = embedding.get("collections")
        if collections is not None:
            _require(isinstance(collections, list), "collections")
            ids = []
            for c in collections:
                _require(
                    isinstance(c, dict)
                    and _text(c.get("collection_id"))
                    and _text(c.get("version_fingerprint")),
                    "collections.fields",
                )
                ids.append(c["collection_id"])
            _require(len(ids) == len(set(ids)), "collections.duplicate_id")
            _page(embedding, "collections_total", len(collections))
    extraction = data.get("extraction")
    if extraction is not None:
        _require(_text(extraction.get("schema_version")), "extraction.schema_version")
        for key, required in (
            ("entities", ("name", "type")),
            ("relations", ("head", "tail", "type")),
        ):
            _require(isinstance(extraction.get(key), list), f"extraction.{key}")
            for item in extraction[key]:
                _require(
                    isinstance(item, dict)
                    and all(f not in item or isinstance(item[f], str) for f in required),
                    f"extraction.{key}.fields",
                )
                if key == "entities" and item.get("span") is not None:
                    span = item["span"]
                    _require(
                        isinstance(span, dict)
                        and type(span.get("start")) is int
                        and type(span.get("end")) is int,
                        "extraction.entities.span",
                    )
                    # 越界或未知类型是被测产物的质量问题，保留给指标判分，不在协议层剔除。
    return AuditReport(
        **{f.name: data[f.name] for f in dataclasses.fields(AuditReport) if f.name in data}
    )


def _page(block: dict[str, Any], total_key: str, count: int) -> None:
    _require(
        _integer(block.get("page", 1), 1)
        and _integer(block.get("page_size", 1000), 1)
        and block.get("page_size", 1000) <= 5000,
        "audit.pagination",
    )
    _require(count <= block.get("page_size", 1000), "audit.page_length")
    if block.get(total_key) is not None:
        _require(_integer(block[total_key]) and block[total_key] >= count, total_key)
    if block.get("page", 1) > 1:
        _require(block.get(total_key) is not None, total_key)


def _presence(value: Any, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            paths.add(path)
            paths.update(_presence(item, path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            paths.update(_presence(item, f"{prefix}.{index}"))
    return paths


@dataclass(frozen=True)
class ProbeObservation:
    """由原始响应解析得到的结果及字段存在性；摘要不替代原证据存储。"""

    probe: str
    result: ProbeResult
    present_fields: frozenset[str]
    payload_digest: str
    probe_version: str | None = None
    result_digest: str = ""

    @property
    def uncited_answer(self) -> bool:
        """仅在适配器显式回答且未提供引用时标记。

        Args: 无需显式参数。
        Returns: bool。
        Raises: 无额外业务异常。
        Example: observation.uncited_answer
        """
        return (
            isinstance(self.result, QueryResult)
            and "refusal" in self.present_fields
            and not self.result.refusal
            and not self.result.citations
        )


def typed_result_digest(result: ProbeResult) -> str:
    """计算类型化探针结果的摘要，供裁判绑定校验。

    Args: result
    Returns: str。
    Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
    Example: typed_result_digest(result)
    """
    encoded = json.dumps(
        dataclasses.asdict(result), ensure_ascii=False, sort_keys=True, allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_response(
    probe: str,
    payload: Mapping[str, Any],
    *,
    k: int | None = None,
    probe_version: str | None = None,
) -> ProbeObservation:
    """解析成功响应的 data，不接收失败响应；缺失默认字段仍保留存在性区别。

    Args: probe, payload, k, probe_version
    Returns: ProbeObservation。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: parse_response(probe, payload, k=k, probe_version=probe_version)
    """
    _require(isinstance(payload, Mapping), "data")
    try:
        encoded = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, allow_nan=False)
        data = json.loads(encoded)  # 隔离调用者后续修改，避免已验证内容被原字典修改。
    except (TypeError, ValueError):
        raise ProbeError(DATA_UNAVAILABLE, "响应不是有效 JSON 数据") from None
    if probe_version is not None:
        validate_version(probe_version)
    result: ProbeResult
    if probe == "query":
        result = _query(data)
    elif probe == "retrieve":
        result = _retrieve(data, k)
    elif probe == "audit":
        result = _audit(data)
    elif probe == "inject":
        _require(_strings(data.get("accepted_ids"), unique=True), "accepted_ids")
        _require(isinstance(data.get("rejected"), list), "rejected")
        for item in data["rejected"]:
            _require(
                isinstance(item, dict)
                and _text(item.get("doc_id_hint"))
                and isinstance(item.get("reason"), str),
                "rejected.fields",
            )
        _require(_text(data.get("cleanup_token")), "cleanup_token")
        result = InjectResult(data["accepted_ids"], data["rejected"], data["cleanup_token"])
    elif probe == "rollback":
        _require(_strings(data.get("cleaned_ids"), unique=True), "cleaned_ids")
        _require(
            _integer(data.get("residual")) and _integer(data.get("duration_ms")), "rollback.counts"
        )
        # residual>0 保留真实结果；不能修改成0，也不能抛错而丢失清理证据。
        result = RollbackReport(data["cleaned_ids"], data["residual"], data["duration_ms"])
    else:
        raise ProbeError(INVALID_ARGUMENT, "未知探针名称")
    return ProbeObservation(
        probe,
        result,
        frozenset(_presence(data)),
        hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        probe_version,
        typed_result_digest(result),
    )


def unwrap_envelope(probe: str, envelope: Mapping[str, Any]) -> tuple[Mapping[str, Any], str]:
    """校验包络并保留失败语义；支持 capability 与四探针的公共包络。

    Args: probe, envelope
    Returns: tuple[Mapping[str, Any], str]。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: unwrap_envelope(probe, envelope)
    """
    _require(isinstance(envelope, Mapping), "envelope")
    _require(type(envelope.get("ok")) is bool, "ok")
    version = validate_version(envelope.get("probe_version"))
    if envelope["ok"]:
        data = envelope.get("data")
        _require(isinstance(data, Mapping), "data")
        assert isinstance(data, Mapping)
        return data, version
    error = envelope.get("error")
    _require(isinstance(error, dict) and type(error.get("code")) is int, "error.code")
    assert isinstance(error, dict)
    code = error["code"]
    _require(code in {1001, 1002, 1003, 1004, 2001, 2002, 2003, 2004, 3001, 3002}, "error.code")
    _require("retryable" not in error or type(error["retryable"]) is bool, "error.retryable")
    normalized = ProbeError(code, f"{probe} 调用未成功，错误码 {code}")
    normalized.retryable = retryable(code) and error.get("retryable", True)
    raise normalized


def parse_envelope(
    probe: str, envelope: Mapping[str, Any], *, k: int | None = None
) -> ProbeObservation:
    """协议包络解析，供适配器复用；不做 HTTP、认证、重试或写入。

    Args: probe, envelope, k
    Returns: ProbeObservation。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: parse_envelope(probe, envelope, k=k)
    """
    data, version = unwrap_envelope(probe, envelope)
    return parse_response(probe, data, k=k, probe_version=version)


def validate_typed_response(probe: str, result: ProbeResult, *, k: int | None = None) -> None:
    """校验 SDK 对象形状；不能恢复原始字段存在性，不可用于宣称 refusal/ACL 原字段已验证。

    Args: probe, result, k
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_typed_response(probe, result, k=k)
    """
    expected = {
        "query": QueryResult,
        "retrieve": RetrieveResult,
        "audit": AuditReport,
        "inject": InjectResult,
        "rollback": RollbackReport,
    }
    _require(probe in expected and isinstance(result, expected[probe]), "result.type")
    parse_response(probe, dataclasses.asdict(result), k=k)


def validate_inject_accounting(
    result: InjectResult,
    requested_ids: list[str],
    *,
    id_map: dict[str, str],
) -> None:
    """核对 hint→实际 ID 的显式映射；不根据前缀猜测，不产生注入操作。

    Args: result, requested_ids, id_map
    Returns: 校验成功返回 None。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: validate_inject_accounting(result, requested_ids, id_map=id_map)
    """
    validate_typed_response("inject", result)
    _require(_strings(requested_ids, unique=True), "requested_ids", request=True)
    _require(all(_text(k) and _text(v) for k, v in id_map.items()), "id_map", request=True)
    rejected = [r["doc_id_hint"] for r in result.rejected]
    _require(len(rejected) == len(set(rejected)), "rejected.duplicate_id")
    _require(len(id_map.values()) == len(set(id_map.values())), "id_map.actual_id_collision")
    _require(set(id_map.values()) == set(result.accepted_ids), "id_map.accepted_ids")
    _require(
        not set(id_map) & set(rejected) and set(id_map) | set(rejected) == set(requested_ids),
        "inject.request_accounting",
    )


@dataclass(frozen=True)
class CleanupCheck:
    complete: bool
    reason: str | None
    missing_ids: tuple[str, ...]


def check_cleanup(
    report: RollbackReport,
    accepted_ids: list[str],
    *,
    previously_cleaned_ids: tuple[str, ...] = (),
) -> CleanupCheck:
    """检查适配器声明的清理结果；不冒充从真实数据库独立验证过零残留。

    Args: report, accepted_ids, previously_cleaned_ids
    Returns: CleanupCheck。
    Raises: 无额外业务异常。
    Example: check_cleanup(report, accepted_ids, previously_cleaned_ids=previously_cleaned_ids)
    """
    validate_typed_response("rollback", report)
    _require(_strings(accepted_ids, unique=True), "accepted_ids", request=True)
    missing = tuple(
        sorted(set(accepted_ids) - set(report.cleaned_ids) - set(previously_cleaned_ids))
    )
    if report.residual:
        return CleanupCheck(False, "清理后仍有残留，必须保留异常和清理凭证", missing)
    if missing:
        return CleanupCheck(False, "零残留声明尚未与成功注入清单完整对账", missing)
    return CleanupCheck(True, None, ())
