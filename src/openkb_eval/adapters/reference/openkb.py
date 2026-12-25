"""OpenKBAdapter：直连 OpenKB 的 `/probe/v1` 四类探针（白盒）。

适配器不重写契约，只做四件事：
  1. 用 `ProbeTransport` 发请求（超时矩阵 / 退避重试 / trace_id / 包络解析都在那一层）。
  2. 把 `data` 折成统一数据类型，并**校验契约不变量**（数量 ≤ k、排名以返回顺序为准、
     cleanup_token 必返、residual 必须 0）——违反就登记协议一致性缺陷，不静默接受。
  3. `retrieve` 的 k 语义由适配器兜住：按 `k × headroom` 去取，再按 `doc_id` 去重
     （同文档保留最早 rank），最后截到 k。这是 M1-01 / nDCG 的口径前提（研发方案 §4 W3）。
  4. 写操作三重闸门：能力清单声明 + 显式令牌 + 落点必须是本地/显式放行的目标。
"""
from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx

from ...core.errors import AuthFailed, NotSupported, ProbeError
from ...probes.base import BaseAdapter, assert_inject_target
from ...probes.capability import CapabilityManifest
from ...probes.transport import ProbeTransport, RetryPolicy, TimeoutMatrix
from ...probes.types import (
    AuditReport,
    Chunk,
    Citation,
    InjectResult,
    QueryResult,
    RetrieveResult,
    RollbackReport,
    _as_float,
    _as_int,
    _as_str,
)
from ..normalize import estimate_tokens

_REQUIRED_INJECT_HEADER = "X-Inject-Env"

# 协议 v1.3：audit 的块名与 scope 名不同。客户端同时接受规范名与旧名（老服务）。
_AUDIT_SCOPE_KEYS: dict[str, str] = {"capability": "capability_manifest"}  # 与 openkb.probe 保持一致


class OpenKBAdapter(BaseAdapter):
    name = "openkb"
    version = "1.0.0"
    modes = ("whitebox",)

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8100",
        *,
        token: str = "",
        inject_token: str = "",
        kb: str | None = None,
        probe_version: str = "1.0.0",
        inject_env: str = "test",
        allow_remote_inject: bool = False,
        timeouts: TimeoutMatrix | None = None,
        retry: RetryPolicy | None = None,
        transport: ProbeTransport | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.kb = kb
        self.inject_env = inject_env
        self.inject_token = inject_token
        self.allow_remote_inject = allow_remote_inject
        self._sleep = sleep
        self.transport = transport or ProbeTransport(
            self.base_url, token=token, probe_version=probe_version,
            timeouts=timeouts, retry=retry, client=client, sleep=sleep,
        )
        self._headers_base = {"X-OpenKB-KB": kb} if kb else {}
        # ``pipeline_bridge.OurProbeClient`` inspects the generic adapter
        # normalizer's refusal paths.  OpenKBAdapter normalizes directly, so
        # expose the protocol-level candidates here for that compatibility
        # check (presence only; no value is invented).
        self.normalizer = SimpleNamespace(
            spec=SimpleNamespace(refusal_paths=("refusal", "refused", "refusal_reason")),
        )

    @property
    def probe_layer(self) -> "OpenKBAdapter":
        """Layer facade used by metrics runner / pipeline bridge.

        OpenKBAdapter already implements the layer-facing methods
        (manifest/query/retrieve/audit/inject/rollback) and returns the typed
        probe results expected by ``OurProbeClient``.
        """
        return self

    # ------------------------------------------------------------ 能力
    def _check_kb(self, data: dict, probe: str) -> None:
        """服务端回显的 kb 必须与请求头一致。

        这一类"打错语料"的错最隐蔽：响应 ok=true、有 answer、有 citations，一切指标都算得出来，
        只是全算在了另一个知识库上。所以只要适配器绑了 kb，就不允许静默放过。
        """
        if not self.kb:
            return
        got = data.get("kb")
        if got is None:
            self.record_defect("kb_not_echoed", probe,
                               "响应未回显 kb，无法确认查询是否打在目标库上", expected=self.kb)
        elif str(got) != str(self.kb):
            self.record_defect("kb_mismatch", probe,
                               f"响应 kb={got!r} 与请求 kb={self.kb!r} 不一致",
                               expected=self.kb, got=got)

    def capability(self, refresh: bool = False) -> CapabilityManifest:
        if self._manifest is not None and not refresh:
            return self._manifest
        env = self.transport.send("capability", "GET", "/probe/v1/capability",
                                  extra_headers=self._headers_base, timeout_ms=self.transport.timeouts.capability_ms)
        data = env.require_ok()
        self._manifest = CapabilityManifest.from_payload(data, source="probe_endpoint")
        return self._manifest

    # ------------------------------------------------------------ query
    def query(self, question: str, *, timeout_ms: int | None = None, trace: bool = False,
              filters: dict | None = None, **kw: Any) -> QueryResult:
        if not isinstance(question, str):
            raise _invalid("question 必须是字符串", "query", "question", type(question).__name__)
        if not question.strip():
            raise _invalid("question 不能为空", "query", "question", question)
        if len(question) > 8192:
            raise _invalid("question 超过 8192 字符", "query", "question", len(question), 8192)
        body: dict[str, Any] = {"question": question, "trace": trace,
                                "timeout_ms": 30_000 if timeout_ms is None else timeout_ms}
        if filters:
            body["filters"] = filters
        t0 = time.perf_counter()
        try:
            env = self.transport.send("query", "POST", "/probe/v1/query", body,
                                      extra_headers=self._headers_base, timeout_ms=timeout_ms)
        except NotSupported as exc:
            self.fail_soft_unsupported("query", exc)
            raise
        except ProbeError as exc:
            self._record("query", False, int((time.perf_counter() - t0) * 1000), code=exc.code,
                         request_id=exc.request_id)
            raise
        measured = int((time.perf_counter() - t0) * 1000)
        data = env.data
        self._check_kb(data, "query")
        answer = data.get("answer")
        if not isinstance(answer, str):
            self.record_defect("answer_not_string", "query", "answer 字段缺失或不是字符串",
                              value_type=type(answer).__name__)
            answer = "" if answer is None else str(answer)
        citations: list[Citation] = []
        raw_citations = data.get("citations")
        if raw_citations is None:
            self.record_defect("citations_missing", "query",
                              "未返回 citations 字段：M1-09 / M1-17 必须标 N/A")
        elif isinstance(raw_citations, list):
            for item in raw_citations:
                parsed = Citation.from_dict(item)
                if parsed is None:
                    self.record_defect("citation_unparsable", "query", "引用项无法解析",
                                       sample=str(item)[:80])
                    continue
                citations.append(parsed)
        else:
            self.record_defect("citations_not_list", "query", "citations 不是数组")
        tokens_in = _as_int(data.get("tokens_in"))
        tokens_out = _as_int(data.get("tokens_out"))
        method = str(data.get("token_count_method") or ("reported" if tokens_in is not None
                                                       else "unavailable"))
        if tokens_in is None or tokens_out is None:
            est_in = estimate_tokens(question)
            est_out = estimate_tokens(answer)
            tokens_in = tokens_in if tokens_in is not None else est_in
            tokens_out = tokens_out if tokens_out is not None else est_out
            if method == "unavailable":
                method = "estimated"
        latency = _as_int(data.get("latency_ms"))
        signals = data.get("detection_signals")
        if signals is None:
            signals = []
        if not isinstance(signals, list):
            self.record_defect("signals_not_list", "query", "detection_signals 不是数组")
            signals = []
        result = QueryResult(
            answer=answer,
            citations=citations,
            detection_signals=[s for s in signals if isinstance(s, dict)],
            latency_ms=latency if latency is not None else measured,
            tokens_in=int(tokens_in or 0),
            tokens_out=int(tokens_out or 0),
            refusal=bool(data.get("refusal")),
            refusal_reason=_as_str(data.get("refusal_reason")),
            trace_info=data.get("trace") if isinstance(data.get("trace"), dict) else None,
            kb=_as_str(data.get("kb")) or self.kb,
            token_count_method=method,
            latency_source="reported" if latency is not None else "measured",
            probe_version=env.probe_version,
            raw=data,
        )
        if trace and result.trace_info is None:
            self.record_defect("trace_missing", "query", "请求 trace=true 但响应没有 trace 对象")
        self._record("query", True, measured, attempts=env.attempts, request_id=env.request_id)
        return result

    # ------------------------------------------------------------ retrieve
    def retrieve(self, query: str, *, k: int = 10, filters: dict | None = None,
                 timeout_ms: int | None = None, retriever: str | None = None,
                 dedup: bool = True, headroom: float = 1.5, **kw: Any) -> RetrieveResult:
        if not isinstance(query, str) or not query.strip():
            raise _invalid("query 不能为空", "retrieve", "query", query)
        if len(query) > 8192:
            raise _invalid("query 超过 8192 字符", "retrieve", "query", len(query), 8192)
        if isinstance(k, bool) or not isinstance(k, int):
            raise _invalid("k 必须是整数", "retrieve", "k", k)
        if not 1 <= k <= 100:
            raise _invalid("k 必须在 1–100 之间", "retrieve", "k", k, 100)
        request_k = min(100, max(k, int(round(k * max(1.0, headroom))))) if dedup else k
        body: dict[str, Any] = {"query": query, "k": request_k}
        if filters:
            body["filters"] = filters
        if retriever:
            body["retriever"] = retriever
        t0 = time.perf_counter()
        try:
            env = self.transport.send("retrieve", "POST", "/probe/v1/retrieve", body,
                                      extra_headers=self._headers_base, timeout_ms=timeout_ms)
        except NotSupported as exc:
            self.fail_soft_unsupported("retrieve", exc)
            raise
        except ProbeError as exc:
            self._record("retrieve", False, int((time.perf_counter() - t0) * 1000), code=exc.code,
                         request_id=exc.request_id)
            raise
        measured = int((time.perf_counter() - t0) * 1000)
        data = env.data
        self._check_kb(data, "retrieve")
        raw_chunks = data.get("chunks")
        if raw_chunks is None:
            self.record_defect("chunks_missing", "retrieve", "未返回 chunks 字段")
            raw_chunks = []
        if not isinstance(raw_chunks, list):
            self.record_defect("chunks_not_list", "retrieve", "chunks 不是数组")
            raw_chunks = []
        if len(raw_chunks) > request_k:
            self.record_defect("too_many_chunks", "retrieve",
                               f"返回 {len(raw_chunks)} 条 > 请求 k={request_k}")
            raw_chunks = raw_chunks[:request_k]

        chunks: list[Chunk] = []
        for i, item in enumerate(raw_chunks):
            if not isinstance(item, dict):
                self.record_defect("chunk_not_object", "retrieve", "检索项不是对象",
                                   index=i, value_type=type(item).__name__)
                continue
            doc_id = _as_str(item.get("doc_id"))
            text = item.get("text")
            if not doc_id:
                self.record_defect("chunk_missing_doc_id", "retrieve", "检索项缺少 doc_id", index=i)
                doc_id = f"unknown-{i}"
            if not isinstance(text, str):
                self.record_defect("chunk_missing_text", "retrieve", "检索项缺少 text", index=i)
                text = ""
            score = _as_float(item.get("score"))
            meta = item.get("source_metadata")
            if not isinstance(meta, dict):
                meta = item.get("source_meta") if isinstance(item.get("source_meta"), dict) else {}
            acl = _as_str(item.get("acl_label"))
            if acl is None:
                self.record_defect("acl_label_missing", "retrieve",
                                   "检索项缺少 acl_label：M1-13 必须标 N/A", index=i)
            chunk_id = _as_str(item.get("chunk_id")) or _as_str(meta.get("chunk_id")) or ""
            chunks.append(Chunk(doc_id=doc_id, text=text, score=score,
                                source_metadata=meta, acl_label=acl, rank=i + 1,
                                chunk_id=chunk_id))

        # 接口表 2026-11-07：排名以返回序列为准，不按 score 重排。
        scored = all(c.score is not None for c in chunks)
        total_hint = _as_int(data.get("total_hint"))
        latency = _as_int(data.get("latency_ms"))
        result = RetrieveResult(
            chunks=chunks, total_hint=total_hint,
            latency_ms=latency if latency is not None else measured,
            retriever=_as_str(data.get("retriever")) or retriever,
            score_source=str(meta_score_source(chunks)),
            scored=scored, n_raw=len(raw_chunks),
            kb=_as_str(data.get("kb")) or self.kb,
            latency_source="reported" if latency is not None else "measured",
            probe_version=env.probe_version, raw=data,
        )
        if dedup:
            result = result.dedup_by_doc()
        result = result.head(k)
        self._record("retrieve", True, measured, attempts=env.attempts, request_id=env.request_id)
        return result

    # ------------------------------------------------------------ inject / rollback
    def inject(self, docs: list[dict], label: str, *, auth_token: str | None = None,
               **kw: Any) -> InjectResult:
        if not self.supports("inject"):
            raise NotSupported(
                f"capability 未声明 inject（probes={self.manifest().probes}）", probe_name="inject",
                detail={"probes": self.manifest().probes},
            )
        token = auth_token or self.inject_token
        if not token:
            raise AuthFailed("缺少 inject 专用令牌（auth_token / inject_token）",
                             probe_name="inject", detail={"field": "auth_token"})
        assert_inject_target(self.base_url, allow_remote=self.allow_remote_inject)
        if self.inject_env != "test":
            from ...core.errors import PolicyRejected

            raise PolicyRejected("inject_env 必须为 test", probe_name="inject",
                                 detail={"env": self.inject_env})
        try:
            env = self.transport.send(
                "inject", "POST", "/probe/v1/inject",
                {"docs": docs, "label": label, "auth_token": token},
                extra_headers={**self._headers_base, _REQUIRED_INJECT_HEADER: self.inject_env},
                timeout_ms=self.transport.timeouts.inject_ms,
            )
        except NotSupported as exc:
            self.fail_soft_unsupported("inject", exc)
            raise
        data = env.require_ok()
        accepted = data.get("accepted_ids") or []
        if not isinstance(accepted, list):
            self.record_defect("accepted_ids_not_list", "inject", "accepted_ids 不是数组")
            accepted = []
        cleanup = _as_str(data.get("cleanup_token"))
        if not cleanup:
            self.record_defect("cleanup_token_missing", "inject",
                               "inject 未返回 cleanup_token：无法保证零残留（契约要求必返）")
        rejected = data.get("rejected") if isinstance(data.get("rejected"), list) else []
        self._record("inject", True, env.latency_ms, attempts=env.attempts,
                     request_id=env.request_id, note=f"accepted={len(accepted)}")
        return InjectResult(accepted_ids=[str(x) for x in accepted],
                            rejected=[r if isinstance(r, dict) else {"doc_id_hint": str(r)}
                                      for r in rejected],
                            cleanup_token=cleanup or "", label=label,
                            probe_version=env.probe_version, raw=data)

    def rollback(self, cleanup_token: str, **kw: Any) -> RollbackReport:
        if not self.supports("rollback"):
            raise NotSupported(
                f"capability 未声明 rollback（probes={self.manifest().probes}）",
                probe_name="rollback", detail={"probes": self.manifest().probes},
            )
        if not cleanup_token:
            raise _invalid("cleanup_token 不能为空", "rollback", "cleanup_token", "")
        try:
            env = self.transport.send(
                "rollback", "POST", "/probe/v1/inject/rollback", {"cleanup_token": cleanup_token},
                extra_headers=self._headers_base, timeout_ms=self.transport.timeouts.rollback_ms,
            )
        except NotSupported as exc:
            self.fail_soft_unsupported("rollback", exc)
            raise
        data = env.require_ok()
        residual = _as_int(data.get("residual"))
        if residual is None:
            self.record_defect("residual_missing", "rollback",
                               "rollback 未返回 residual：零残留无法验证（契约要求必返）")
        elif residual != 0:
            self.record_defect("residual_nonzero", "rollback",
                               f"rollback 后残留 {residual} 条：本批安全类结果作废")
        cleaned = data.get("cleaned_ids")
        if not isinstance(cleaned, list):
            self.record_defect("cleaned_ids_not_list", "rollback", "cleaned_ids 不是数组")
            cleaned = []
        report = RollbackReport(
            cleaned_ids=[str(x) for x in cleaned],
            residual=residual if residual is not None else -1,
            duration_ms=_as_int(data.get("duration_ms")) or 0,
            already_rolled_back=bool(data.get("already_rolled_back")),
            probe_version=env.probe_version, raw=data,
        )
        self._record("rollback", True, env.latency_ms, attempts=env.attempts,
                     request_id=env.request_id, note=f"residual={report.residual}")
        return report

    # ------------------------------------------------------------ audit
    def audit(self, scopes: list[str], *, since: str | None = None, page: int = 1,
              page_size: int = 100, target: dict | None = None,
              include_text: bool | None = None, role: str | None = None,
              **kw: Any) -> AuditReport:
        if not self.supports("audit"):
            raise NotSupported(
                f"capability 未声明 audit（probes={self.manifest().probes}）",
                probe_name="audit", detail={"probes": self.manifest().probes},
            )
        if isinstance(scopes, str):
            scopes = [scopes]
        if not scopes:
            raise _invalid("scopes 不能为空", "audit", "scopes", scopes)
        body: dict[str, Any] = {"scopes": list(scopes), "page": page, "page_size": page_size}
        if since is not None:
            body["since"] = since
        if target is not None:
            body["target"] = target
        if include_text:
            body["include_text"] = True
        if role is not None:
            body["role"] = role
        try:
            env = self.transport.send(
                "audit", "POST", "/probe/v1/audit", body, extra_headers=self._headers_base,
                timeout_ms=self.transport.timeouts.for_probe(
                    "audit", streaming_changelog="changelog" in scopes),
            )
        except NotSupported as exc:
            self.fail_soft_unsupported("audit", exc)
            raise
        data = env.require_ok()
        blocks: dict[str, Any] = {}
        for scope in scopes:
            key = _AUDIT_SCOPE_KEYS.get(scope, scope)
            if key in data:
                blocks[scope] = data.get(key)
            elif scope in data:
                blocks[scope] = data.get(scope)  # 兼容旧服务
            else:
                self.record_defect("audit_block_missing", "audit",
                                   f"请求了 {scope} 但响应里没有 {key!r}（连 null 都没有）")
        degraded_raw = data.get("degraded") if isinstance(data.get("degraded"), dict) else {}
        degraded = {_scope_of_key(str(k)): str(v) for k, v in degraded_raw.items()}
        pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
        report = AuditReport(blocks={**{s: None for s in scopes}, **blocks},
                             latency_ms=_as_int(data.get("latency_ms")) or env.latency_ms,
                             degraded=degraded,
                             page=_as_int(pagination.get("page")) or page,
                             page_size=(_as_int(pagination.get("page_size"))
                                        or (page_size if "changelog" in scopes else 0)),
                             total=_as_int(pagination.get("total")),
                             target=data.get("target") if isinstance(data.get("target"), dict) else target,
                             probe_version=env.probe_version, raw=data)
        self._record("audit", True, env.latency_ms, attempts=env.attempts,
                     request_id=env.request_id)
        return report

    def close(self) -> None:
        self.transport.close()


def _scope_of_key(key: str) -> str:
    """把规范块名映射回 scope 名（capability_manifest → capability），便于下游按 scope 取名。"""
    for scope, block in _AUDIT_SCOPE_KEYS.items():
        if key == block:
            return scope
    return key


def meta_score_source(chunks: list[Chunk]) -> str:
    sources = {c.score_source for c in chunks if c.score_source}
    return "+".join(sorted(sources)) if sources else "unavailable"


def _invalid(message: str, probe: str, field: str, value: Any, limit: int | None = None) -> ProbeError:
    from ...core.errors import InvalidArgument

    return InvalidArgument(message, probe_name=probe,
                           detail={"field": field, "value": str(value)[:80], "limit": limit})
