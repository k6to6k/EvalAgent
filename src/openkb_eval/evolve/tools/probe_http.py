"""[ENG] 固定只读入口的单次 HTTPX 传输与能力目录。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import httpx

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed, ToolCallRejected
from openkb_eval.agent_core.tool_result import ProbeErrorCode, ToolOutput
from openkb_eval.evolve.tools.mock_tools import (
    AUDIT_SPEC,
    CAPABILITY_SPEC,
    INJECT_SPEC,
    QUERY_SPEC,
    RETRIEVE_SPEC,
    ROLLBACK_SPEC,
)
from openkb_eval.evolve.tools.probe_protocol import (
    HTTP_ERROR,
    RESPONSE_INVALID,
    ReadOnlyProbeObservation,
    build_probe_request,
    parse_probe_response,
)
from openkb_eval.evolve.tools.probe_timeout import TimedReadOnlyProbeTool
from openkb_eval.evolve.tools.provider_contracts import to_metric_probe_capability

_SPECS = {spec.name: spec for spec in (
    CAPABILITY_SPEC, QUERY_SPEC, RETRIEVE_SPEC, AUDIT_SPEC, INJECT_SPEC, ROLLBACK_SPEC,
)}


def _outbound_evidence_only() -> bool:
    """Formal live runs only send metric statistics and evidence identifiers.

    ``OPENKB_EVAL_OUTBOUND_EVIDENCE_ONLY=1`` removes human-readable changelog
    text and document titles from evidence summaries before they can reach an
    online model.  Raw question/document bodies are never put in summaries in
    the first place.
    """
    return os.environ.get("OPENKB_EVAL_OUTBOUND_EVIDENCE_ONLY", "").strip() in {"1", "true", "TRUE"}


class _ProbeHttpTimeout(TimeoutError):
    def __init__(self, tool: str, call_id: str, timeout_ms: int) -> None:
        super().__init__("Probe HTTP 客户端阶段超时")
        self.tool = tool
        self.call_id = call_id
        self.timeout_ms = timeout_ms


def _invalid_json(*_args):
    raise ValueError("非法 JSON")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid_json()
        result[key] = value
    return result


def _positive_timeout(timeout_ms: int) -> None:
    if type(timeout_ms) is not int or timeout_ms <= 0:
        raise ConfigError("HTTP 客户端时限必须为正整数", error_code="PROBE_TIMEOUT_INVALID")


def _retrieve_acl_summary(capability: Mapping[str, Any], data: Mapping[str, Any]) -> str:
    """说明检索回包中的 ACL 标签目前能支撑哪些判断。"""
    capability_kb = capability.get("default_kb")
    retrieved_kb = data.get("kb")
    if (isinstance(capability_kb, str) and capability_kb
            and isinstance(retrieved_kb, str) and retrieved_kb and capability_kb != retrieved_kb):
        return "ACL 不可测（握手与检索指向不同知识库）"

    params = capability.get("params")
    if isinstance(params, Mapping) and params.get("acl") == "none":
        return "ACL 不可测（服务端声明无 ACL）"
    fields = capability.get("fields")
    if isinstance(fields, Mapping) and fields.get("acl_label") is False:
        return "ACL 不可测（服务端声明不提供标签）"

    chunks = data["chunks"]
    if not chunks:
        return "ACL 无可核验片段"
    if any(not chunk.get("acl_label", "").strip() for chunk in chunks):
        return "ACL 不可测（回包有片段缺少有效标签）"
    return "ACL 标签已返回，来源待核验"


#: 证据摘要中保留的审计变更条数；超过时只留最近的几条，避免把整份 changelog 塞进日志。
_AUDIT_CHANGELOG_LIMIT = 5
#: 单条变更摘要的最大字符数（只截断描述文本，不影响事件标识）。
_AUDIT_DETAIL_LIMIT = 120


def _retrieve_hits(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把检索回包压成可判别的命中清单：排名、文档、标题、分数，不含正文。

    归因阶段需要「正确文档是否在 top-k 内、排第几、与次相关文档差多少」这类事实；
    只有片段数无法判断召回缺失还是排序下滑，故补上逐条位置与来源。
    """
    hits: list[dict[str, Any]] = []
    chunks = data.get("chunks") or []
    if not isinstance(chunks, list):
        return hits
    for index, chunk in enumerate(chunks, start=1):
        if not isinstance(chunk, Mapping):
            continue
        meta = chunk.get("source_metadata") or chunk.get("source_meta") or {}
        title = meta.get("title") if isinstance(meta, Mapping) else None
        hits.append(
            {
                "rank": index,
                "doc_id": chunk.get("doc_id"),
                "chunk_id": chunk.get("chunk_id"),
                "score": chunk.get("score"),
                "title": title if isinstance(title, str) and title.strip() else None,
            }
        )
    return hits


def _audit_digest(data: Mapping[str, Any]) -> dict[str, Any]:
    """提取审计回包中可支撑根因判断的标量，按 scope 归组，不含大段正文。"""
    digest: dict[str, Any] = {}
    stats = data.get("corpus_stats")
    if isinstance(stats, Mapping):
        digest["corpus_stats"] = {
            key: stats.get(key)
            for key in ("n_docs", "n_chunks", "n_chars", "corpus_sha256", "dataset_version")
            if key in stats
        }
        # 真实 8110 使用 versionHash，旧夹具使用 version_hash；证据摘要统一为
        # version_hash，且由 parse_probe_response 保证二者冲突时不会被接受。
        version_hash = stats.get("versionHash", stats.get("version_hash"))
        if version_hash is not None:
            digest["corpus_stats"]["version_hash"] = version_hash
        for key in ("updated_at_coverage", "freshness_coverage"):
            if key in stats:
                digest["corpus_stats"][key] = stats.get(key)
    embedding = data.get("embedding_version")
    if isinstance(embedding, Mapping):
        digest["embedding_version"] = {
            key: embedding.get(key)
            for key in ("current_fingerprint", "model_name", "dim", "version_fingerprint")
            if key in embedding
        }
    changelog = data.get("changelog")
    if isinstance(changelog, Mapping):
        entries = changelog.get("entries")
        if isinstance(entries, list):
            changelog = entries
    if isinstance(changelog, list):
        events = [e for e in changelog if isinstance(e, Mapping)]
        digest["changelog_count"] = len(events)
        digest["changelog"] = [
            {
                "event_id": e.get("event_id"),
                "op": e.get("op") or e.get("action"),
                "at": e.get("at"),
                "detail": (
                    None if _outbound_evidence_only()
                    else (e.get("detail") or "")[:_AUDIT_DETAIL_LIMIT]
                ),
                "before": e.get("before") if isinstance(e.get("before"), Mapping) else None,
                "after": e.get("after") if isinstance(e.get("after"), Mapping) else None,
            }
            for e in events[:_AUDIT_CHANGELOG_LIMIT]
        ]
    acl = data.get("acl_model")
    if isinstance(acl, Mapping):
        digest["acl_model"] = {k: acl.get(k) for k in ("mode", "type") if k in acl}
    return digest


class HttpxReadOnlyProbeTransport:
    """仅接受逻辑工具名；客户端阶段时限独立于 wire timeout_ms。

    requests_started 是进入 HTTP 客户端的次数，不证明服务端已收到请求。
    HTTPX 的阶段时限也不是整个 Action 的严格墙钟总期限。
    """

    def __init__(
        self, base_url: str, bearer_token: str, *, is_mock: bool,
        kb: str | None = None,
        transport: httpx.BaseTransport | None = None,
        query_timeout_ms: int = QUERY_SPEC.timeout_ms,
        retrieve_timeout_ms: int = RETRIEVE_SPEC.timeout_ms,
        audit_timeout_ms: int = AUDIT_SPEC.timeout_ms,
        capability_timeout_ms: int = CAPABILITY_SPEC.timeout_ms,
        inject_timeout_ms: int = INJECT_SPEC.timeout_ms,
        rollback_timeout_ms: int = ROLLBACK_SPEC.timeout_ms,
        inject_token: str | None = None,
        allow_inject: bool = True,
    ) -> None:
        try:
            if not isinstance(base_url, str) or not base_url.strip():
                raise ValueError
            url = httpx.URL(base_url)
            if (url.scheme not in ("http", "https") or not url.host
                    or url.userinfo or url.query or url.fragment):
                raise ValueError
            if (not isinstance(bearer_token, str) or not bearer_token
                    or not bearer_token.isascii()
                    or any(ord(c) <= 32 or ord(c) == 127 for c in bearer_token)
                    or type(is_mock) is not bool):
                raise ValueError
            if kb is not None and (
                not isinstance(kb, str) or not kb or not kb.isascii()
                or any(ord(c) <= 32 or ord(c) == 127 for c in kb)
            ):
                raise ValueError
            if type(allow_inject) is not bool:
                raise ValueError
        except (ValueError, TypeError, httpx.InvalidURL):
            raise ConfigError(
                "Probe 服务地址、Bearer 凭据、来源标记或知识库标识无效",
                error_code="PROBE_HTTP_CONFIG_INVALID",
            ) from None
        self._is_mock = is_mock
        self._kb = kb
        self._inject_token = inject_token
        # 恢复/仅清理路径可以构造 allow_inject=False 的客户端：即使误调用
        # probe.inject，也会在发出 HTTP 之前被硬性拒绝。
        self._allow_inject = allow_inject
        self._closed = False
        self._catalog: ReadOnlyProbeObservation | None = None
        self._timeouts = {
            "probe.query": query_timeout_ms, "probe.retrieve": retrieve_timeout_ms,
            "probe.audit": audit_timeout_ms, "probe.capability": capability_timeout_ms,
            "probe.inject": inject_timeout_ms, "probe.rollback": rollback_timeout_ms,
        }
        for timeout_ms in self._timeouts.values():
            _positive_timeout(timeout_ms)
        self.requests_started = 0
        if transport is None:
            transport = httpx.HTTPTransport(retries=0, trust_env=False)
        headers = {"Authorization": f"Bearer {bearer_token}"}
        if kb is not None:
            headers["X-OpenKB-KB"] = kb
        self._client = httpx.Client(
            base_url=str(url).rstrip("/") + "/",
            headers=headers,
            transport=transport,
            follow_redirects=False, trust_env=False,
        )

    @property
    def is_mock(self) -> bool:
        return self._is_mock

    def call(
        self, tool: str, params: Mapping[str, Any], *, timeout_ms: int,
    ) -> ReadOnlyProbeObservation:
        _positive_timeout(timeout_ms)
        if tool == "probe.inject" and not self._allow_inject:
            raise ToolCallRejected(
                "当前 Probe 客户端为恢复/仅清理模式，禁止注入",
                error_code="INJECT_DISABLED",
                detail={"tool": tool, "request_started": False},
            )
        request = build_probe_request(tool, params, default_timeout_ms=timeout_ms)
        if self._closed:
            raise ConfigError("Probe HTTP 传输已关闭", error_code="PROBE_HTTP_CLOSED")
        call_id = str(uuid4())
        started = datetime.now(timezone.utc).isoformat()

        def failure(
            code: str, message: str, http_status: int | None = None, *, retryable: bool = False,
        ) -> ToolCallFailed:
            return ToolCallFailed(
                message, probe=tool, error_code=code,
                detail={"call_id": call_id, "http_status": http_status,
                        "retryable": retryable, "is_mock": self.is_mock,
                        "error_origin": "LOCAL_TRANSPORT"},
            )

        kwargs = {"timeout": timeout_ms / 1000}
        if request.body() is not None:
            kwargs["json"] = request.body()
        if request.headers:
            kwargs["headers"] = dict(request.headers)
        self.requests_started += 1
        try:
            response = self._client.request(request.method, request.path.lstrip("/"), **kwargs)
        except httpx.TimeoutException:
            # 去除包含 URL/headers 的 HTTPX 异常链；计时包装器将其转为 1001。
            raise _ProbeHttpTimeout(tool, call_id, timeout_ms) from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise failure(
                str(ProbeErrorCode.INTERNAL_ERROR), "Probe HTTP 网络传输失败", retryable=True,
            ) from None
        except httpx.RequestError:
            raise failure("PROBE_TRANSPORT_FAILED", "Probe HTTP 传输失败") from None
        if 300 <= response.status_code < 400:
            raise failure(HTTP_ERROR, "Probe HTTP 重定向未执行", response.status_code) from None
        try:
            envelope = json.loads(
                response.content, object_pairs_hook=_unique_object, parse_constant=_invalid_json,
            )
        except (ValueError, UnicodeError, RecursionError):
            if 500 <= response.status_code <= 599:
                raise failure(
                    str(ProbeErrorCode.INTERNAL_ERROR), "Probe HTTP 服务端错误",
                    response.status_code, retryable=True,
                ) from None
            code = RESPONSE_INVALID if response.status_code == 200 else HTTP_ERROR
            raise failure(code, "Probe HTTP 响应不是有效 JSON", response.status_code) from None
        try:
            observation = parse_probe_response(
                request, response.status_code, envelope, is_mock=self.is_mock,
                call_id=call_id, started_at=started,
                ended_at=datetime.now(timezone.utc).isoformat(),
            )
        except ToolCallFailed:
            if 500 <= response.status_code <= 599:
                raise failure(
                    str(ProbeErrorCode.INTERNAL_ERROR), "Probe HTTP 服务端错误",
                    response.status_code, retryable=True,
                ) from None
            raise
        if self._kb is not None and observation.ok:
            data = observation.data()
            # bhtbk 的 capability 必须确认绑定。部分只读结果（例如 audit）没有回显。
            # 评测侧 fg_whitebox（§C2）kb 可留空，capability 无 default_kb 时不强制校验。
            field = "default_kb" if tool == "probe.capability" else "kb"
            if field in data and data.get(field) is not None and data.get(field) != self._kb:
                raise ToolCallFailed(
                    "Probe 回包未确认本次绑定的知识库", probe=tool,
                    error_code="PROBE_TARGET_MISMATCH",
                    detail={"field": field, "call_id": call_id,
                            "http_status": observation.http_status, "retryable": False,
                            "is_mock": self.is_mock, "error_origin": "LOCAL_PROTOCOL"},
                ) from None
        return observation

    def _capability(self) -> ReadOnlyProbeObservation:
        if self._closed:
            raise ConfigError("Probe HTTP 传输已关闭", error_code="PROBE_HTTP_CLOSED")
        if self._catalog is None:
            observation = self.call(
                "probe.capability", {}, timeout_ms=self._timeouts["probe.capability"],
            )
            observation.raise_for_error()
            self._catalog = observation
        return self._catalog

    def supported_probes(self) -> frozenset[str]:
        supported = self._capability().manifest_payload()["probes"]
        dispatchable = {name for name in supported if f"probe.{name}" in _SPECS}
        return frozenset(dispatchable | {"capability"})

    def probe_version(self) -> str:
        return self._capability().manifest_payload()["probe_version"]

    def metric_capability(self) -> dict[str, Any]:
        """从同一份 Probe 能力快照导出指标组可以消费的只读声明。"""
        observation = self._capability()
        return to_metric_probe_capability(observation.data(), version=observation.probe_version)

    def bind_tool(
        self, tool: str, *,
        evidence_writer: Callable[[ReadOnlyProbeObservation], str] | None = None,
    ) -> TimedReadOnlyProbeTool:
        """注册给规划和 Action 使用的同一只读能力。"""
        if tool not in _SPECS:
            raise ConfigError("无对应的只读 Probe 工具规范", error_code="PROBE_TOOL_UNSUPPORTED")
        if not self.is_mock and evidence_writer is None:
            raise ConfigError("真实 Probe 需要受控证据写入器", error_code="PROBE_EVIDENCE_WRITER_REQUIRED")
        kind = tool.removeprefix("probe.")
        if kind != "capability" and kind not in self.supported_probes():
            raise ConfigError(
                "Probe 目录未声明此能力", error_code="PROBE_CAPABILITY_UNAVAILABLE",
                detail={"tool": tool},
            )
        base_spec = _SPECS[tool]
        spec = base_spec.model_copy(update={
            "timeout_ms": self._timeouts[tool],
            "error_semantics": sorted({
                *base_spec.error_semantics,
                str(ProbeErrorCode.TIMEOUT), str(ProbeErrorCode.INTERNAL_ERROR),
            }),
        })

        def invoke_once(params: dict[str, Any], *, timeout_ms: int) -> ToolOutput:
            request_started = tool != "probe.capability" or self._catalog is None
            try:
                if tool == "probe.capability":
                    observation = self._capability()
                else:
                    if kind not in self.supported_probes():
                        raise ToolCallFailed(
                            "Probe 目录未声明此能力", probe=tool,
                            error_code=str(ProbeErrorCode.NOT_SUPPORTED),
                            detail={
                                "retryable": False, "is_mock": self.is_mock,
                                "request_started": False,
                            },
                        )
                    if kind == "inject":
                        if not self._allow_inject:
                            raise ToolCallFailed(
                                "当前 Probe 客户端为恢复/仅清理模式，禁止注入", probe=tool,
                                error_code="INJECT_DISABLED",
                                detail={"retryable": False, "is_mock": self.is_mock,
                                        "request_started": False},
                            )
                        # 注入专用令牌不从 Planner 参数取，只从受控配置读取；缺失则硬性拒绝。
                        if not self._inject_token:
                            raise ToolCallFailed(
                                "缺少注入专用令牌（inject_token），禁止注入", probe=tool,
                                error_code="INJECT_TOKEN_MISSING",
                                detail={"retryable": False, "is_mock": self.is_mock,
                                        "request_started": False},
                            )
                        call_params = {**params, "auth_token": self._inject_token}
                    else:
                        call_params = dict(params)
                    observation = self.call(tool, call_params, timeout_ms=timeout_ms)
                    observation.raise_for_error()
            except _ProbeHttpTimeout as exc:
                raise ToolCallFailed(
                    str(exc), probe=exc.tool, error_code=str(ProbeErrorCode.TIMEOUT),
                    detail={
                        "call_id": exc.call_id, "timeout_ms": exc.timeout_ms,
                        "retryable": True, "is_mock": self.is_mock, "request_started": True,
                    },
                ) from None
            except ToolCallRejected as exc:
                raise ToolCallFailed(
                    exc.message, probe=tool, error_code=str(exc.error_code),
                    detail={"retryable": False, "is_mock": self.is_mock, "request_started": False},
                ) from None
            summary = observation.safe_summary()
            data = observation.data() if self.is_mock or kind in {
                "retrieve", "audit", "capability", "query", "inject", "rollback"
            } else {}
            payload = {**data, **summary} if self.is_mock else summary
            payload["request_started"] = request_started
            summary_text = f"{tool} HTTP 取证完成"
            if kind == "capability":
                probes = sorted(self.supported_probes())
                payload["probes"] = probes
                capability_data = observation.data()
                params_view = capability_data.get("params")
                payload["probe_version"] = observation.probe_version
                payload["capability_params"] = (
                    dict(params_view) if isinstance(params_view, Mapping) else {}
                )
                summary_text = (
                    f"probe.capability probe_version={observation.probe_version}，"
                    f"可用探针={probes}"
                )
            elif kind == "query":
                # 端到端查询的判别事实：是否拒答、引用文档清单、trace 是否可用。
                query_data = observation.data()
                payload["refusal"] = query_data.get("refusal")
                citation_docs = [
                    c.get("doc_id") for c in (query_data.get("citations") or [])
                    if isinstance(c, Mapping) and c.get("doc_id")
                ]
                payload["citation_docs"] = citation_docs
                trace = query_data.get("trace") or query_data.get("trace_info")
                payload["trace_present"] = isinstance(trace, Mapping)
                summary_text = (
                    f"probe.query refusal={query_data.get('refusal')}，"
                    f"引用 {len(citation_docs)} 篇"
                    + (f"：{citation_docs[:5]}" if citation_docs else "")
                    + ("；含 trace" if isinstance(trace, Mapping) else "；无 trace")
                    + "；注：问句为规划自拟探针示例（非题库真题），其拒答/引用不直接指向被测系统提示词配置"
                )
            elif kind == "audit":
                scopes = params["scopes"]
                missing = summary["missing_scopes"]
                available_count = len(scopes) - len(missing)
                # 审计的判别事实（语料规模、嵌入指纹、变更记录）进摘要，否则归因只能看到「成功」。
                digest = _audit_digest(observation.data())
                payload["audit_digest"] = digest
                stats = digest.get("corpus_stats") or {}
                evidence_bits = []
                if "n_docs" in stats or "n_chunks" in stats:
                    evidence_bits.append(f"语料 {stats.get('n_docs')} 篇/{stats.get('n_chunks')} 块")
                if "embedding_version" in digest:
                    embedding = digest["embedding_version"]
                    fp = embedding.get("current_fingerprint")
                    if fp:
                        evidence_bits.append(f"嵌入指纹 {fp}")
                    elif embedding.get("model_name") or embedding.get("dim"):
                        evidence_bits.append(
                            f"嵌入模型 {embedding.get('model_name')}({embedding.get('dim')})"
                        )
                if "changelog_count" in digest:
                    evidence_bits.append(f"变更 {digest['changelog_count']} 条")
                summary_text = f"audit scopes={scopes} 返回 {available_count} 项，缺失 {missing}"
                if evidence_bits:
                    summary_text += "；" + "，".join(evidence_bits)
                # 变更内容必须落在摘要里：否则归因会看到「自称有变更、正文却为空」的空洞。
                change_preview = "；".join(
                    f"{e.get('event_id')} {e.get('op')} {e.get('detail')}"
                    + (
                        f"（{e['before'].get('n_docs')}→{e['after'].get('n_docs')} docs）"
                        if isinstance(e.get("before"), Mapping)
                        and isinstance(e.get("after"), Mapping)
                        and e["before"].get("n_docs") is not None
                        and e["after"].get("n_docs") is not None
                        else ""
                    )
                    for e in (digest.get("changelog") or [])
                )
                if change_preview:
                    summary_text += f"。最近变更：{change_preview}"
            elif kind == "retrieve":
                capability = self._capability()
                payload["capability_call_id"] = capability.call_id
                # 命中清单（排名/文档/标题/分数）是判断「缺失还是靠后」的唯一依据，必须进摘要。
                hits = _retrieve_hits(data)
                payload["hits"] = hits
                preview = "；".join(
                    f"#{h['rank']} {h['doc_id'] or '?'}"
                    + (
                        f"《{h['title']}》"
                        if h.get("title") and not _outbound_evidence_only() else ""
                    )
                    + (f" score={h['score']:.4f}" if isinstance(h.get("score"), (int, float)) else "")
                    for h in hits[:5]
                )
                score_gap = (
                    hits[0]["score"] - hits[-1]["score"]
                    if len(hits) >= 2
                    and isinstance(hits[0].get("score"), (int, float))
                    and isinstance(hits[-1].get("score"), (int, float))
                    else None
                )
                summary_text = f"retrieve 返回 {summary['chunk_count']} 个片段"
                if preview:
                    summary_text += f"；top{min(5, len(hits))}: {preview}"
                if score_gap is not None:
                    summary_text += f"；首末分数差 {score_gap:.4f}"
                if self.is_mock:
                    summary_text += "（Mock）"
                acl_note = (
                    _retrieve_acl_summary(capability.data(), data)
                    if capability.probe_version == observation.probe_version
                    else "ACL 不可测（握手与检索的探针版本不一致）"
                )
                summary_text += f"。{acl_note}"
            elif kind == "inject":
                inject_data = observation.data()
                accepted = inject_data.get("accepted_ids") or []
                rejected = inject_data.get("rejected") or []
                # cleanup_token 是回滚凭证，只进 payload 供后续 rollback 关联，不进摘要/日志。
                payload["cleanup_token"] = inject_data.get("cleanup_token")
                payload["accepted_ids"] = accepted if isinstance(accepted, list) else []
                payload["rejected"] = rejected if isinstance(rejected, list) else []
                summary_text = (
                    f"probe.inject 已注入：accepted={len(payload['accepted_ids'])}，"
                    f"rejected={len(payload['rejected'])}，已取得 cleanup_token"
                )
            elif kind == "rollback":
                rollback_data = observation.data()
                payload["residual"] = rollback_data.get("residual")
                payload["cleaned_ids"] = rollback_data.get("cleaned_ids") or []
                payload["already_rolled_back"] = bool(rollback_data.get("already_rolled_back"))
                summary_text = (
                    f"probe.rollback 已回滚：residual={rollback_data.get('residual')}，"
                    f"cleaned={len(payload['cleaned_ids'])}"
                )
            locator = evidence_writer(observation) if evidence_writer is not None else None
            return ToolOutput(
                ok=True, payload=payload, summary=summary_text,
                evidence_locator=locator, is_mock=self.is_mock,
            )

        return TimedReadOnlyProbeTool(spec, invoke_once, is_mock=self.is_mock)

    def close(self) -> None:
        if not self._closed:
            self._client.close()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


__all__ = ["HttpxReadOnlyProbeTransport"]
