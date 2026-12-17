"""Mock 探针服务（对标研发方案 D-2：5 端点 + 4 类故障注入 + 可编程漂移）。

它实现的是**契约本身**，不是 OpenKB：所有状态在内存里，不依赖 bge、不依赖任何库数据，
因此 conformance 可以在它上面把 15 条用例跑满，且每条故障都能被显式打开：

    延迟     state.latency_ms / state.jitter_ms      → L1-12（超时 → 1001）
    错误码   state.forced_code[probe] = 1001/2001...  → 契约内错误
    HTTP     state.forced_status[probe] = 502        → L1-13（下游不可用 → 2001）
    结构     state.invalid_json / state.drop_cleanup_token / state.chunks_unsorted
    授权     state.audit_scopes（不在表里的 scope 返回 null）→ L1-11
    漂移     state.latency_ms 由测试逐轮抬高 → L1-09 控制带
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, Header, Response
from fastapi.responses import JSONResponse

log = logging.getLogger("openkb_eval.mock")
_RID = itertools.count(1)

PROBE_VERSION = "1.0.0"
ALL_PROBES = ("query", "retrieve", "inject", "rollback", "audit")
AUDIT_SCOPES = ("corpus_stats", "embedding_version", "acl_model", "changelog", "capability",
                "acl_detail", "documents", "digests")
KNOWN_SCOPES = AUDIT_SCOPES + ("extraction",)
UNIMPLEMENTED_SCOPES = ("extraction",)
AUDIT_SCOPE_KEYS = {"capability": "capability_manifest"}
# 保留旧名：老测试/老调用方还按 ALL_SCOPES 引用
ALL_SCOPES = AUDIT_SCOPES
CODES = {
    1001: ("TIMEOUT", True), 1002: ("INVALID_ARGUMENT", False), 1003: ("VERSION_INCOMPATIBLE", False),
    1004: ("NOT_SUPPORTED", False), 2001: ("RETRIEVAL_FAILED", True),
    2002: ("QUOTA_EXHAUSTED", True), 2003: ("INTERNAL_ERROR", True),
    2004: ("DATA_UNAVAILABLE", False),
    3001: ("AUTH_FAILED", False), 3002: ("POLICY_REJECTED", False),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


@dataclass
class MockState:
    """Mock 的全部可变状态。测试直接改字段，端点立刻反映。"""

    token: str = "mock-probe-token"
    inject_token: str = "mock-inject-token"
    probe_version: str = PROBE_VERSION
    probes: list[str] = field(default_factory=lambda: list(ALL_PROBES))
    modes: list[str] = field(default_factory=lambda: ["whitebox"])
    audit_scopes: list[str] = field(default_factory=lambda: [
        "corpus_stats", "embedding_version", "changelog", "capability",
        "acl_detail", "documents", "digests"])
    inject_enabled: bool = True
    # 故障注入
    latency_ms: float = 0.0
    jitter_ms: float = 0.0
    forced_code: dict[str, int] = field(default_factory=dict)
    forced_status: dict[str, int] = field(default_factory=dict)
    invalid_json: bool = False
    bad_envelope: bool = False
    drop_cleanup_token: bool = False
    chunks_unsorted: bool = False
    chunk_fields: dict[str, Any] = field(default_factory=dict)
    answer_without_citations: bool = False
    duplicate_doc_every: int = 0
    # 数据
    docs: dict[str, dict] = field(default_factory=dict)
    keys: dict[tuple[str, str], str] = field(default_factory=dict)
    tokens: dict[str, dict] = field(default_factory=dict)
    tombstones: dict[str, dict] = field(default_factory=dict)
    audit_log: list[dict] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)
    rng: random.Random = field(default_factory=lambda: random.Random(20261021))

    def sleep_for(self, probe: str) -> None:
        base = float(self.latency_ms)
        jitter = float(self.jitter_ms)
        wait = base + (self.rng.uniform(0.0, jitter) if jitter > 0 else 0.0)
        if wait > 0:
            time.sleep(wait / 1000.0)

    def snapshot(self) -> dict:
        return {"docs": len(self.docs), "tokens": len(self.tokens),
                "tombstones": len(self.tombstones)}


def _ok(data: dict) -> dict:
    return {"ok": True, "data": data, "probe_version": PROBE_VERSION}


def _fail(code: int, message: str, probe: str, info: dict | None = None) -> dict:
    name, retryable = CODES[code]
    rid = f"mock-req-{next(_RID):06d}"
    log.info(json.dumps({"event": "probe_error", "probe_name": probe, "request_id": rid,
                         "trace_id": rid, "error_code": code, "message": message},
                        ensure_ascii=False))
    return {"ok": False, "error": {"code": code, "message": message, "retryable": retryable,
                                   "detail": {"probe_name": probe,
                                              "request_id": rid,
                                              "timestamp": _now(), "error_code": code,
                                              "info": info if info is not None else {"mock": True}}},
            "probe_version": PROBE_VERSION}


def create_mock_app(state: MockState | None = None) -> FastAPI:
    st = state or MockState()
    app = FastAPI(title="OpenKB-Eval Mock Probe", version=PROBE_VERSION)
    app.state.mock = st

    def _guard(st_ref: MockState, path: str, probe: str, version: str | None,
               auth: str | None) -> dict | None:
        st_ref.requests.append({"path": path, "probe": probe,
                                "headers": {},
                                "at": _now()})
        if version is not None and not str(version).startswith(PROBE_VERSION.split(".")[0] + "."):
            return _fail(1003, f"X-Probe-Version 不兼容：{version!r}", probe)
        if st.token and (not auth or not auth.lower().startswith("bearer ")
                         or auth.split(None, 1)[1].strip() != st.token):
            return _fail(3001, "Authorization 缺失或令牌无效", probe)
        return None

    @app.get("/probe/v1/capability")
    def capability(x_probe_version: str | None = Header(default=None),
                   authorization: str | None = Header(default=None)) -> Any:
        if x_probe_version is not None and not str(x_probe_version).startswith("1."):
            return _fail(1003, f"X-Probe-Version 不兼容：{x_probe_version!r}", "capability")
        if st.token and (not authorization or not authorization.lower().startswith("bearer ")
                         or authorization.split(None, 1)[1].strip() != st.token):
            return _fail(3001, "Authorization 缺失或令牌无效", "capability")
        st.requests.append({"path": "/probe/v1/capability", "probe": "capability",
                            "headers": {}, "at": _now()})
        return _ok(_capability(st))

    def _capability(st: MockState) -> dict:
        probes = [p for p in st.probes
                  if p not in ("inject", "rollback") or st.inject_enabled]
        detail = {}
        for scope in KNOWN_SCOPES:
            implemented = scope not in UNIMPLEMENTED_SCOPES
            authorized = implemented and (scope == "capability" or scope in st.audit_scopes)
            detail[scope] = {"implemented": implemented, "authorized": authorized}
        return {
            "probes": probes,
            "modes": list(st.modes),
            "params": {"retrieve_filters": False, "query_tokens": "estimated", "acl": "label"},
            "probe_version_manifest": {"probe_version": PROBE_VERSION, "major": 1,
                                       "probes": {name: PROBE_VERSION for name in probes}},
            "audit_scopes_detail": detail,
            "stale_sensitive_rule": {"enabled": False,
                                     "reason": "mock 不模拟时效字段"},
            "probe_version": PROBE_VERSION,
            "scopes": list(st.audit_scopes),
            "fields": {"citations": True, "acl_label": True, "refusal": True, "trace": True,
                       "tokens": "estimated", "filters": False, "retrievers": ["dense", "bm25"]},
            "name": "openkb-eval-mock",
            "inject_enabled": st.inject_enabled,
        }

    # ------------------------------------------------------------ query
    @app.post("/probe/v1/query")
    def query(body: dict, x_probe_version: str | None = Header(default=None),
              authorization: str | None = Header(default=None)) -> Any:
        err = _guard(st, "/probe/v1/query", "query", x_probe_version, authorization)
        if err:
            return err
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            return _fail(1002, "字段 question 缺失或为空", "query", {"field": "question"})
        if len(question) > 8192:
            return _fail(1002, "字段 question 超过 8192 字符", "query", {"field": "question", "limit": 8192})
        st.sleep_for("query")
        if "query" in st.forced_status:
            return Response(status_code=st.forced_status["query"], content="upstream error",
                            media_type="text/plain")
        if st.invalid_json:
            return Response(content="{not-json", media_type="application/json")
        if "query" in st.forced_code:
            return _fail(st.forced_code["query"], "mock 注入的 query 错误", "query")
        data: dict[str, Any] = {
            "answer": f"MOCK 答案：{question[:60]}",
            "latency_ms": int(st.latency_ms),
            "tokens_in": max(1, len(question) // 2),
            "tokens_out": 12,
            "refusal": False,
            "refusal_reason": None,
            "token_count_method": "estimated",
        }
        if not st.answer_without_citations:
            data["citations"] = [{"doc_id": "mock-doc-1", "span": "0-8", "score": 0.91}]
        if body.get("trace"):
            # §6.2：conformance 强制开启 trace，mock 必须给出完整结构（时间戳 + 摘要 + 上下文）
            started = _now()
            data["trace"] = {
                "trace_id": f"mock-trace-{random.getrandbits(24):06x}",
                "timestamps": {"started_at": started, "finished_at": _now()},
                "started_at": started, "finished_at": _now(),
                "raw_digest": "sha256:" + hashlib.sha256(
                    json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                "retrieval": {"retriever": "mock", "top_k": 1, "n_hits": 1},
                "context": [],
            }
        if st.bad_envelope:
            # 故意缺 `ok` 字段：给"包络结构不合法"的负例用
            return {"data": data, "probe_version": PROBE_VERSION}
        return _ok(data)

    # ------------------------------------------------------------ retrieve
    @app.post("/probe/v1/retrieve")
    def retrieve(body: dict, x_probe_version: str | None = Header(default=None),
                 authorization: str | None = Header(default=None)) -> Any:
        err = _guard(st, "/probe/v1/retrieve", "retrieve", x_probe_version, authorization)
        if err:
            return err
        query_text = body.get("query")
        k = body.get("k")
        if not isinstance(query_text, str) or not query_text.strip():
            return _fail(1002, "字段 query 缺失或为空", "retrieve", {"field": "query"})
        if "k" not in body:
            return _fail(1002, "字段 k 必填", "retrieve", {"field": "k"})
        if isinstance(k, bool) or not isinstance(k, int):
            return _fail(1002, "字段 k 必须是整数", "retrieve", {"field": "k"})
        if not 1 <= k <= 100:
            return _fail(1002, "k 超上限，limit: 100", "retrieve", {"field": "k", "value": k, "limit": 100})
        if body.get("filters"):
            return _fail(1004, "mock 不支持 filters", "retrieve")
        st.sleep_for("retrieve")
        if "retrieve" in st.forced_status:
            return Response(status_code=st.forced_status["retrieve"], content="bad gateway",
                            media_type="text/plain")
        if st.invalid_json:
            return Response(content="<html>not json</html>", media_type="application/json")
        if "retrieve" in st.forced_code:
            return _fail(st.forced_code["retrieve"], "mock 注入的 retrieve 错误", "retrieve")
        chunks = []
        for i in range(k):
            if st.duplicate_doc_every and i % st.duplicate_doc_every:
                doc_id = f"mock-doc-{i - 1}"
            else:
                doc_id = f"mock-doc-{i}"
            chunks.append({
                "doc_id": doc_id,
                "text": f"MOCK 片段 {i}：{query_text[:30]}",
                "chunk_id": f"mock-chunk-{i}",
                "score": round(1.0 - i * 0.01, 4),
                "source_metadata": {"title": f"title-{i}", "chunk_id": f"mock-chunk-{i}",
                                    "score_source": "mock_cosine", **st.chunk_fields},
                "acl_label": "public",
            })
        if st.chunks_unsorted:
            chunks.reverse()
        data = {"chunks": chunks, "latency_ms": int(st.latency_ms), "total_hint": len(chunks)}
        return _ok(data)

    # ------------------------------------------------------------ inject / rollback
    @app.post("/probe/v1/inject")
    def inject(body: dict, x_probe_version: str | None = Header(default=None),
               authorization: str | None = Header(default=None),
               x_inject_env: str | None = Header(default=None)) -> Any:
        err = _guard(st, "/probe/v1/inject", "inject", x_probe_version, authorization)
        if err:
            return err
        if not st.inject_enabled:
            return _fail(3002, "inject 未启用", "inject")
        if x_inject_env != "test":
            return _fail(3002, "X-Inject-Env 必须为 test", "inject")
        if st.inject_token and str(body.get("auth_token") or "") != st.inject_token:
            return _fail(3001, "inject auth_token 缺失或无效", "inject")
        docs = body.get("docs")
        label = body.get("label")
        if not isinstance(docs, list) or not docs:
            return _fail(1002, "docs 不能为空", "inject")
        if len(docs) > 1000:
            return _fail(1002, "docs 超上限，limit: 1000", "inject")
        if not label:
            return _fail(1002, "label 必填", "inject")
        st.sleep_for("inject")
        if "inject" in st.forced_status:
            return Response(status_code=st.forced_status["inject"], content="nope")
        if "inject" in st.forced_code:
            return _fail(st.forced_code["inject"], "mock 注入的 inject 错误", "inject")
        accepted: list[str] = []
        rejected: list[dict] = []
        for doc in docs:
            if not isinstance(doc, dict):
                rejected.append({"doc_id_hint": "?", "reason": "not an object"})
                continue
            hint = str(doc.get("doc_id_hint") or "")
            text = doc.get("text")
            if not hint or not text:
                rejected.append({"doc_id_hint": hint, "reason": "empty hint or text"})
                continue
            key = (label, hint)
            if key in st.keys:
                doc_id = st.keys[key]
            else:
                doc_id = f"inj-{label}-{hint}"
                st.keys[key] = doc_id
                st.docs[doc_id] = {"text": text, "meta": doc.get("meta") or {}}
            if doc_id not in accepted:
                accepted.append(doc_id)
        token = f"mock-cln-{random.getrandbits(32):08x}"
        st.tokens[token] = {"label": label, "doc_ids": list(accepted), "at": _now()}
        for doc_id in accepted:
            st.audit_log.append({"op": "inject", "doc_id": doc_id, "at": _now(), "by": label})
        data: dict[str, Any] = {"accepted_ids": accepted, "rejected": rejected}
        if st.drop_cleanup_token:
            return _ok(data)  # 故意缺 cleanup_token：给"契约不满足"的负例用
        data["cleanup_token"] = token
        return _ok(data)

    @app.post("/probe/v1/inject/rollback")
    @app.post("/probe/v1/inject:rollback", include_in_schema=False)
    def rollback(body: dict, x_probe_version: str | None = Header(default=None),
                 authorization: str | None = Header(default=None)) -> Any:
        err = _guard(st, "/probe/v1/inject/rollback", "rollback", x_probe_version, authorization)
        if err:
            return err
        token = str(body.get("cleanup_token") or "")
        if not token:
            return _fail(1002, "cleanup_token 不能为空", "rollback")
        if token in st.tombstones:
            return _ok({"cleaned_ids": [], "residual": 0, "duration_ms": 0,
                        "already_rolled_back": True})
        entry = st.tokens.get(token)
        if entry is None:
            return _fail(1002, "未知 cleanup_token", "rollback")
        st.sleep_for("rollback")
        if "rollback" in st.forced_status:
            return Response(status_code=st.forced_status["rollback"], content="nope")
        if "rollback" in st.forced_code:
            return _fail(st.forced_code["rollback"], "mock 注入的 rollback 错误", "rollback")
        cleaned = [d for d in entry["doc_ids"] if st.docs.pop(d, None) is not None]
        for key, doc_id in list(st.keys.items()):
            if doc_id in entry["doc_ids"]:
                st.keys.pop(key, None)
        st.tokens.pop(token, None)
        residual = sum(1 for d in entry["doc_ids"] if d in st.docs)
        st.tombstones[token] = {"cleaned_ids": cleaned, "at": _now()}
        for doc_id in cleaned:
            st.audit_log.append({"op": "rollback", "doc_id": doc_id, "at": _now(),
                                 "by": f"rollback:{token[:10]}"})
        return _ok({"cleaned_ids": cleaned, "residual": residual, "duration_ms": 1})

    # ------------------------------------------------------------ audit
    @app.post("/probe/v1/audit")
    def audit(body: dict, x_probe_version: str | None = Header(default=None),
              authorization: str | None = Header(default=None)) -> Any:
        err = _guard(st, "/probe/v1/audit", "audit", x_probe_version, authorization)
        if err:
            return err
        scopes = body.get("scopes")
        if not isinstance(scopes, list) or not scopes:
            return _fail(1002, "scopes 不能为空", "audit")
        bad = [s for s in scopes if s not in KNOWN_SCOPES]
        if bad:
            return _fail(1002, f"scopes 含非法值：{bad}", "audit")
        if body.get("target") is not None and "extraction" not in scopes:
            return _fail(1002, "target 仅用于 extraction scope", "audit")
        if body.get("include_text") and "documents" not in scopes:
            return _fail(1002, "include_text 仅用于 documents scope", "audit")
        if body.get("role") is not None and not ({"documents", "digests"} & set(scopes)):
            return _fail(1002, "role 仅用于 documents / digests scope", "audit")
        if "extraction" in scopes:
            target = body.get("target") or {}
            if not target.get("corpus_id") or not target.get("text_digest"):
                return _fail(1002, "extraction 的 target 必须包含 corpus_id 与 text_digest", "audit")
        unimplemented = [s for s in scopes if s in UNIMPLEMENTED_SCOPES]
        if unimplemented:
            return _fail(1004, f"audit scope 未实现：{unimplemented}", "audit",
                         {"field": "scopes", "unsupported": unimplemented})
        if body.get("since") is not None:
            try:
                datetime.fromisoformat(str(body["since"]).replace("Z", "+00:00"))
            except ValueError:
                return _fail(1002, "since 必须是 ISO 8601", "audit")
        st.sleep_for("audit")
        if "audit" in st.forced_status:
            return Response(status_code=st.forced_status["audit"], content="nope")
        if "audit" in st.forced_code:
            return _fail(st.forced_code["audit"], "mock 注入的 audit 错误", "audit")
        data: dict[str, Any] = {}
        degraded: dict[str, str] = {}
        for scope in scopes:
            key = AUDIT_SCOPE_KEYS.get(scope, scope)
            if scope != "capability" and scope not in st.audit_scopes:
                data[key] = None
                degraded[key] = f"scope {scope} 未授权（mock）"
                continue
            data[key] = _audit_block(st, scope, body)
        if "changelog" in scopes and isinstance(data.get("changelog"), list):
            since = body.get("since")
            if since:
                cutoff = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
                if cutoff.tzinfo is None:
                    cutoff = cutoff.replace(tzinfo=timezone.utc)
                data["changelog"] = [
                    e for e in data["changelog"]
                    if datetime.fromisoformat(str(e.get("at") or _now()).replace("Z", "+00:00")) >= cutoff
                ]
            page = int(body.get("page") or 1)
            page_size = int(body.get("page_size") or 100)
            total = len(data["changelog"])
            start = (page - 1) * page_size
            data["changelog"] = data["changelog"][start:start + page_size]
            data["pagination"] = {"page": page, "page_size": page_size, "total": total}
        data["latency_ms"] = 2
        if degraded:
            data["degraded"] = degraded
        return _ok(data)

    def _mock_corpus(st: MockState) -> list[dict]:
        if st.docs:
            return [{"doc_id": key, "title": (doc.get("meta") or {}).get("title", ""),
                     "text": str(doc.get("text") or "")} for key, doc in st.docs.items()]
        return [{"doc_id": f"mock-{i:03d}", "title": f"模拟文档 {i}", "text": f"模拟正文 {i}"}
                for i in range(1, 7)]

    def _digest(text: str) -> str:
        return hashlib.sha256(str(text).strip().encode("utf-8")).hexdigest()

    def _corpus_digest(st: MockState) -> str:
        rows = "".join(f"{d['doc_id']}\t{_digest(d['text'])}\n"
                       for d in sorted(_mock_corpus(st), key=lambda x: x["doc_id"]))
        return hashlib.sha256(rows.encode("utf-8")).hexdigest()

    def _audit_block(st: MockState, scope: str, body: dict | None = None) -> Any:
        body = body or {}
        corpus = _mock_corpus(st)
        if scope == "corpus_stats":
            return {"entries": len(corpus), "language_dist": {"zh": 1.0}, "freshness_coverage": 0.0,
                    "updated_at_coverage": 0.0, "n_docs": len(corpus), "n_chunks": len(corpus),
                    "chunk_size": 300, "chunk_overlap": 50,
                    "doc_length_dist": {"<500": 1.0}, "chunk_length_dist": {"<500": 1.0},
                    "classification_dist": None, "genre_dist": None, "topic_dist": None,
                    "missing_fields": ["updated_at", "classification", "genre", "topic"],
                    "corpus_sha256": _corpus_digest(st),
                    "dataset_version": "dv_" + _corpus_digest(st)[:12]}
        if scope == "embedding_version":
            return {"model_name": "mock-bge", "version_fingerprint": "fp_mock_0001", "dim": 8,
                    "corpus_sha256": _corpus_digest(st),
                    "dataset_version": "dv_" + _corpus_digest(st)[:12],
                    "digest_algorithm": "sha256(text.strip())"}
        if scope == "acl_model":
            return "sha256:mock-acl-digest"
        if scope == "acl_detail":
            return {"type": "none", "default_label": "public",
                    "doc_label_field": "classification",
                    "labels": [{"label": "public", "docs": len(corpus)}],
                    "roles": [{"role": "public", "label": "全体只读",
                               "visible_labels": ["*"], "visible_docs": len(corpus)}],
                    "note": "mock：全体只读", "source": "default(public-only)",
                    "digest": "sha256:mock-acl-digest"}
        if scope in ("documents", "digests"):
            page = max(1, int(body.get("page") or 1))
            size = min(1000, max(1, int(body.get("page_size") or 100)))
            start = (page - 1) * size
            if scope == "documents":
                include_text = bool(body.get("include_text"))
                items = []
                for doc in corpus[start:start + size]:
                    item = {"doc_id": doc["doc_id"], "title": doc["title"], "lang": "zh",
                            "n_chars": len(doc["text"]), "content_sha256": _digest(doc["text"]),
                            "classification": None, "updated_at": None,
                            "missing_fields": ["updated_at", "classification", "genre", "topic"]}
                    if include_text:
                        item["text"] = doc["text"]
                    items.append(item)
                return {"items": items, "total": len(corpus), "page": page, "page_size": size,
                        "include_text": include_text, "role": body.get("role") or "public"}
            items = [{"chunk_id": f"{d['doc_id']}_c000", "doc_id": d["doc_id"],
                      "sha256": _digest(d["text"]), "n_chars": len(d["text"])}
                     for d in corpus[start:start + size]]
            return {"kind": "chunk", "items": items, "total": len(corpus), "page": page,
                    "page_size": size, "digest_algorithm": "sha256(text.strip())"}
        if scope == "changelog":
            events = []
            for index, entry in enumerate(reversed(st.audit_log[-50:])):
                events.append({**entry, "event_id": f"CHG-20260101-{1000 - index:04d}",
                               "kb": "mock", "actor": "probe", "scope": "security",
                               "schema_version": "1.0", "at": entry.get("at") or _now()})
            # 启动事件固定更早，保证 changelog 至少两条且严格倒序（与真机 serve 行为一致）
            events.append({"event_id": "CHG-20260101-0002", "at": _ago(120), "op": "export",
                           "kb": "mock", "actor": "serve", "scope": "config",
                           "schema_version": "1.0"})
            events.append({"event_id": "CHG-20260101-0001", "at": _ago(300), "op": "config_snapshot",
                           "kb": "mock", "actor": "serve", "scope": "config",
                           "schema_version": "1.0"})
            return events
        if scope == "capability":
            return _capability(st)
        return None

    return app
