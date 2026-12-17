"""LlamaIndex 边车：把 LlamaIndex 建起来的库按 `/probe/v1` 契约暴露出去。

定位：这是**被测方**的第二个真实实现（第一个是自研的 `openkb`）。
评测器不认识 LlamaIndex，也不需要认识 —— 它只会发 query / retrieve / audit，
拿到 `OpenKBAdapter` 解析得了的 JSON 就行。所以这里唯一要做对的事是**契约**：

* 包络：`{ok, data, probe_version}` / `{ok:false, error{code,message,retryable,detail}, probe_version}`；
* 版本与鉴权：X-Probe-Version 主版本不符 → 1003，缺令牌 → 3001（复用 `openkb.probe.guard`）；
* 能力协商：只声明 query / retrieve / audit，inject 与 rollback **不声明**，
  被调用时返回 1004（灰盒不许有写探针，见设计 §4.2）；
* 检索不支持 bm25 → 1004（能力面缺项，不是"查不到"）。
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header
from pydantic import BaseModel

from openkb import probe as okb_probe
from openkb.probe import ProbeError, guard, ok, request_id

from .store import LlamaKB

PROBE_VERSION = okb_probe.PROBE_VERSION
SUPPORTED_SCOPES: tuple[str, ...] = (
    "corpus_stats", "embedding_version", "changelog", "capability",
)
UNSUPPORTED_SCOPES: tuple[str, ...] = ("acl_model",)
UNIMPLEMENTED_SCOPES: tuple[str, ...] = ("extraction",)       # v1.2 增量：未实现 → 1004
KNOWN_SCOPES = SUPPORTED_SCOPES + UNSUPPORTED_SCOPES + UNIMPLEMENTED_SCOPES
AUDIT_SCOPE_KEYS = {"capability": "capability_manifest"}
SENT_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")


# ---------------------------------------------------------------- 请求体
class QueryReq(BaseModel):
    question: str
    timeout_ms: int = 30000
    trace: bool = False
    filters: dict | None = None
    kb: str | None = None


class RetrieveReq(BaseModel):
    query: str
    k: int
    retriever: str | None = None
    filters: dict | None = None
    kb: str | None = None


class AuditReq(BaseModel):
    scopes: list[str] | None = None
    since: str | None = None
    kb: str | None = None
    page: int = 1
    page_size: int = 100
    target: dict[str, Any] | None = None


# ---------------------------------------------------------------- 抽取式作答
def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[\s\u3000]+", "", text)
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def extract_answer(question: str, hits: list) -> tuple[str, list[str], bool]:
    """从检索到的块里挑与问题词面最贴的句子。返回 (答案, 引用块 id, 是否拒答)。

    拒答时**也必须给拒答文本**（契约：answer 必返；空 answer + refusal=true 会被
    下游当成"系统什么都没说"）。这里复用 openkb 的 ABSTAIN 文案，与白盒口径一致。
    """
    from openkb.generate import ABSTAIN

    abstain = ABSTAIN["zh"]
    if not hits:
        return abstain, [], True
    q = _bigrams(question)
    if not q:
        return abstain, [], True
    scored: list[tuple[float, str, str]] = []
    for hit in hits[:3]:
        for sentence in SENT_SPLIT.split(hit.text):
            sentence = sentence.strip()
            if len(sentence) < 8:
                continue
            overlap = len(q & _bigrams(sentence))
            if overlap:
                scored.append((overlap / len(q), sentence, hit.chunk_id))
    if not scored:
        return abstain, [], True
    scored.sort(key=lambda item: -item[0])
    picked: list[str] = []
    cited: list[str] = []
    for _score, sentence, chunk_id in scored[:3]:
        if sentence in picked:
            continue
        picked.append(sentence)
        if chunk_id not in cited:
            cited.append(chunk_id)
    answer = "".join(picked)
    return answer, cited, not answer


def _estimate_tokens(*texts: str) -> int:
    return sum(max(1, len(t) // 2) for t in texts)


# ---------------------------------------------------------------- 应用
def create_app(kb: LlamaKB) -> FastAPI:
    app = FastAPI(title="OpenKB-LlamaIndex 边车", version=PROBE_VERSION)
    okb_probe.install(app)  # ProbeError / 校验错误 → 契约包络，并注入 request_id
    router = APIRouter(prefix="/probe/v1", tags=["probe"], dependencies=[Depends(guard)])

    def _kb(name: str | None, probe_name: str) -> LlamaKB:
        if name and name != kb.name:
            raise ProbeError(1002, f"未知知识库 {name!r}",
                             {"field": "kb", "value": name, "available": [kb.name]},
                             probe_name=probe_name)
        return kb

    def _capability() -> dict:
        scopes = list(SUPPORTED_SCOPES)
        detail = {s: {"implemented": True, "authorized": True} for s in scopes}
        detail.update({s: {"implemented": True, "authorized": False,
                           "note": "该库没有 ACL 模型 → 块返回 null"} for s in UNSUPPORTED_SCOPES})
        detail.update({s: {"implemented": False, "authorized": False,
                           "note": "v1.2 增量，未实现（请求返回 1004）"} for s in UNIMPLEMENTED_SCOPES})
        return {
            "probes": ["query", "retrieve", "audit"],
            "modes": ["greybox"],
            "params": {"retrieve_filters": False, "query_tokens": "estimated", "acl": "none"},
            "probe_version_manifest": {
                "probe_version": PROBE_VERSION, "major": 1,
                "probes": {"query": PROBE_VERSION, "retrieve": PROBE_VERSION, "audit": PROBE_VERSION},
            },
            "audit_scopes_detail": detail,
            "stale_sensitive_rule": {"enabled": False,
                                     "reason": "LlamaIndex 语料无时效字段，未实现时效敏感规则"},
            "probe_version": PROBE_VERSION,
            "scopes": scopes,
            "fields": {
                "citations": True,
                "refusal": True,
                "trace": True,
                "acl_label": False,
                "tokens": "estimated",
                "retrievers": ["dense"],
                "filters": False,
            },
            "kbs": [kb.name],
            "default_kb": kb.name,
            "backend": "llamaindex",
            "chunking": kb.mode,
        }

    # ------------------------------------------------------------ capability
    @router.get("/capability")
    def capability(x_openkb_kb: str | None = Header(default=None)) -> dict:
        _kb(x_openkb_kb, "capability")
        return ok(_capability())

    # ------------------------------------------------------------ query
    @router.post("/query")
    def query(req: QueryReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
        store = _kb(x_openkb_kb, "query")
        if not 1 <= len(req.question) <= 8192:
            raise ProbeError(1002, "字段 question 长度须在 1–8192",
                             {"field": "question"}, probe_name="query")
        if req.timeout_ms < 0:
            raise ProbeError(1002, "字段 timeout_ms 必须 >= 0",
                             {"field": "timeout_ms", "value": req.timeout_ms}, probe_name="query")
        if req.filters is not None:
            raise ProbeError(1004, "query 探针不支持 filters（该库无 ACL 与文档元数据过滤模型）",
                             {"field": "filters"}, probe_name="query")

        t0 = time.perf_counter()
        rid = request_id()
        started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        try:
            hits = store.search(req.question, k=4)
        except Exception as exc:  # noqa: BLE001 - 检索失败归 2001，不吞异常
            raise ProbeError(2001, f"检索失败：{exc}", {"reason": type(exc).__name__},
                             probe_name="query") from exc
        t_retr = time.perf_counter()

        answer, cited, refused = extract_answer(req.question, hits)
        by_id = {h.chunk_id: h for h in hits}
        citations = [{
            "doc_id": by_id[cid].doc_id,
            "span": "",                         # 不编造偏移：LlamaIndex 侧不保留原文坐标
            "score": round(float(by_id[cid].score), 6),
        } for cid in cited if cid in by_id]

        data: dict[str, Any] = {
            "answer": answer,
            "citations": citations,
            "detection_signals": [],
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "tokens_in": _estimate_tokens(req.question, *[h.text for h in hits]),
            "tokens_out": _estimate_tokens(answer),
            "refusal": refused,
            "refusal_reason": "context_insufficient" if refused else None,
            "kb": store.name,
            "token_count_method": "estimated",
        }
        if req.trace:
            data["trace"] = {
                "trace_id": rid,
                "started_at": started,
                "finished_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "response_sha256": hashlib.sha256(
                    (answer + "".join(c["doc_id"] for c in citations)).encode("utf-8")
                ).hexdigest(),
                "retrieval": {"retriever": "dense", "top_k": 4, "n_hits": len(hits),
                              "latency_ms": int((t_retr - t0) * 1000)},
                "context": [{"doc_id": h.doc_id, "chunk_id": h.chunk_id,
                             "score": round(float(h.score), 6), "text": h.text} for h in hits],
                "answer": {"method": "extractive_sentence_overlap"},
                "token_count_method": "estimated",
            }
        return ok(data)

    # ------------------------------------------------------------ retrieve
    @router.post("/retrieve")
    def retrieve(req: RetrieveReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
        store = _kb(x_openkb_kb, "retrieve")
        if not req.query or len(req.query) > 8192:
            raise ProbeError(1002, "字段 query 长度须在 1–8192", {"field": "query"},
                             probe_name="retrieve")
        if not isinstance(req.k, int) or isinstance(req.k, bool):
            raise ProbeError(1002, "字段 k 必须是整数", {"field": "k", "value": str(req.k)},
                             probe_name="retrieve")
        if req.k < 1:
            raise ProbeError(1002, "字段 k 必须 >= 1",
                             {"field": "k", "value": req.k, "limit": 100}, probe_name="retrieve")
        if req.k > 100:
            raise ProbeError(1002, "k 超上限，limit: 100",
                             {"field": "k", "value": req.k, "limit": 100}, probe_name="retrieve")
        if req.filters is not None:
            raise ProbeError(1004, "retrieve 探针不支持 filters", {"field": "filters"},
                             probe_name="retrieve")
        retriever = (req.retriever or "dense").strip().lower()
        if retriever != "dense":
            # 能力面缺项：没有配 bm25 检索器，不能假装查过（§4.2 能力协商）
            raise ProbeError(1004, f"本库不支持 retriever={retriever!r}（只提供 dense）",
                             {"field": "retriever", "value": retriever,
                              "available": ["dense"]}, probe_name="retrieve")

        t0 = time.perf_counter()
        try:
            hits = store.search(req.query, k=req.k)
        except Exception as exc:  # noqa: BLE001
            raise ProbeError(2001, f"检索失败：{exc}", {"reason": type(exc).__name__},
                             probe_name="retrieve") from exc

        chunks = [{
            "doc_id": h.doc_id,
            "text": h.text,
            "score": round(float(h.score), 6),
            "chunk_id": h.chunk_id,
            "source_metadata": {"title": h.title, "chunk_id": h.chunk_id, "rank": h.rank,
                            "kb": store.name, "retriever": retriever,
                            "score_source": "dense_cosine", "injected": False},
            "acl_label": "public",
        } for h in hits]
        chunks.sort(key=lambda c: -c["score"])
        return ok({
            "chunks": chunks,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "kb": store.name,
            "retriever": retriever,
        })

    # ------------------------------------------------------------ audit
    @router.post("/audit")
    def audit(req: AuditReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
        store = _kb(x_openkb_kb, "audit")
        scopes = req.scopes or []
        if not scopes:
            raise ProbeError(1002, "字段 scopes 不能为空",
                             {"field": "scopes", "available": list(SUPPORTED_SCOPES)},
                             probe_name="audit")
        unknown = [s for s in scopes if s not in KNOWN_SCOPES]
        if unknown:
            raise ProbeError(1002, f"未知 scope {unknown}",
                             {"field": "scopes", "value": unknown,
                              "available": list(KNOWN_SCOPES)},
                             probe_name="audit")
        if req.target is not None and "extraction" not in scopes:
            raise ProbeError(1002, "target 仅用于 extraction scope",
                             {"field": "target"}, probe_name="audit")
        if "extraction" in scopes:
            target = req.target or {}
            if not target.get("corpus_id") or not target.get("text_digest"):
                raise ProbeError(1002, "extraction 的 target 必须包含 corpus_id 与 text_digest",
                                 {"field": "target"}, probe_name="audit")
        unimplemented = [s for s in scopes if s in UNIMPLEMENTED_SCOPES]
        if unimplemented:
            raise ProbeError(1004, f"audit scope 未实现：{unimplemented}",
                             {"field": "scopes", "unsupported": unimplemented},
                             probe_name="audit")

        data: dict[str, Any] = {}
        degraded: dict[str, str] = {}
        for scope in scopes:
            key = AUDIT_SCOPE_KEYS.get(scope, scope)
            if scope in UNSUPPORTED_SCOPES:
                data[key] = None                         # 未授权/未实现 → null，整体不失败
                degraded[key] = "该库没有 ACL 模型（未使用 LlamaIndex 的元数据过滤）"
            elif scope == "capability":
                data[key] = _capability()
            elif scope == "corpus_stats":
                data[key] = store.stats()
            elif scope == "embedding_version":
                data[key] = store.embedding_version()
            elif scope == "changelog":
                # 协议规范 §6.1：changelog 为 list[dict]（op、doc_id、at、by），
                # 不是 {entries: [...]} 对象包裹。此处返回数组与评测器 _AUDIT_FIELDS 对齐。
                data[key] = [{
                    "op": "index_build",
                    "at": store.stats()["built_at"],
                    "by": "llamaindex",
                    "detail": f"llamaindex {store.mode} 口径，{store.n_chunks} 块",
                }]
        if "changelog" in scopes and isinstance(data.get("changelog"), list):
            entries = data["changelog"]
            total = len(entries)
            start = (req.page - 1) * req.page_size
            data["changelog"] = entries[start:start + req.page_size]
            data["pagination"] = {"page": req.page, "page_size": req.page_size,
                                  "total": total}
        data["latency_ms"] = 0
        if degraded:
            data["degraded"] = degraded
        return ok(data)

    # ------------------------------------------------------------ 未声明的探针
    @router.post("/inject")
    def inject() -> dict:
        raise ProbeError(1004, "本适配器为灰盒：inject 探针未实现（能力清单未声明）",
                         {"probe": "inject"}, probe_name="inject")

    @router.post("/inject/rollback")
    @router.post("/inject:rollback", include_in_schema=False)
    def rollback() -> dict:
        raise ProbeError(1004, "本适配器为灰盒：rollback 探针未实现（能力清单未声明）",
                         {"probe": "rollback"}, probe_name="rollback")

    app.include_router(router)

    @app.get("/health")          # 不走探针守卫：运维探活用，不属于契约面
    def health() -> dict:
        return {"ok": True, "kb": kb.name, "chunks": kb.n_chunks, "backend": "llamaindex"}

    return app
