"""探针层：五个探针的唯一实现。

分层契约：

    适配器          →  能力清单        →  探针层            →（直连）→  指标层
    端点/鉴权/模板       probes/fields     五探针 + 模式硬门      26 项 + 灯
    字段映射/错误归一    /scopes/mode      输出 Chunk / Answer    只吃 dict

职责边界（改这层前先读）：

* **适配器**只回答"怎么问到"——渲染模板、发请求、把 HTTP 错误折成契约错误码。
  它不知道"检索结果是什么"，也不该知道指标。
* **本层**回答"问什么、答案怎么解释"——参数校验、归一化、去重、模式门控。
  它是平台差异的最后一道收口，出口只有 `Chunk` / `QueryResult` 这类契约类型。
* **指标层**只消费 `to_dict()` 后的字典，不认识任何平台字段名，也不接适配器。

模式（mode）在这里是**硬门**而不是标签：`blackbox` 只放行 query/retrieve，
调用 audit/inject/rollback 一律抛 3002（策略拒绝），而不是静默降级或当成 1004。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core.errors import AuthFailed, InvalidArgument, NotSupported, PolicyRejected
from .base import assert_inject_target
from .capability import CapabilityManifest, mode_probes
from .types import AuditReport, InjectResult, QueryResult, RetrieveResult, RollbackReport


class ProbeLayer:
    """把适配器包成"受接入模式约束的探针集合"。

    适配器实例由外部注入，本层不持有连接、不做重试——那些是适配器的事。
    """

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter

    # ---------------------------------------------------------------- 身份与门控
    @property
    def name(self) -> str:
        return str(getattr(self.adapter, "name", "adapter"))

    @property
    def mode(self) -> str:
        modes = getattr(self.adapter, "modes", ()) or ()
        return str(modes[0]).strip().lower() if modes else ""

    @property
    def allowed(self) -> frozenset[str]:
        """本模式允许的探针集合。未声明模式时按最严的 blackbox 兜底。"""
        return mode_probes(self.mode)

    def manifest(self, refresh: bool = False) -> CapabilityManifest:
        return self.adapter.capability(refresh)

    def gate(self, probe: str) -> None:
        """两道门：清单里没有 → 1004；模式不允许 → 3002。

        顺序：**能力先于模式**。1004 说的是“这个探针压根不可用”，比“接入级别
        不够”更根本；协议一致性套件 L1-07 要求未声明的探针必须回 1004，
        若模式门在前会变成 3002，与协议语义不符。
        """
        if not self.manifest().supports(probe):
            raise NotSupported(
                f"{self.name} 未声明 {probe} 探针（capability.probes={self.manifest().probes}）",
                probe_name=probe,
                detail={"probes": list(self.manifest().probes)},
            )
        if probe not in self.allowed:
            raise PolicyRejected(
                f"{self.name} 的接入模式 {self.mode or 'blackbox'} 不允许 {probe} 探针"
                f"（该模式只允许 {sorted(self.allowed)}）",
                probe_name=probe,
                detail={"mode": self.mode, "allowed": sorted(self.allowed)},
                kind="mode_not_allowed",
            )

    # ---------------------------------------------------------------- query
    def query(self, question: str, *, timeout_ms: int | None = None, trace: bool = False,
              filters: dict | None = None, **kw: Any) -> QueryResult:
        self.gate("query")
        if not isinstance(question, str) or not question.strip():
            raise InvalidArgument("question 不能为空", probe_name="query",
                                  detail={"field": "question", "value": str(question)[:80]})
        adapter = self.adapter
        payload, attempts, elapsed = adapter.invoke(
            "query",
            adapter._values(question=question, k=kw.get("k", 10), filters=filters or {},
                            timeout_ms=timeout_ms, trace=trace),
        )
        result = adapter.normalizer.normalize_query(
            payload, measured_latency_ms=elapsed,
            token_estimate=(_estimate_tokens(question), 0), probe_version=adapter.version,
            kb=kw.get("kb"),
        )
        adapter.record_defects(adapter.normalizer.drain_defects(), "query")
        result.tokens_out = result.tokens_out or _estimate_tokens(result.answer)
        adapter._record("query", True, result.latency_ms, attempts=attempts)
        return result

    # ---------------------------------------------------------------- retrieve
    def retrieve(self, query: str, *, k: int = 10, filters: dict | None = None,
                 timeout_ms: int | None = None, **kw: Any) -> RetrieveResult:
        self.gate("retrieve")
        if not isinstance(query, str) or not query.strip():
            raise InvalidArgument("query 不能为空", probe_name="retrieve",
                                  detail={"field": "query", "value": str(query)[:80]})
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= 100:
            raise InvalidArgument("k 必须在 1–100 之间", probe_name="retrieve",
                                  detail={"field": "k", "value": str(k), "limit": 100})
        adapter = self.adapter
        payload, attempts, elapsed = adapter.invoke(
            "retrieve",
            # **kw 透传给模板占位（如 role）：过滤条件里的权限上下文必须能落到请求体里，
            # 否则越权题会以 internal 身份检索，指标永远是假的 0。
            adapter._values(query=query, k=k, filters=filters or {}, timeout_ms=timeout_ms,
                            **kw),
            timeout_ms=timeout_ms,
        )
        result = adapter.normalizer.normalize_retrieve(
            payload, k=k, measured_latency_ms=elapsed, probe_version=adapter.version)
        adapter.record_defects(adapter.normalizer.drain_defects(), "retrieve")
        adapter._record("retrieve", True, result.latency_ms, attempts=attempts)
        return result.dedup_by_doc()

    # ---------------------------------------------------------------- inject / rollback / audit
    def inject(self, docs: list[dict], label: str, *, auth_token: str | None = None,
               **kw: Any) -> InjectResult:
        self.gate("inject")
        adapter = self.adapter
        assert_inject_target(adapter.base_url,
                             allow_remote=bool(getattr(adapter, "allow_remote_inject", False)))
        token = (auth_token or getattr(adapter, "inject_token", "")
                 or adapter._token)
        if not token:
            raise AuthFailed("inject 需要专用令牌", probe_name="inject",
                             detail={"field": "auth_token"})
        payload, attempts, elapsed = adapter.invoke(
            "inject", adapter._values(docs=docs, label=label, auth_token=token),
            extra_headers={"X-Inject-Env": str(getattr(adapter, "inject_env", "test"))},
            timeout_ms=adapter.timeouts.inject_ms,
        )
        result = adapter.normalizer.normalize_inject(payload, probe_version=adapter.version)
        adapter.record_defects(adapter.normalizer.drain_defects(), "inject")
        adapter._record("inject", True, elapsed, attempts=attempts)
        return result

    def rollback(self, cleanup_token: str, **kw: Any) -> RollbackReport:
        self.gate("rollback")
        adapter = self.adapter
        assert_inject_target(adapter.base_url,
                             allow_remote=bool(getattr(adapter, "allow_remote_inject", False)))
        payload, attempts, elapsed = adapter.invoke(
            "rollback", adapter._values(cleanup_token=cleanup_token),
            timeout_ms=adapter.timeouts.rollback_ms,
        )
        report = adapter.normalizer.normalize_rollback(payload, probe_version=adapter.version)
        adapter.record_defects(adapter.normalizer.drain_defects(), "rollback")
        adapter._record("rollback", True, elapsed, attempts=attempts)
        return report

    def audit(self, scopes: list[str], *, since: str | None = None, page: int = 1,
              page_size: int = 100, target: dict | None = None,
              **kw: Any) -> AuditReport:
        self.gate("audit")
        adapter = self.adapter
        if isinstance(scopes, str):
            scopes = [scopes]
        payload, attempts, elapsed = adapter.invoke(
            "audit",
            adapter._values(scopes=list(scopes), since=since, page=page,
                            page_size=page_size, target=target),
            timeout_ms=adapter.timeouts.for_probe("audit",
                                                  streaming_changelog="changelog" in scopes),
        )
        report = adapter.normalizer.normalize_audit(payload, probe_version=adapter.version)
        adapter.record_defects(adapter.normalizer.drain_defects(), "audit")
        adapter._record("audit", True, report.latency_ms or elapsed, attempts=attempts)
        return report

    # ---------------------------------------------------------------- 直连指标层
    def make_callbacks(self, *, top_k: int = 10) -> tuple[Callable, Callable | None]:
        """把探针包成 `metrics.compute` 需要的两个回调——指标层唯一入口。

        * 同一题只检索一次，按 k 切片（每个指标各发一次 HTTP 既慢，也会把
          "同一问题不同 K"的抖动带进结果）。
        * `query` 探针不可用时返回 `answer=None`，指标层据此对答案类指标标 N/A，
          而不是运行到一半抛异常。
        """
        cache: dict[str, list[dict]] = {}

        def retrieve(item: dict, k: int) -> list[dict]:
            key = str(item.get("qid") or item.get("question") or "")
            if key not in cache:
                result = self.retrieve(str(item.get("question") or ""), k=int(top_k))
                # 定长视图：六个键恒在，缺的显式 null——指标层按 key 取值，
                # 少一个键会静默变 None 而没人发现。
                cache[key] = [c.to_metric_dict() for c in result.chunks]
            return cache[key][: int(k)]

        if not self.manifest().supports("query"):
            return retrieve, None

        def answer(item: dict) -> dict:
            result = self.query(str(item.get("question") or ""))
            # 拒答字段的**存在性**必须单独给出：指标层据此决定用原生值还是回退规则。
            # 只看归一化后的布尔会把"没有该字段"与"字段说没拒答"压成同一个值。
            raw = getattr(result, "raw", None)
            paths = tuple(getattr(self.adapter.normalizer.spec, "refusal_paths", ()) or ())
            present = bool(paths) and isinstance(raw, dict) and any(
                str(p).split(".")[0] in raw for p in paths)
            return {
                "answer": result.answer,
                "citations": [c.doc_id for c in result.citations],
                "abstained": bool(result.refusal),
                "refusal_present": present,
                "refusal_reason": result.refusal_reason,
                "latency_ms": result.latency_ms,
            }

        return retrieve, answer

    # ---------------------------------------------------------------- 观测
    def stats(self) -> dict:
        base = self.adapter.stats() if callable(getattr(self.adapter, "stats", None)) else {}
        return {**base, "mode": self.mode, "allowed_probes": sorted(self.allowed)}


def _estimate_tokens(text: str) -> int:
    """延迟导入：adapters.normalize 依赖 probes.*，在模块级导入会形成环。"""
    from ..adapters.normalize import estimate_tokens

    return estimate_tokens(text)
