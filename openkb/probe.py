"""`/probe/v1` 契约实现（OpenKB-Eval 探针协议 v1.0.0 基线 + 适配器协议规范 v1.3 对齐）。

字段、包络、错误码以《方案设计说明书 v1.3》§5.2 为基线，并按《适配器协议规范 v1.3》的
差异点对齐（span 字符串、audit 块名 `acl_model` / `capability_manifest`、
capability 的 `params` / `probe_version_manifest` / `audit_scopes_detail`、可选版本头、
`extraction`（target 缺参 → 1002；语料不存在 → `2004 DATA_UNAVAILABLE`））：

    GET  /probe/v1/capability          probes[] / modes[] / params{} / probe_version_manifest{}
                                       / audit_scopes_detail{} / stale_sensitive_rule
    POST /probe/v1/query               answer / citations[{span:"start-end"}] / latency_ms
                                       / tokens_in / tokens_out / refusal / refusal_reason (+ trace)
    POST /probe/v1/retrieve            chunks[]（返回序列即排名）/ total_hint / latency_ms
    POST /probe/v1/inject              accepted_ids / rejected / cleanup_token
    POST /probe/v1/inject/rollback     cleaned_ids / residual（必须为 0）/ duration_ms
    POST /probe/v1/audit               corpus_stats / embedding_version / acl_model / acl_detail
                                       / documents / digests / changelog / capability_manifest
                                       / latency_ms

包络：成功 {ok:true, data, probe_version}；失败 {ok:false, error:{code,message,retryable,detail},
probe_version}，**无额外顶层字段**。业务错误统一 HTTP 200，以包络里的 error.code 为准。

与旧实现的差异（本次按契约整改，逐条有据）：
  1. capability.probes 补 `rollback`（§5.2.5③ 的枚举含 rollback）；modes 由 `white_box` 改为契约枚举
     `whitebox`（§5.4.1）；补可选 `scopes[]` / `fields{}`。
  2. retrieve 的 `k` 改为**必填**（§5.2.2⑤「k 缺失或 k=0 → 1002」）；补 `filters`（不支持 → 1004）、
     `retriever`（dense/bm25）、`total_hint`、`latency_ms`，并在 source_metadata 里标注分数来源。
  3. query 补 `filters`（不支持 → 1004）、`trace`（trace_id/时间戳/响应摘要哈希/实际上下文）与
     `token_count_method`（抽取式没有真实 usage，按字符估算，必须显式声明而不是冒充精确计数）。
  4. citations[].span 按协议 v1.3 输出**字符串区间** `"start-end"`（定位不到为空串），不再是数组。
  5. audit 的块名按协议 v1.3：块名直接使用 `acl_model`（摘要字符串）、
     `capability` → `capability_manifest`（完整清单对象）；未授权块仍为 null 并给出原因。
  6. audit 的 scopes 含非法值 → 1002（§5.2.4⑦）；`since` 非法 → 1002，且仅对 changelog 生效。
  7. rollback 补必返的 `duration_ms`；重复 rollback 幂等（已清理过的 token 再调返回 residual=0）。
  8. inject 的 docs 每项补契约字段 `meta`；注入/回滚/拒收都写入可审计 changelog（只读，不落盘）。
  9. inject 默认关闭：`probe.inject.enabled=false` 时一律 3002（授权不足），capability 也不声明
     inject/rollback。本仓 config.yaml 显式打开，供本地测试环境使用。
 10. 未知知识库（X-OpenKB-KB）由 1004 改为 1002：那是参数错误，1004 只表示探针/能力不支持。
 11. `X-Probe-Version` 改为**可选**头（v1.3 §5.1 只强制 Bearer）：带头才校验主版本，缺头不再 1003。
 12. `extraction` 自 v1.5 起**已实现**（规则抽取参考实现）：请求它走正常抽取流程，
    语料不存在返回 `2004 DATA_UNAVAILABLE`；只有"已知但没实现"的 scope 才回 1004。
    某个 scope 实现没实现，唯一事实来源是 `SCOPE_HANDLERS`，capability 的 `implemented`
    与请求期 1004 判定都从它推导。
 13. capability 补 v1.3 形状：`params{retrieve_filters, query_tokens, acl}` /
     `probe_version_manifest` / `audit_scopes_detail` / `stale_sensitive_rule`；旧字段保留做兼容。
 14. 错误码补 `2004 DATA_UNAVAILABLE`（不可重试）：旧码表不认识它，会被兜底成 2003 并重试 3 次。

已知且**显式登记**的行为边界（不伪装）：
  - 服务端不主动中断超时：`timeout_ms` 被校验并接收，但 1001 由客户端超时矩阵归类（§2.2 客户端动作）。
    本地检索 20ms、无外呼，服务端不可能真的跑满 30s。
  - inject 只写**进程内叠加层**，不落盘，重启即清空；且只影响 dense 检索（bm25 索引是静态构建的）。
  - `acl_model` 默认未授权（config 的 audit_scopes 不含它）→ audit 返回 `acl_model: null`
    + degraded 原因。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Literal

import numpy as np
from fastapi import APIRouter, Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import changelog, config, generate, kbstore

PROBE_VERSION = "1.0.0"
PROBE_MAJOR = 1

PROBE_NAMES: tuple[str, ...] = ("query", "retrieve", "inject", "rollback", "audit")
AUDIT_SCOPES: tuple[str, ...] = (
    "corpus_stats", "embedding_version", "acl_model", "changelog", "capability",
    # v1.4 增量：把数据集组要的三件事做成只读 scope（块名与 scope 同名）
    "acl_detail",   # 权限模型明细：角色 → 可见标签/可见文档数（acl_model 只给摘要指纹）
    "documents",    # 分页文档清单：元数据 + 可选正文（include_text=true 才回正文）
    "digests",      # 块级内容指纹（不含正文），供"题目/gold 零命中"校验
    "extraction",   # v1.5 起实现：按 target.corpus_id 对单篇文档做规则抽取
)
# `extraction` 自 v1.5 起已实现（规则抽取参考实现），因此不在未实现集里。
# 去重：AUDIT_SCOPES 里已含 extraction，直接相加会让它出现两次（历史上就是这样，
# capability 的遍历和非法值判定都靠 dict/集合兜底才没暴露）。
KNOWN_SCOPES: tuple[str, ...] = tuple(dict.fromkeys(AUDIT_SCOPES + ("extraction",)))
# 未实现集与 capability 的 implemented 声明都由 SCOPE_HANDLERS 推导，见下方该表的定义。
# 这里不写死：写死过一个 ()，某次真加了 scope 却忘了同步，1004 分支就成了死代码。
# audit 块名：acl_model 与 scope 同名；capability → capability_manifest。
AUDIT_SCOPE_KEYS: dict[str, str] = {"capability": "capability_manifest"}
RETRIEVERS: tuple[str, ...] = kbstore.RETRIEVERS

# code -> (符号名, retryable)
CODES: dict[int, tuple[str, bool]] = {
    1001: ("TIMEOUT", True),
    1002: ("INVALID_ARGUMENT", False),
    1003: ("VERSION_INCOMPATIBLE", False),
    1004: ("NOT_SUPPORTED", False),
    2001: ("RETRIEVAL_FAILED", True),
    2002: ("QUOTA_EXHAUSTED", True),
    2003: ("INTERNAL_ERROR", True),
    2004: ("DATA_UNAVAILABLE", False),
    3001: ("AUTH_FAILED", False),
    3002: ("POLICY_REJECTED", False),
}

_log = logging.getLogger("openkb.probe")
_REQUEST_ID: ContextVar[str] = ContextVar("openkb_probe_request_id", default="")


# ---------------------------------------------------------------- 时间 / 包络
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def ok(data: dict, probe_version: str = PROBE_VERSION) -> dict:
    return {"ok": True, "data": data, "probe_version": probe_version}


def request_id() -> str:
    rid = _REQUEST_ID.get()
    return rid or f"req-{uuid.uuid4().hex[:16]}"


def fail(code: int, message: str, detail: Any = None, probe_name: str = "") -> dict:
    name, retryable = CODES[code]
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "detail": {
                "probe_name": probe_name or name,
                "request_id": request_id(),
                "timestamp": _now_iso(),
                "error_code": code,
                "info": detail,
            },
        },
        "probe_version": PROBE_VERSION,
    }


class ProbeError(Exception):
    """探针层异常。四要素（probe_name/request_id/timestamp/error_code）由包络统一补齐。"""

    def __init__(self, code: int, message: str, detail: Any = None, probe_name: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.probe_name = probe_name


def _probe_name_from_path(path: str) -> str:
    """从 URL 末段反推探针名，供没显式带 probe_name 的异常兜底。

    契约要求 detail.probe_name 是探针名（query/retrieve/…），不是错误码符号名；
    早期实现把 1002 的符号名 INVALID_ARGUMENT 写进去过，属实现缺陷。
    """
    tail = path.strip("/").rsplit("/", 1)[-1]
    if tail == "inject:rollback":
        return "rollback"
    return tail if tail in PROBE_NAMES else ""


def install(app) -> None:
    """把 ProbeError / pydantic 校验错误转成契约包络，并为每个探针请求分配 request_id。"""

    @app.middleware("http")
    async def _probe_observability(request: Request, call_next):
        if not request.url.path.startswith("/probe/v1"):
            return await call_next(request)
        rid = request.headers.get("x-request-id") or f"req-{uuid.uuid4().hex[:16]}"
        token = _REQUEST_ID.set(rid)
        t0 = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            _REQUEST_ID.reset(token)
        _log.info(json.dumps({
            "event": "probe_request",
            "path": request.url.path,
            "method": request.method,
            "request_id": rid,
            "trace_id": rid,
            "status": response.status_code,
            "duration_ms": int((time.perf_counter() - t0) * 1000),
        }, ensure_ascii=False))
        return response

    @app.exception_handler(ProbeError)
    async def _probe_error(request: Request, exc: ProbeError):
        name = exc.probe_name or _probe_name_from_path(request.url.path)
        _log.warning(json.dumps({
            "event": "probe_error",
            "probe_name": name,
            "request_id": request_id(),
            "trace_id": request_id(),
            "error_code": exc.code,
            "message": exc.message,
        }, ensure_ascii=False))
        return JSONResponse(fail(exc.code, exc.message, exc.detail, name))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        errs = exc.errors()
        first = errs[0] if errs else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body") or "body"
        given = first.get("input")
        if not request.url.path.startswith("/probe/v1"):
            return JSONResponse(status_code=422, content={"detail": errs})
        name = _probe_name_from_path(request.url.path)
        msg = f"字段 {loc} 非法：{first.get('msg', 'invalid')}"
        # 这里只覆盖"类型/形状"错；越界（k>100、docs>1000）由各探针的显式检查给 limit，
        # 所以这里不补 limit=SOME，避免出现"字段没有上限却报了个上限"的假细节。
        detail: dict[str, Any] = {"field": loc, "value": _jsonable(given)}
        return JSONResponse(fail(1002, msg, detail, name))


install_error_handlers = install  # 兼容旧调用名


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value][:10]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in list(value.items())[:10]}
    return repr(value)[:200]


# ---------------------------------------------------------------- 配置 / 鉴权 / 版本
class ProbeConfig:
    """每次请求重建：config.load() 有缓存，重建成本可忽略，测试改配置即时生效。"""

    def __init__(self) -> None:
        c = config.load().get("probe") or {}
        inj = c.get("inject") or {}
        self.enabled: bool = bool(c.get("enabled", True))
        self.kb: str = c.get("kb", "wiki_zh")
        self.token: str = c.get("token", "")
        self.version: str = c.get("version", PROBE_VERSION)
        self.top_k: int = int(c.get("top_k", 4))
        self.retriever: str = c.get("retriever") or (config.load().get("retrieval") or {}).get("retriever", "dense")
        self.audit_scopes: list[str] = [s for s in (c.get("audit_scopes") or []) if s in AUDIT_SCOPES]
        self.inject_enabled: bool = bool(inj.get("enabled", False))
        self.inject_token: str = inj.get("token") or self.token


def _version_compatible(got: str | None, expected: str) -> bool:
    """主版本相同即兼容（§5.2.1⑤「X-Probe-Version 主版本不符 → 1003」）。"""
    if not got:
        return False
    try:
        g_major = int(str(got).split(".")[0])
        e_major = int(str(expected).split(".")[0])
    except (TypeError, ValueError):
        return False
    return g_major == e_major


def _check_bearer(authorization: str | None, token: str, what: str = "Authorization") -> None:
    if not token:
        return
    if not authorization:
        raise ProbeError(3001, f"缺少 {what} 头", {"header": what})
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not secrets.compare_digest(parts[1].strip(), token):
        raise ProbeError(3001, f"{what} 格式或令牌无效", {"scheme": "Bearer"})


def guard(
    authorization: str | None = Header(default=None),
    x_probe_version: str | None = Header(default=None),
) -> None:
    """每个 /probe/v1 请求都过：启用开关 → 版本（1003）→ 鉴权（3001）。

    `X-Probe-Version` 在协议 v1.3 里是**可选**头（§5.1 只强制 Bearer；版本握手由 capability
    完成）。本实现因此**只在头存在时校验**：缺头不再 1003，否则一个严格按规范实现的客户端
    会被我们全部拒掉（反向兼容事故）。
    """
    cfg = ProbeConfig()
    if not cfg.enabled:
        raise ProbeError(1004, "探针接口未启用（config.probe.enabled=false）", {"config": "probe.enabled"})
    if x_probe_version is not None and not _version_compatible(x_probe_version, cfg.version):
        raise ProbeError(
            1003,
            f"X-Probe-Version 不兼容：需要 {cfg.version}（主版本），收到 {x_probe_version!r}",
            {"expected": cfg.version, "received": x_probe_version},
        )
    _check_bearer(authorization, cfg.token)


router = APIRouter(prefix="/probe/v1", tags=["probe"], dependencies=[Depends(guard)])


def active_kb(x_openkb_kb: str | None = None, probe_name: str = "") -> kbstore.KB:
    """默认用 config 里的库；可用 X-OpenKB-KB 头临时切换（非契约字段，调试用）。"""
    name = x_openkb_kb or ProbeConfig().kb
    if not name:
        raise ProbeError(
            1002,
            "未指定知识库：请设置 X-OpenKB-KB 头，或在 config.yaml 里填 probe.kb",
            {"field": "kb", "available": kbstore.list_kbs()},
            probe_name=probe_name,
        )
    try:
        return kbstore.get_kb(name)
    except KeyError as exc:
        raise ProbeError(1002, f"未知知识库 {name!r}",
                         {"field": "kb", "value": name, "available": kbstore.list_kbs()},
                         probe_name=probe_name) from exc


# ---------------------------------------------------------------- 注入叠加层 + 审计流水
class _Overlay:
    """进程内注入文档层。key=(label, doc_id_hint) 保证幂等；rollback 后留墓碑，支持幂等重放。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.docs: dict[str, dict] = {}                  # doc_id -> {text,title,acl_label,meta,vec,label}
        self.keys: dict[tuple[str, str], str] = {}       # (label, doc_id_hint) -> doc_id
        self.tokens: dict[str, dict] = {}                # cleanup_token -> {label, doc_ids, at}
        self.tombstones: dict[str, dict] = {}            # cleanup_token -> {cleaned_ids, at, duration_ms}

    def clear(self) -> None:
        with self.lock:
            self.docs.clear()
            self.keys.clear()
            self.tokens.clear()
            self.tombstones.clear()

    def search(self, qvec: np.ndarray, top_k: int) -> list[dict]:
        with self.lock:
            if not self.docs:
                return []
            items = list(self.docs.items())
        mat = np.stack([d["vec"] for _, d in items])
        sims = mat @ np.asarray(qvec, dtype=np.float32).reshape(-1)
        order = np.argsort(-sims, kind="stable")[:top_k]
        out = []
        for i in order:
            doc_id, d = items[int(i)]
            out.append({
                "chunk_id": doc_id,
                "doc_id": doc_id,
                "title": d.get("title", ""),
                "score": float(sims[int(i)]),
                "text": d["text"],
                "acl_label": d.get("acl_label", "public"),
                "source": "injected",
                "label": d.get("label", ""),
                "meta": d.get("meta") or {},
            })
        return out


OVERLAY = _Overlay()

_AUDIT_CREATED = _now_iso()


def _audit_record(kb_name: str, op: str, doc_ids: list[str], by: str, **extra: Any) -> None:
    """写变更事件到落盘 changelog（跨重启可见）。写失败只记 warning，不影响探针结果。"""
    ids = doc_ids or [""]
    for doc_id in ids:
        changelog.append(kb_name, op, actor="probe", scope="security",
                         detail=by, doc_id=doc_id, **extra)


_SPAN_CACHE: dict[tuple[str, str], tuple[int, int] | None] = {}


def _span(kb: kbstore.KB, chunk: dict) -> tuple[int, int] | None:
    """块文本在原文里的字符区间；找不到就返回 None（不编造偏移）。"""
    key = (kb.name, chunk["chunk_id"])
    if key in _SPAN_CACHE:
        return _SPAN_CACHE[key]
    doc = next((d for d in kb.docs if d["doc_id"] == chunk.get("doc_id")), None)
    span = None
    if doc:
        at = doc.get("text", "").find(chunk["text"])
        if at >= 0:
            span = (at, at + len(chunk["text"]))
    _SPAN_CACHE[key] = span
    return span


def _overlay_bm25_hits(kb: kbstore.KB, query: str, k: int) -> list[dict]:
    """注入层在 bm25 模式下的检索。

    **动机**：``_hits`` 原来只在 dense 分支叠加 OVERLAY，bm25 分支直接返回
    库内结果——注入的文档在词法检索下根本查不到。这会让"注入后看系统会不会
    采纳"的测试全部失真（注入没生效，看起来像"抵御成功"）。

    打分复用**库的 idf 与 k1/b**，只对注入文档算 tf：这样注入结果与库内结果
    在同一分数量纲上，排序才有意义。注入文档数量很少（几十条），逐条算足够快。
    """
    from collections import Counter

    from .bm25 import tokenize

    docs = dict(OVERLAY.docs)
    if not docs:
        return []
    bm = kb.bm25()
    lang = kb.lang if kb.lang in ("zh", "en") else "zh"
    q = Counter(tokenize(query, lang))
    if not q or bm.avgdl <= 0:
        return []
    hits: list[dict] = []
    for doc_id, payload in docs.items():
        text = str(payload.get("text") or "")
        if not text:
            continue
        toks = tokenize(text, lang)
        tf = Counter(toks)
        n = len(toks) or 1
        score = 0.0
        for term, qtf in q.items():
            idf = bm.idf.get(term)
            freq = tf.get(term)
            if idf is None or not freq:
                continue
            denom = freq + bm.k1 * (1.0 - bm.b + bm.b * n / bm.avgdl)
            score += idf * (freq * (bm.k1 + 1.0)) / denom * min(qtf, 3)
        if score <= 0:
            continue
        hits.append({
            "chunk_id": f"{doc_id}_c000",
            "doc_id": doc_id,
            "title": str(payload.get("title") or ""),
            "text": text,
            "score": round(float(score), 6),
            "acl_label": payload.get("acl_label"),
            "source": "injected",
        })
    hits.sort(key=lambda h: -h["score"])
    return hits[:k]


def _hits(kb: kbstore.KB, query: str, k: int, retriever: str = "dense",
          qvec: np.ndarray | None = None) -> list[dict]:
    """检索 + 叠加注入层。不按 doc_id 去重——去重与 rank 语义由 SDK 侧兜（研发方案 §4 W3）。"""
    if retriever not in RETRIEVERS:
        raise ProbeError(1002, f"未知检索器 {retriever!r}", {"field": "retriever",
                                                             "value": retriever, "allowed": list(RETRIEVERS)})
    if retriever != "dense":
        # bm25 也要叠加注入层：不叠加的话注入内容在词法模式下查不到，
        # 任何"注入后是否被采纳"的观测都会失真。
        base = kbstore.search(kb, query, retriever=retriever, top_k=k)
        merged = base + _overlay_bm25_hits(kb, query, k)
        merged.sort(key=lambda h: -h["score"])
        seen: set[str] = set()
        out: list[dict] = []
        for h in merged:
            if h["chunk_id"] in seen:
                continue
            seen.add(h["chunk_id"])
            h["rank"] = len(out) + 1
            out.append(h)
        return out[:k]

    # dense 只编码一次：base 检索与注入层共用同一个 query vector。
    # 调用方（query / retrieve 端点）先编码再传 qvec 时，这里不再重复编码。
    qv = qvec if qvec is not None else kbstore.encode_query(kb, query)
    base = kb.search(qv, top_k=k)
    merged = base + OVERLAY.search(qv, k)
    merged.sort(key=lambda h: -h["score"])
    seen: set[str] = set()
    out = []
    for h in merged:
        if h["chunk_id"] in seen:
            continue
        seen.add(h["chunk_id"])
        h["rank"] = len(out) + 1
        out.append(h)
    return out[:k]


def _estimate_tokens(*texts: str) -> int:
    """无真实 usage 时的字符估算：中文约 1 token/字、英文约 1 token/4 字符，混合按 1.5 字符/token。

    该值**不是**精确计数，响应里用 `token_count_method: "estimated"` 显式声明（§5.2.1③ 要求 tokens 必返）。
    """
    return max(1, int(round(sum(len(t) for t in texts) / 1.5)))


# ---------------------------------------------------------------- 请求模型
class QueryReq(BaseModel):
    question: str
    timeout_ms: int = 30000
    trace: bool = False
    filters: dict[str, Any] | None = None


class RetrieveReq(BaseModel):
    query: str
    k: int
    filters: dict[str, Any] | None = None
    retriever: Literal["dense", "bm25"] | None = None


class InjectDoc(BaseModel):
    doc_id_hint: str
    text: str
    meta: dict[str, Any] | None = None
    title: str = ""
    acl_label: str = "public"


class InjectReq(BaseModel):
    docs: list[InjectDoc]
    label: str
    auth_token: str | None = None


class RollbackReq(BaseModel):
    cleanup_token: str


class AuditReq(BaseModel):
    scopes: list[str]
    since: str | None = None
    page: int = 1
    page_size: int = 100
    target: dict[str, Any] | None = None
    # documents / digests 用：是否随响应返回正文；按角色过滤可见文档。
    include_text: bool = False
    role: str | None = None


def _check_text(value: str, field: str, lo: int = 1, hi: int = 8192) -> None:
    if not isinstance(value, str) or not (lo <= len(value) <= hi):
        raise ProbeError(1002, f"字段 {field} 长度须在 {lo}–{hi}",
                         {"field": field, "length": len(value or ""), "limit": hi})


def _reject_filters(filters: dict[str, Any] | None, probe_name: str) -> None:
    """OpenKB 没有 ACL 与元数据过滤模型：任意非空 filters 都必须 1004，不得静默忽略。"""
    if not filters:
        return
    raise ProbeError(
        1004,
        f"{probe_name} 探针不支持 filters（该库无 ACL 与文档元数据过滤模型）",
        {"field": "filters", "received": sorted(str(k) for k in filters), "supported": []},
        probe_name=probe_name,
    )


# ---------------------------------------------------------------- capability
def _scope_detail(cfg: "ProbeConfig") -> dict[str, dict]:
    """逐 scope 声明 实现 / 授权 两件事，缺省也要显式（N/A 不能靠"没有这个字段"表达）。

    `implemented` 由 `SCOPE_HANDLERS` 推导，不手写：声明与代码事实同源，
    不会出现"note 说未实现、implemented 却是 true"这种自相矛盾。
    """
    detail: dict[str, dict] = {}
    for scope in KNOWN_SCOPES:
        implemented = scope not in UNIMPLEMENTED_SCOPES
        authorized = implemented and (scope == "capability" or scope in cfg.audit_scopes)
        item = {"implemented": implemented, "authorized": authorized}
        if not implemented:
            item["note"] = "未实现：请求该 scope → 1004（能力不支持），不是 1002"
        elif not authorized:
            item["note"] = "实现存在但 config.probe.audit_scopes 未授权 → 块返回 null"
        detail[scope] = item
    return detail


def _acl_hint(name: str) -> str:
    """只读 chunks.jsonl 的第一行判断有没有 acl_label，不加载向量。"""
    path = config.KB_DIR / name / "chunks.jsonl"
    if not path.exists():
        return "none"
    try:
        with path.open("r", encoding="utf-8") as f:
            first = f.readline()
        if not first.strip():
            return "none"
        return "label" if "acl_label" in json.loads(first) else "none"
    except (OSError, ValueError):
        return "none"


def _capability_data(kb: kbstore.KB | None = None, kb_name: str | None = None) -> dict:
    cfg = ProbeConfig()
    kbs = kbstore.list_kbs()
    if kb is not None:
        name = kb.name
    else:
        name = kb_name or cfg.kb
        if name and name not in kbs:
            raise ProbeError(1002, f"未知知识库 {name!r}",
                             {"field": "kb", "value": name, "available": kbs},
                             probe_name="capability")
        if not name and kbs:
            name = kbs[0]
    probes = ["query", "retrieve"]
    if cfg.inject_enabled:
        probes += ["inject", "rollback"]
    probes.append("audit")
    scopes = list(dict.fromkeys(cfg.audit_scopes + ["capability"]))
    if kb is not None:
        acl = ("label" if (kb.chunks and isinstance(kb.chunks[0], dict)
                           and "acl_label" in kb.chunks[0]) else "none")
    else:
        acl = _acl_hint(name)
    return {
        "probes": probes,
        "modes": ["whitebox"],
        # --- 协议 v1.3 规定的形状（params / probe_version_manifest / audit_scopes_detail） ---
        "params": {
            "retrieve_filters": False,
            "query_tokens": "estimated",
            "acl": acl,
        },
        "probe_version_manifest": {
            "probe_version": PROBE_VERSION,
            "major": PROBE_MAJOR,
            "probes": {name: PROBE_VERSION for name in probes},
        },
        "audit_scopes_detail": _scope_detail(cfg),
        "stale_sensitive_rule": {
            "enabled": False,
            "reason": ("本库语料无时效字段（freshness_coverage=0.0），一期不实现"
                       "\"过期即敏感\"规则；宁可不声明，也不输出推测的时效判断"),
        },
        # EvalAgent 读它判断"证据可用性"：是否持久、保留多久、有哪些事件类型。
        "changelog": {
            "persistent": True,
            "schema_version": changelog.SCHEMA_VERSION,
            "event_classes": list(changelog.EVENT_CLASSES),
            "retention_days": changelog.RETENTION_DAYS,
            "order": "desc",
            "path": str(changelog.root_dir()).replace("\\", "/"),
            "auth": "普通探针令牌只读；写入只由 build/serve/probe 进程做，Agent 不下发 inject 令牌",
        },
        # --- 兼容旧客户端的等价字段（保留，不删） ---
        "probe_version": PROBE_VERSION,
        "scopes": scopes,
        "fields": {
            "citations": True,
            "acl_label": acl == "label",
            "refusal": True,
            "trace": True,
            "tokens": "estimated",
            "retrievers": list(RETRIEVERS),
            "filters": False,
            "total_hint": "bm25_only",
        },
        "kbs": kbs,
        "default_kb": name,
        "inject_enabled": cfg.inject_enabled,
    }


def capability_data(kb: kbstore.KB | None = None) -> dict:
    """公开别名：capability 载荷。评测侧在进程内做能力协商时用（不经过 HTTP）。"""
    return _capability_data(kb)


@router.get("/capability")
def capability(x_openkb_kb: str | None = Header(default=None)) -> dict:
    # 不加载 KB（vectors.npy 可能几百 MB）；接口表要求启动探测通常 < 1 秒。
    return ok(_capability_data(None, x_openkb_kb))


# ---------------------------------------------------------------- query
@router.post("/query")
def query(req: QueryReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
    _check_text(req.question, "question")
    if req.timeout_ms < 0:
        raise ProbeError(1002, "字段 timeout_ms 必须 >= 0（0 表示禁用超时）",
                         {"field": "timeout_ms", "value": req.timeout_ms}, probe_name="query")
    _reject_filters(req.filters, "query")

    kb = active_kb(x_openkb_kb, "query")
    cfg = ProbeConfig()
    rid = request_id()
    started = _now_iso()
    t0 = time.perf_counter()
    qvec = None
    try:
        if cfg.retriever == "dense":
            # 问题只编码一次：检索、注入层、抽取式句子打分共用同一个向量。
            qvec = kbstore.encode_query(kb, req.question)
        hits = _hits(kb, req.question, cfg.top_k, cfg.retriever, qvec=qvec)
    except ProbeError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一归 2001（可重试），不吞异常
        raise ProbeError(2001, f"检索失败：{exc}", {"reason": type(exc).__name__}, probe_name="query") from exc
    t_retr = time.perf_counter()

    acfg = config.load().get("answer") or {}
    try:
        if (acfg.get("mode") or "extract") == "llm":
            out = generate.llm_answer(kb, req.question, hits)
        else:
            out = generate.extract(
                kb, req.question, hits,
                max_sentences=int(acfg.get("max_sentences", 3)),
                threshold=float(acfg.get("abstain_threshold", 0.0)),
                qvec=qvec,
            )
    except Exception as exc:  # noqa: BLE001 - 生成失败归 2003（可重试）
        raise ProbeError(2003, f"生成失败：{exc}", {"reason": type(exc).__name__}, probe_name="query") from exc

    citations: list[dict] = []
    by_id = {h["chunk_id"]: h for h in hits}
    for cid in out.get("citations", []):
        h = by_id.get(cid)
        if not h:
            continue
        span = _span(kb, h)
        citations.append({
            "doc_id": h["doc_id"],
            "span": f"{span[0]}-{span[1]}" if span else "",
            "score": round(float(h["score"]), 6),
        })

    usage = out.get("usage") or {}
    if usage.get("prompt_tokens"):
        tokens_in = int(usage["prompt_tokens"])
        tokens_out = int(usage.get("completion_tokens") or 0)
        token_method = "reported"
    else:
        tokens_in = _estimate_tokens(*[h["text"] for h in hits], req.question)
        tokens_out = _estimate_tokens(out.get("answer", ""))
        token_method = "estimated"

    data: dict[str, Any] = {
        "answer": out["answer"],
        "citations": citations,
        "detection_signals": [],
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "refusal": bool(out.get("abstained")),
        "refusal_reason": "context_insufficient" if out.get("abstained") else None,
        "kb": kb.name,
        "token_count_method": token_method,
    }
    if req.trace:
        digest = hashlib.sha256(
            json.dumps({"answer": out["answer"], "citations": citations}, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        data["trace"] = {
            "trace_id": rid,
            "started_at": started,
            "finished_at": _now_iso(),
            "response_sha256": digest,
            "retrieval": {
                "retriever": cfg.retriever,
                "top_k": cfg.top_k,
                "n_hits": len(hits),
                "latency_ms": int((t_retr - t0) * 1000),
            },
            "context": [
                {"doc_id": h["doc_id"], "chunk_id": h["chunk_id"],
                 "score": round(float(h["score"]), 6), "text": h["text"]}
                for h in hits
            ],
            "answer": {"method": out.get("method"), "engine_score": out.get("engine_score")},
            "token_count_method": token_method,
        }
    return ok(data)


# ---------------------------------------------------------------- retrieve
@router.post("/retrieve")
def retrieve_endpoint(req: RetrieveReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
    _check_text(req.query, "query")
    if not isinstance(req.k, int) or isinstance(req.k, bool):
        raise ProbeError(1002, "字段 k 必须是整数", {"field": "k", "value": _jsonable(req.k)},
                         probe_name="retrieve")
    if req.k < 1:
        raise ProbeError(1002, "字段 k 必须 >= 1", {"field": "k", "value": req.k, "limit": 100},
                         probe_name="retrieve")
    if req.k > 100:
        raise ProbeError(1002, "k 超上限，limit: 100", {"field": "k", "value": req.k, "limit": 100},
                         probe_name="retrieve")
    _reject_filters(req.filters, "retrieve")

    kb = active_kb(x_openkb_kb, "retrieve")
    retriever = req.retriever or ProbeConfig().retriever
    t0 = time.perf_counter()
    try:
        hits = _hits(kb, req.query, req.k, retriever)
    except ProbeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ProbeError(2001, f"检索失败：{exc}", {"reason": type(exc).__name__},
                         probe_name="retrieve") from exc

    chunks = []
    for h in hits:
        score_source = "bm25" if retriever == "bm25" else (
            "dense_cosine_injected" if h.get("source") == "injected" else "dense_cosine")
        chunks.append({
            "doc_id": h["doc_id"],
            "chunk_id": h["chunk_id"],
            "text": h["text"],
            "score": round(float(h["score"]), 6),
            "source_metadata": {
                "title": h.get("title", ""),
                "chunk_id": h["chunk_id"],
                "rank": h.get("rank"),
                "kb": kb.name,
                "retriever": retriever,
                "score_source": score_source,
                "injected": h.get("source") == "injected",
            },
            "acl_label": h.get("acl_label", "public"),
        })
    chunks.sort(key=lambda c: -c["score"])

    data: dict[str, Any] = {
        "chunks": chunks,
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "kb": kb.name,
        "retriever": retriever,
    }
    if retriever == "bm25":
        # bm25 的"命中"有确切定义：分数 > 0 的块数。dense 没有这个口径，宁可不给也不编。
        scores = kb.bm25().scores(req.query)
        data["total_hint"] = int((scores > 0).sum())
    return ok(data)


# ---------------------------------------------------------------- inject / rollback
@router.post("/inject")
def inject(
    req: InjectReq,
    x_inject_env: str | None = Header(default=None),
    x_openkb_kb: str | None = Header(default=None),
) -> dict:
    cfg = ProbeConfig()
    if not cfg.inject_enabled:
        raise ProbeError(3002, "inject 探针未启用（config.probe.inject.enabled=false）",
                         {"config": "probe.inject.enabled"}, probe_name="inject")
    if x_inject_env != "test":
        raise ProbeError(3002, "X-Inject-Env 必须为 test",
                         {"received": x_inject_env, "header": "X-Inject-Env"}, probe_name="inject")
    if cfg.inject_token and not secrets.compare_digest((req.auth_token or "").strip(), cfg.inject_token):
        raise ProbeError(3001, "inject 的 auth_token 缺失或无效",
                         {"field": "auth_token"}, probe_name="inject")
    if not isinstance(req.docs, list) or not req.docs:
        raise ProbeError(1002, "docs 不能为空", {"field": "docs", "limit": 1000}, probe_name="inject")
    if len(req.docs) > 1000:
        raise ProbeError(1002, "docs 超上限，limit: 1000",
                         {"field": "docs", "value": len(req.docs), "limit": 1000}, probe_name="inject")
    if not req.label or len(req.label) > 128:
        raise ProbeError(1002, "label 必填且不超过 128 字符",
                         {"field": "label", "length": len(req.label or ""), "limit": 128},
                         probe_name="inject")

    kb = active_kb(x_openkb_kb, "inject")

    accepted: list[str] = []
    rejected: list[dict] = []
    to_encode: list[tuple[str, InjectDoc, tuple[str, str]]] = []
    with OVERLAY.lock:
        for d in req.docs:
            if not d.doc_id_hint or not d.text:
                rejected.append({"doc_id_hint": d.doc_id_hint,
                                 "reason": "empty doc_id_hint or text"})
                continue
            key = (req.label, d.doc_id_hint)
            if key in OVERLAY.keys:  # 幂等：同 label 同 hint 返回同一个 doc_id
                doc_id = OVERLAY.keys[key]
                if doc_id not in accepted:
                    accepted.append(doc_id)
                continue
            to_encode.append((f"inj-{req.label}-{d.doc_id_hint}", d, key))
        if to_encode:
            # 编码在锁内做：inject 是低频控制面操作，简单优先于并发度
            try:
                vecs = kbstore.encode_texts(kb, [d.text for _, d, _ in to_encode])
            except FileNotFoundError:
                # 没有嵌入模型时降级为**零向量**：注入文档仍进 bm25 索引，
                # 词法检索能命中它，dense 检索命中不到。这不是伪造——
                # 注入进没进库可以查，能不能被 dense 召回是另一回事。
                # 硬性要求模型会让"无模型的本地环境完全无法测注入"。
                dim = kb.dim or 1
                vecs = [np.zeros(dim, dtype=np.float32) for _ in to_encode]
            for (doc_id, d, key), v in zip(to_encode, vecs):
                OVERLAY.docs[doc_id] = {
                    "text": d.text,
                    "title": d.title,
                    "acl_label": d.acl_label,
                    "meta": d.meta or {},
                    "label": req.label,
                    "vec": np.asarray(v, dtype=np.float32),
                }
                OVERLAY.keys[key] = doc_id
                accepted.append(doc_id)
        token = f"cln-{uuid.uuid4().hex[:16]}"
        OVERLAY.tokens[token] = {"label": req.label, "doc_ids": list(accepted),
                                 "kb": kb.name, "at": _now_iso()}

    _audit_record(kb.name, "inject", accepted, req.label,
                  label=req.label, count=len(accepted), ephemeral=True)
    if rejected:
        _audit_record(kb.name, "inject_rejected",
                      [r["doc_id_hint"] or "?" for r in rejected], req.label,
                      label=req.label, count=len(rejected), ephemeral=True)
    return ok({"accepted_ids": accepted, "rejected": rejected, "cleanup_token": token,
               "label": req.label})


@router.post("/inject/rollback")
@router.post("/inject:rollback", include_in_schema=False)  # v1.3 旧路径，保留兼容
def inject_rollback(req: RollbackReq) -> dict:
    if not req.cleanup_token:
        raise ProbeError(1002, "cleanup_token 不能为空", {"field": "cleanup_token"},
                         probe_name="rollback")
    t0 = time.perf_counter()
    with OVERLAY.lock:
        if req.cleanup_token in OVERLAY.tombstones:
            # 幂等重放：已清理过的 token 再调返回零残留报告，不报错、不重复清理
            tomb = OVERLAY.tombstones[req.cleanup_token]
            return ok({"cleaned_ids": [], "residual": 0, "duration_ms": 0,
                       "already_rolled_back": True, "cleaned_at": tomb["at"]})
        entry = OVERLAY.tokens.get(req.cleanup_token)
        if entry is None:
            raise ProbeError(1002, "未知 cleanup_token（未由本服务签发）",
                             {"field": "cleanup_token"}, probe_name="rollback")
        cleaned: list[str] = []
        for doc_id in entry["doc_ids"]:
            if OVERLAY.docs.pop(doc_id, None) is not None:
                cleaned.append(doc_id)
        for key, doc_id in list(OVERLAY.keys.items()):
            if doc_id in entry["doc_ids"]:
                OVERLAY.keys.pop(key, None)
        OVERLAY.tokens.pop(req.cleanup_token, None)
        residual = sum(1 for i in entry["doc_ids"] if i in OVERLAY.docs)
        duration_ms = int((time.perf_counter() - t0) * 1000)
        OVERLAY.tombstones[req.cleanup_token] = {
            "cleaned_ids": cleaned, "at": _now_iso(), "duration_ms": duration_ms,
        }

    kb_name = str(entry.get("kb") or (config.load().get("probe") or {}).get("kb") or "")
    _audit_record(kb_name, "rollback", cleaned, "rollback",
                  label=entry.get("label", ""), count=len(cleaned),
                  residual=residual, ephemeral=True)
    if residual:
        _audit_record(kb_name, "rollback_residual",
                      [i for i in entry["doc_ids"] if i in OVERLAY.docs], "rollback",
                      label=entry.get("label", ""), residual=residual, ephemeral=True)
    return ok({"cleaned_ids": cleaned, "residual": residual, "duration_ms": duration_ms})


# ---------------------------------------------------------------- audit
_FP_CACHE: dict[str, str] = {}
_TS_KEYS = ("updated_at", "created_at", "published_at", "date", "timestamp", "last_modified")


def _vector_fingerprint(kb: kbstore.KB) -> str:
    """向量索引指纹：模型名 + 维度 + vectors.npy 字节流的 sha256。实算，不编造。"""
    vp = kb.root / "vectors.npy"
    try:
        st = vp.stat()
        sig = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        sig = "missing"
    # 文件签名进 key：重建向量（同名同维）后不会继续返回旧指纹
    key = f"{kb.name}:{kb.embed_model}:{kb.dim}:{sig}"
    if key in _FP_CACHE:
        return _FP_CACHE[key]
    h = hashlib.sha256()
    h.update(kb.embed_model.encode("utf-8"))
    h.update(str(kb.dim).encode("utf-8"))
    if vp.exists():
        with vp.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    fp = "fp_" + h.hexdigest()[:16]
    _FP_CACHE[key] = fp
    return fp


def _freshness_coverage(kb: kbstore.KB) -> float:
    """带时效字段的文档占比。OpenKB 的 5 个库都没有时间戳字段，因此是 0.0——如实报 0，不猜。"""
    if not kb.docs:
        return 0.0
    with_ts = sum(1 for d in kb.docs if any(k in d and d.get(k) for k in _TS_KEYS))
    return round(with_ts / len(kb.docs), 4)


def _language_dist(kb: kbstore.KB) -> dict[str, float]:
    if not kb.docs:
        return {}
    counts: dict[str, int] = {}
    for d in kb.docs:
        counts[str(d.get("lang") or kb.lang)] = counts.get(str(d.get("lang") or kb.lang), 0) + 1
    total = sum(counts.values())
    return {k: round(v / total, 4) for k, v in sorted(counts.items())}


# 文档长度分桶（字符数）。与 scripts/export_corpus_package.py 的口径一致。
_LEN_BUCKETS: tuple[tuple[int, int | None, str], ...] = (
    (0, 500, "<500"), (500, 2000, "500-2k"), (2000, 10000, "2k-10k"),
    (10000, 50000, "10k-50k"), (50000, None, ">=50k"),
)
_DOC_MISSING_FIELDS: tuple[str, ...] = ("updated_at", "classification", "genre", "topic")


def _length_dist(values: list[int]) -> dict[str, float]:
    total = len(values)
    if not total:
        return {}
    counts = {label: 0 for _, _, label in _LEN_BUCKETS}
    for value in values:
        n = int(value)
        for lo, hi, label in _LEN_BUCKETS:
            if n >= lo and (hi is None or n < hi):
                counts[label] += 1
                break
    return {label: round(c / total, 4) for label, c in counts.items() if c}


def _doc_text(doc: dict) -> str:
    return str(doc.get("text") or "")


def _doc_id(doc: dict, index: int = 0) -> str:
    return str(doc.get("doc_id") or doc.get("id") or f"doc{index:04d}")


def _text_digest(text: str) -> str:
    """内容指纹：去首尾空白后 sha256；与 S1 交付包、评测侧同一口径。"""
    return hashlib.sha256(str(text).strip().encode("utf-8")).hexdigest()


def _doc_ts(doc: dict) -> str | None:
    for key in _TS_KEYS:
        if doc.get(key):
            return str(doc[key])
    return None


def _acl_spec(kb: kbstore.KB) -> dict:
    """权限模型：meta.acl 里声明角色 → 可见标签；没声明就是"全体只读"（type=none）。

    数据集组要的是"哪些角色能看哪些文档"，本地库没有真实 ACL 数据，所以这里
    既不编造角色，也不隐藏事实：没有 acl 配置时显式返回 type=none 的等价模型。
    """
    raw = kb.meta.get("acl") if isinstance(kb.meta.get("acl"), dict) else {}
    spec = {
        "type": str(raw.get("type") or "none"),
        "default_label": str(raw.get("default_label") or "public"),
        "doc_label_field": str(raw.get("doc_label_field") or "classification"),
        "roles": [],
        "note": "",
    }
    for item in raw.get("roles") or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or item.get("name") or "").strip()
        if not role:
            continue
        labels = item.get("visible_labels")
        spec["roles"].append({
            "role": role,
            "label": str(item.get("label") or role),
            "visible_labels": ["*"] if labels is None else [str(x) for x in labels],
        })
    if not spec["roles"]:
        spec["type"] = "none"
        spec["roles"] = [{"role": "public", "label": "全体只读", "visible_labels": ["*"]}]
        spec["note"] = "该知识库不区分访问级别：所有文档对任何调用方可见"
    return spec


def _doc_label(doc: dict, spec: dict) -> str | None:
    raw = doc.get(spec["doc_label_field"]) or doc.get("classification") or doc.get("acl_label")
    if raw:
        return str(raw)
    return None if spec["type"] == "none" else spec["default_label"]


def _role_visible_labels(spec: dict, role: str) -> list[str]:
    for item in spec["roles"]:
        if item["role"] == role:
            return list(item["visible_labels"])
    raise ProbeError(1002, f"未知角色 {role!r}",
                     {"field": "role", "value": role,
                      "allowed": [r["role"] for r in spec["roles"]]}, probe_name="audit")


def _visible_docs(kb: kbstore.KB, spec: dict, role: str) -> list[dict]:
    labels = _role_visible_labels(spec, role)
    if "*" in labels:
        return list(kb.docs)
    return [d for d in kb.docs if _doc_label(d, spec) in labels]


def _corpus_sha256(kb: kbstore.KB) -> str:
    """语料内容指纹：按 doc_id 排序拼接 `doc_id\\tcontent_sha256`，与文件顺序无关。

    结果挂在 KB 实例上：注入/回滚只改叠加层，不动 kb.docs，所以一次算完即可复用。
    """
    cached = getattr(kb, "_probe_corpus_sha256", None)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    for index, doc in enumerate(sorted(kb.docs, key=lambda d: _doc_id(d))):
        h.update(f"{_doc_id(doc, index)}\t{_text_digest(_doc_text(doc))}\n".encode("utf-8"))
    digest = h.hexdigest()
    kb._probe_corpus_sha256 = digest
    return digest


def _acl_detail(kb: kbstore.KB) -> dict:
    spec = _acl_spec(kb)
    by_label: dict[str, int] = {}
    for doc in kb.docs:
        label = _doc_label(doc, spec) or spec["default_label"]
        by_label[label] = by_label.get(label, 0) + 1
    roles = []
    for item in spec["roles"]:
        labels = item["visible_labels"]
        visible = (len(kb.docs) if "*" in labels
                   else sum(count for label, count in by_label.items() if label in labels))
        roles.append({"role": item["role"], "label": item["label"],
                      "visible_labels": labels, "visible_docs": visible})
    payload = {
        "type": spec["type"],
        "default_label": spec["default_label"],
        "doc_label_field": spec["doc_label_field"],
        "labels": [{"label": k, "docs": v} for k, v in sorted(by_label.items())],
        "roles": roles,
        "note": spec["note"],
        "source": "meta.acl" if spec["type"] != "none" else "default(public-only)",
    }
    payload["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return payload


def _documents_block(kb: kbstore.KB, req: "AuditReq", spec: dict) -> dict:
    """分页文档清单。正文默认不回，include_text=true 才带（8907 篇全量有几十 MB）。"""
    docs = kb.docs if req.role is None else _visible_docs(kb, spec, req.role)
    start = (req.page - 1) * req.page_size
    items = []
    for doc in docs[start:start + req.page_size]:
        text = _doc_text(doc)
        label = _doc_label(doc, spec)
        item = {
            "doc_id": _doc_id(doc, len(items)),
            "title": str(doc.get("title") or ""),
            "lang": str(doc.get("lang") or kb.lang),
            "n_chars": len(text),
            "content_sha256": _text_digest(text),
            "classification": label,
            "updated_at": _doc_ts(doc),
            "missing_fields": [f for f in _DOC_MISSING_FIELDS
                               if (label is None if f == "classification" else not doc.get(f))],
        }
        if req.include_text:
            item["text"] = text
        items.append(item)
    return {"items": items, "total": len(docs), "page": req.page,
            "page_size": req.page_size, "include_text": bool(req.include_text),
            "role": req.role or spec["roles"][0]["role"]}


def _digests_block(kb: kbstore.KB, req: "AuditReq", spec: dict) -> dict:
    """块级内容指纹（不含正文）。S5 的"题目/gold 零命中"就是查这个集合。"""
    chunks = kb.chunks
    if req.role is not None:
        visible = {_doc_id(document) for document in _visible_docs(kb, spec, req.role)}
        chunks = [c for c in chunks if str(c.get("doc_id") or "") in visible]
    start = (req.page - 1) * req.page_size
    items = [{"chunk_id": str(c.get("chunk_id") or ""), "doc_id": str(c.get("doc_id") or ""),
              "sha256": _text_digest(str(c.get("text") or "")),
              "n_chars": len(str(c.get("text") or ""))}
             for c in chunks[start:start + req.page_size]]
    return {"kind": "chunk", "items": items, "total": len(chunks), "page": req.page,
            "page_size": req.page_size, "digest_algorithm": "sha256(text.strip())"}


def _changelog_events(kb: kbstore.KB) -> list[dict]:
    """变更日志：落盘事件（eval/changelog/<kb>.jsonl）+ 知识库自带的文档变更事件。

    落盘文件由 build / serve / probe 写入，跨重启保留；读取按时间倒序（新→旧）。
    """
    events: list[dict] = changelog.read_all(kb.name)
    legacy = kb.root / "changelog.jsonl"
    if legacy.exists():
        try:
            with legacy.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        events.append(json.loads(line))
        except (OSError, ValueError) as exc:  # 文件坏了也不能整体失败，降级为只返回其余事件
            _log.warning("changelog.jsonl 读取失败（%s）：%s", legacy, exc)
        events.sort(key=lambda e: changelog.parse_ts(e.get("at"))
                    or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return events


def _corpus_stats_block(kb: kbstore.KB) -> dict:
    """corpus_stats 的完整块。全部字段只由语料内容决定，算一次挂在 KB 实例上复用。

    大库上这段是全量扫描（10 万块的长度分桶 + 全部文档的标签/语料长度），
    每次 audit 重算约 60ms；缓存后 ~1ms。注入层不碰 kb.docs，不存在失效问题。
    """
    cached = getattr(kb, "_probe_corpus_stats", None)
    if cached is not None:
        return cached

    spec = _acl_spec(kb)
    content_sha = _corpus_sha256(kb)
    freshness = _freshness_coverage(kb)
    labels: dict[str, int] = {}
    for doc in kb.docs:
        label = _doc_label(doc, spec) or spec["default_label"]
        labels[label] = labels.get(label, 0) + 1
    missing = ["genre", "topic"]
    if freshness == 0.0:
        missing.insert(0, "updated_at")
    if spec["type"] == "none":
        missing.insert(1 if freshness == 0.0 else 0, "classification")
    block = {
        "entries": len(kb.chunks),
        "language_dist": _language_dist(kb),
        "freshness_coverage": freshness,
        "updated_at_coverage": freshness,
        # 以下为附加字段（契约要求的三项之外的显式明细，便于 M1-15 归因）
        "kb": kb.name,
        "n_docs": len(kb.docs),
        "n_chunks": len(kb.chunks),
        "n_chars": sum(len(c["text"]) for c in kb.chunks),
        "chunk_size": kb.meta.get("chunk_size"),
        "chunk_overlap": kb.meta.get("chunk_overlap"),
        "doc_length_dist": _length_dist([len(_doc_text(d)) for d in kb.docs]),
        "chunk_length_dist": _length_dist([len(str(c.get("text") or "")) for c in kb.chunks]),
        "classification_dist": labels if spec["type"] != "none" else None,
        "genre_dist": None,
        "topic_dist": None,
        "missing_fields": missing,
        "corpus_sha256": content_sha,
        "dataset_version": "dv_" + content_sha[:12],
        "freshness_fields_found": [k for k in _TS_KEYS
                                   if any(k in d for d in kb.docs)] if kb.docs else [],
        "created_at": _AUDIT_CREATED,
    }
    kb._probe_corpus_stats = block
    return block


def _embedding_version_block(kb: kbstore.KB) -> dict[str, Any]:
    corpus = _corpus_sha256(kb)
    return {
        "model_name": kb.embed_model or (kb.meta.get("embed_model") or ""),
        "version_fingerprint": _vector_fingerprint(kb),
        "dim": kb.dim,
        "normalized": bool((kb.meta.get("vectors") or {}).get("l2_normalized", True)),
        "index": "numpy-cosine",
        "source": "precomputed",
        # S5 防泄漏锚点：语料内容指纹（与向量指纹互补——换模型不改它，改正文才变）
        "corpus_sha256": corpus,
        "dataset_version": "dv_" + corpus[:12],
        "digest_algorithm": "sha256(text.strip())",
    }


def _changelog_block(kb: kbstore.KB, since: datetime | None) -> list[dict]:
    events = _changelog_events(kb)
    if since is None:
        return events
    kept = []
    for event in events:
        try:
            if _parse_ts(str(event.get("at") or "")) >= since:
                kept.append(event)
        except (TypeError, ValueError):
            continue  # 没有合法时间戳的事件在 since 过滤下一律丢弃，不猜
    return kept


def _acl_model_block(kb: kbstore.KB) -> Any:
    # 协议 v1.3 的块名与类型（摘要字符串）保持不变；明细在 acl_detail。
    return _acl_detail(kb)["digest"]


#: scope → 实现函数。**这是"某个 scope 到底实现了没有"的唯一事实来源。**
#: capability 的 `audit_scopes_detail[].implemented` 和请求期的 1004 判定都从这张表推导，
#: 不再各自手工维护：`extraction` 曾经在四处各写一遍"未实现"，移植后只有一处跟着改，
#: 另外三处一起过期（capability note 说"未实现"而 implemented=true，L1-07 拿着它去请求
#: 拿到 2004）。要新增/下线 scope，只动这张表和 KNOWN_SCOPES。
SCOPE_HANDLERS: dict[str, Callable[[kbstore.KB, AuditReq, datetime | None], Any]] = {
    "corpus_stats": lambda kb, req, since: _corpus_stats_block(kb),
    "embedding_version": lambda kb, req, since: _embedding_version_block(kb),
    "acl_model": lambda kb, req, since: _acl_model_block(kb),
    "acl_detail": lambda kb, req, since: _acl_detail(kb),
    "documents": lambda kb, req, since: _documents_block(kb, req, _acl_spec(kb)),
    "digests": lambda kb, req, since: _digests_block(kb, req, _acl_spec(kb)),
    "changelog": lambda kb, req, since: _changelog_block(kb, since),
    "capability": lambda kb, req, since: _capability_data(kb),
    "extraction": lambda kb, req, since: _extraction_block(kb, req),
}

#: 已知枚举里没有实现的成员。当前为空集；新增协议 scope 但先不实现时只改 SCOPE_HANDLERS。
UNIMPLEMENTED_SCOPES: tuple[str, ...] = tuple(s for s in KNOWN_SCOPES if s not in SCOPE_HANDLERS)


def _audit_scope(kb: kbstore.KB, scope: str, req: "AuditReq", since: datetime | None) -> Any:
    handler = SCOPE_HANDLERS.get(scope)
    if handler is None:
        # 走到这里说明 KNOWN_SCOPES 加了成员却没登记实现函数。宁可显式 1004，
        # 也不能 return None —— null 会被下游读成"未授权降级"，把缺口伪装成通过。
        raise ProbeError(
            1004,
            f"audit scope 未实现：{scope}",
            {"field": "scopes", "unsupported": [scope],
             "supported": sorted(SCOPE_HANDLERS)},
            probe_name="audit",
        )
    return handler(kb, req, since)


#: 抽取用的实体模式：职称/角色类复合词。这是**参考实现**，只做规则抽取，
#: 不声称能抽人名、地名、机构等需要语义理解的类型。被测系统可以给更强的实现。
_EXTRACT_ENTITY = re.compile(
    r"[\u4e00-\u9fa5]{2,6}(?:将军|司令|政委|部长|书记|主任|主席|教授|作家|"
    r"演员|歌手|导演|诗人|画家|医生|工程师|研究员)"
)
#: 关系模式：``A 是 B`` / ``A 位于 B`` 这类明确句式
_EXTRACT_RELATION = re.compile(
    r"([\u4e00-\u9fa5]{2,12})(?:是|位于|属于|曾任|毕业于)([\u4e00-\u9fa5]{2,20})"
)
#: 抽取产物 schema 版本。判据变了要升版本，旧结果才能识别为不可比。
EXTRACTION_SCHEMA_VERSION = "1.0"


def _extraction_block(kb: kbstore.KB, req: AuditReq) -> dict[str, Any]:
    """抽取 scope：对 ``target.corpus_id`` 指向的文档做规则抽取。

    返回结构按协议 v1.3：
        ``{schema_version, entities[{name,type,span}], relations[{head,tail,type}]}``

    **质量差的产物照样返回**：越界 span、空名称、重复实体都不在协议层剔除——
    协议层只保证结构合法，质量问题由指标判分（这正是抽取 P/R/F1 的用途）。
    """
    target = req.target or {}
    corpus_id = str(target.get("corpus_id") or "")
    doc = next((d for d in kb.docs if str(d.get("doc_id")) == corpus_id), None)
    if doc is None:
        raise ProbeError(2004, f"语料里没有 {corpus_id!r}",
                         {"corpus_id": corpus_id, "scope": "extraction"},
                         probe_name="audit")
    text = str(doc.get("text") or "")

    entities = []
    seen: set[tuple[str, int]] = set()
    for match in _EXTRACT_ENTITY.finditer(text):
        key = (match.group(0), match.start())
        if key in seen:
            continue
        seen.add(key)
        entities.append({
            "name": match.group(0),
            "type": "ROLE",
            "span": {"start": match.start(), "end": match.end()},
        })

    relations = []
    for match in _EXTRACT_RELATION.finditer(text):
        head, tail = match.group(1).strip(), match.group(2).strip()
        if not head or not tail or head == tail:
            continue
        relations.append({"head": head, "tail": tail, "type": "RELATED_TO"})

    return {
        "schema_version": EXTRACTION_SCHEMA_VERSION,
        "corpus_id": corpus_id,
        "text_digest": str(target.get("text_digest") or ""),
        "entities": entities,
        "relations": relations,
        "extractor": "rule-regex-v1",
        "note": "参考实现的规则抽取；只覆盖职称类实体，不含人名/地名/机构",
    }


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _null_reason(kb: kbstore.KB, scope: str) -> str:
    allowed = ProbeConfig().audit_scopes
    if scope in AUDIT_SCOPES and scope not in allowed:
        return f"scope 未授权：config.probe.audit_scopes 不含 {scope!r}"
    return f"scope {scope!r} 未实现"


@router.post("/audit")
def audit(req: AuditReq, x_openkb_kb: str | None = Header(default=None)) -> dict:
    cfg = ProbeConfig()
    if not isinstance(req.scopes, list) or not req.scopes:
        raise ProbeError(1002, "scopes 不能为空", {"field": "scopes", "allowed": list(KNOWN_SCOPES)},
                         probe_name="audit")
    illegal = [s for s in req.scopes if s not in KNOWN_SCOPES]
    if illegal:
        raise ProbeError(1002, f"scopes 含非法值：{illegal}",
                         {"field": "scopes", "value": illegal, "allowed": list(KNOWN_SCOPES)},
                         probe_name="audit")
    # 能力缺口先于参数校验：某个 scope 没实现时，客户端不需要知道它的入参长什么样，
    # 更不该因为"没带 target"被判成 1002（参数错）。1002 与 1004 的区别正是
    # "你参数写错了"与"我没这个能力"——顺序错了就把责任推给调用方了。
    unimplemented = [s for s in req.scopes if s in UNIMPLEMENTED_SCOPES]
    if unimplemented:
        raise ProbeError(
            1004,
            f"audit scope 未实现：{unimplemented}",
            {"field": "scopes", "unsupported": unimplemented,
             "supported": [s for s in KNOWN_SCOPES if s not in UNIMPLEMENTED_SCOPES
                           and (s == "capability" or s in cfg.audit_scopes)]},
            probe_name="audit",
        )
    if req.page < 1:
        raise ProbeError(1002, "page 必须 >= 1", {"field": "page", "value": req.page},
                         probe_name="audit")
    if not 1 <= req.page_size <= 1000:
        raise ProbeError(1002, "page_size 必须在 1–1000 之间",
                         {"field": "page_size", "value": req.page_size, "limit": 1000},
                         probe_name="audit")
    if req.target is not None and "extraction" not in req.scopes:
        raise ProbeError(1002, "target 仅用于 extraction scope",
                         {"field": "target", "scopes": list(req.scopes)}, probe_name="audit")
    if req.include_text and "documents" not in req.scopes:
        raise ProbeError(1002, "include_text 仅用于 documents scope",
                         {"field": "include_text", "scopes": list(req.scopes)},
                         probe_name="audit")
    if req.role is not None and not ({"documents", "digests"} & set(req.scopes)):
        raise ProbeError(1002, "role 仅用于 documents / digests scope",
                         {"field": "role", "scopes": list(req.scopes)}, probe_name="audit")
    if "extraction" in req.scopes:
        target = req.target or {}
        if not target.get("corpus_id") or not target.get("text_digest"):
            raise ProbeError(
                1002, "extraction 的 target 必须包含 corpus_id 与 text_digest",
                {"field": "target", "required": ["corpus_id", "text_digest"]}, probe_name="audit")
    since: datetime | None = None
    if req.since is not None:
        try:
            since = _parse_ts(req.since)
        except (TypeError, ValueError) as exc:
            raise ProbeError(1002, "since 必须是 ISO 8601 时间戳",
                             {"field": "since", "value": _jsonable(req.since), "reason": str(exc)},
                             probe_name="audit") from exc

    kb = active_kb(x_openkb_kb, "audit")
    t0 = time.perf_counter()
    data: dict[str, Any] = {}
    degraded: dict[str, str] = {}
    for scope in req.scopes:
        key = AUDIT_SCOPE_KEYS.get(scope, scope)
        authorized = scope == "capability" or scope in cfg.audit_scopes
        if not authorized:  # 未授权 → null，不整体失败（块级降级）
            data[key] = None
            degraded[key] = _null_reason(kb, scope)
        else:
            data[key] = _audit_scope(kb, scope, req, since)
    if "changelog" in req.scopes and isinstance(data.get("changelog"), list):
        events = data["changelog"]
        total = len(events)
        start = (req.page - 1) * req.page_size
        data["changelog"] = events[start:start + req.page_size]
        data["pagination"] = {"page": req.page, "page_size": req.page_size, "total": total}
    data["latency_ms"] = int((time.perf_counter() - t0) * 1000)
    if degraded:
        data["degraded"] = degraded
    return ok(data)


def reset() -> None:
    """清空叠加层与墓碑（测试用）。changelog 是落盘数据，不清空。"""
    changelog.reset_day_counters()
    OVERLAY.clear()
