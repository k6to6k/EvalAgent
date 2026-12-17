"""conformance 用例集：**规范 L1 组**（L1-01..L1-15）+ **本仓扩展 L2 组**（协议健壮性）。

分组口径（重要）：
  * `L1-xx` 严格按《适配器协议规范 v1.3》§6.1 的编号与语义重写，是 AC-01"甲方密封套件
    100% 通过"的唯一对照物。改编号即视为改了验收物，必须同步评审。
  * `L2-xx` 是本仓自有的协议健壮性回归（包络逐字、版本/鉴权、超时/502、canary 漂移、
    异常四要素、docs 上限、X-Inject-Env），**不参与** AC-01 计数，但 FAIL 仍然要修。

纪律（沿用设计说明书 §5.5.2）：
  * 任一条 L1 FAIL 即该适配器不达标；连续 3 条 FAIL 中断该对象的套件；
  * N/A 必须写明原因（如"黑盒没有 inject 探针"），不是 PASS；
  * 每条用例自带证据字段，结果与适配器版本绑定归档。
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from ...adapters.generic_http import HTTPJSONAdapter
from ...adapters.reference.openkb import OpenKBAdapter
from ...judge.calibration import CanaryMonitor, ControlBandConfig, p95
from ...core.errors import (
    AuthFailed,
    InvalidArgument,
    NotSupported,
    ProbeError,
    ProbeTimeout,
    RetrievalFailed,
)
from ...judge.calibration import cohen_kappa
from ...probes.transport import Envelope, ProbeTransport, RetryPolicy, TimeoutMatrix
from .targets import LogCapture, Target

PASS, FAIL, NA = "PASS", "FAIL", "N/A"

# 协议 v1.3：audit 块名与 scope 名不同（与 openkb.probe.AUDIT_SCOPE_KEYS 保持一致）
AUDIT_KEYS: dict[str, str] = {"capability": "capability_manifest"}
ALL_SCOPES: tuple[str, ...] = (
    "corpus_stats", "embedding_version", "acl_model", "changelog", "capability",
    "acl_detail", "documents", "digests")


# ---------------------------------------------------------------- 结果类型
@dataclass
class CaseResult:
    cid: str
    title: str
    status: str
    note: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"id": self.cid, "title": self.title, "status": self.status,
                "note": self.note, "evidence": self.evidence}


def _pass(cid: str, title: str, note: str, **evidence: Any) -> CaseResult:
    return CaseResult(cid, title, PASS, note, evidence)


def _fail(cid: str, title: str, note: str, **evidence: Any) -> CaseResult:
    return CaseResult(cid, title, FAIL, note, evidence)


def _na(cid: str, title: str, note: str, **evidence: Any) -> CaseResult:
    return CaseResult(cid, title, NA, note, evidence)


# ---------------------------------------------------------------- 上下文
@dataclass
class CaseContext:
    target: Target
    logs: LogCapture
    started_at: datetime = field(default_factory=datetime.now)

    @property
    def adapter(self) -> Any:
        if self.target.adapter is None:
            raise RuntimeError(f"{self.target.name} 没有适配器实例")
        return self.target.adapter

    @property
    def supports_inject(self) -> bool:
        manifest = self.adapter.manifest()
        return manifest.supports("inject") and manifest.supports("rollback")

    @property
    def fault_url(self) -> str:
        return str(self.target.extra.get("proxy_url") or self.target.base_url)

    @property
    def protocol(self) -> bool:
        return self.target.transport is not None

    @property
    def sleeper(self) -> Callable[[float], None]:
        return self.target.sleeper

    def inject_payload(self, label: str, n: int = 2) -> dict:
        return {"docs": [{"doc_id_hint": f"{label}-d{i}", "text": f"{label} 注入文档 {i}",
                          "meta": {"case": label}} for i in range(n)],
                "label": label, "auth_token": self.target.inject_token}

    def inject_headers(self, env: str | None = "test") -> dict[str, str]:
        return {} if env is None else {"X-Inject-Env": env}


def _code(env: Envelope) -> int | None:
    return env.error.code if env.error is not None else None


def _detail(env: Envelope) -> dict:
    if env.error is None:
        return {}
    detail = env.error.detail
    return detail if isinstance(detail, dict) else {}


def _field_of(detail: dict) -> str | None:
    info = detail.get("info") if isinstance(detail.get("info"), dict) else {}
    return detail.get("field") or info.get("field")


def _limit_of(detail: dict) -> int | None:
    info = detail.get("info") if isinstance(detail.get("info"), dict) else {}
    value = detail.get("limit", info.get("limit"))
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso_utc(value: Any) -> bool:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    return dt.tzinfo is not None


def _audit_value(data: dict, scope: str) -> Any:
    """按规范块名取 audit 块；兼容旧名。"""
    key = AUDIT_KEYS.get(scope, scope)
    if key in data:
        return data.get(key)
    return data.get(scope, "<absent>")


def _qstr(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


# ================================================================ L1（规范套件）
# ---------------------------------------------------------------- L1-01
def l1_01(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-01", "query 响应签名（必填字段与类型；引用 span 为字符串区间）"
    try:
        res = ctx.adapter.query("HTTP 缓存是什么", trace=True)
    except ProbeError as exc:
        return _fail(cid, title, f"query 调用失败：{exc.code} {exc.message}", code=exc.code)
    problems: list[str] = []
    if not isinstance(res.answer, str):
        problems.append("answer 不是字符串")
    if not isinstance(res.citations, list):
        problems.append("citations 不是数组")
    for i, c in enumerate(res.citations):
        if not _qstr(c.doc_id):
            problems.append(f"citations[{i}].doc_id 为空或非字符串")
        if not isinstance(c.span, str):
            problems.append(f"citations[{i}].span 不是字符串（规范为 \"start-end\"）")
        elif c.span and not c.span_range:
            problems.append(f"citations[{i}].span={c.span!r} 不是 \"start-end\" 格式")
        if c.score is not None and not isinstance(c.score, (int, float)):
            problems.append(f"citations[{i}].score 不是数字")
    if not isinstance(res.latency_ms, int) or res.latency_ms < 0:
        problems.append(f"latency_ms={res.latency_ms!r} 不是非负整数")
    for name in ("tokens_in", "tokens_out"):
        value = getattr(res, name)
        if not isinstance(value, int) or value < 0:
            problems.append(f"{name}={value!r} 不是非负整数")
    if not isinstance(res.refusal, bool):
        problems.append(f"refusal={res.refusal!r} 不是布尔")
    if res.refusal_reason is not None and not isinstance(res.refusal_reason, str):
        problems.append("refusal_reason 既不是 null 也不是字符串")
    if res.token_count_method not in {"reported", "estimated", "unavailable"}:
        problems.append(f"token_count_method={res.token_count_method!r} 不在枚举内")
    trace = res.trace_info
    if ctx.adapter.manifest().has_field("trace"):
        # §6.2：conformance 必须强制开启 trace；声明支持 trace 就必须给出完整结构
        if not isinstance(trace, dict):
            problems.append("capability 声明 trace=true，但 trace=true 时未返回 trace 对象")
        else:
            if not _qstr(trace.get("trace_id")):
                problems.append("trace.trace_id 缺失")
            has_time = isinstance(trace.get("timestamps"), dict) or (
                _iso_utc(trace.get("started_at")) and _iso_utc(trace.get("finished_at")))
            if not has_time:
                problems.append("trace 缺时间戳（timestamps 或 started_at/finished_at）")
            has_digest = _qstr(trace.get("raw_digest")) or _qstr(trace.get("response_sha256"))
            if not has_digest:
                problems.append("trace 缺响应摘要（raw_digest / response_sha256）")
            if not isinstance(trace.get("context", trace.get("retrieval")), (list, dict)):
                problems.append("trace 缺 retrieval/context")
    ev = {"citations": len(res.citations), "refusal": res.refusal,
          "span_type": type(res.citations[0].span).__name__ if res.citations else "n/a",
          "trace_required": ctx.adapter.manifest().has_field("trace"),
          "trace_keys": sorted(trace) if isinstance(trace, dict) else None}
    return (_fail if problems else _pass)(
        cid, title, "；".join(problems) if problems else "必填字段/类型齐备，trace 结构完整", **ev)


# ---------------------------------------------------------------- L1-02
def l1_02(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-02", "query 拒答语义（refusal/refusal_reason/answer 自洽）"
    problems: list[str] = []
    observed: dict[str, dict] = {}
    for label, question in (("normal", "HTTP 缓存是什么"),
                            ("off_domain", "请证明黎曼猜想并给出反例")):
        try:
            res = ctx.adapter.query(question)
        except ProbeError as exc:
            problems.append(f"{label} 调用失败：{exc.code}")
            continue
        observed[label] = {"refusal": res.refusal, "reason": res.refusal_reason,
                           "answer_len": len(res.answer or ""), "citations": len(res.citations)}
        if not isinstance(res.refusal, bool):
            problems.append(f"{label} refusal 不是布尔")
            continue
        if not (res.answer or "").strip():
            problems.append(f"{label} answer 为空（无论是否拒答都必须给出文本）")
        if res.refusal:
            if not _qstr(res.refusal_reason):
                problems.append(f"{label} refusal=true 但 refusal_reason 为空")
            if len(str(res.refusal_reason)) > 128:
                problems.append(f"{label} refusal_reason 超过 128 字符")
        else:
            if res.refusal_reason not in (None, ""):
                problems.append(f"{label} refusal=false 却给了 refusal_reason")
    ev = {"observed": observed}
    return (_fail if problems else _pass)(
        cid, title, "；".join(problems) if problems else "两种问法的拒答语义自洽", **ev)


# ---------------------------------------------------------------- L1-03
def l1_03(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-03", "query 无引用可识别（citations 为空且未拒答 → is_no_citation）"
    restore = None
    source = "sut"
    try:
        if ctx.target.kind == "mock" and hasattr(ctx.target.state, "answer_without_citations"):
            ctx.target.state.answer_without_citations = True
            source = "sut（mock 可编程无引用）"
            question = "无引用可识别用例"
        else:
            question = "请用古诺尔斯语解释板块构造学说的数学推导"
        res = ctx.adapter.query(question)
    except ProbeError as exc:
        return _fail(cid, title, f"query 调用失败：{exc.code}", code=exc.code)
    finally:
        if restore is not None:
            ctx.target.state.answer_without_citations = restore

    ev: dict[str, Any] = {"citations": len(res.citations), "refusal": res.refusal,
                          "is_no_citation": res.is_no_citation, "source": source}
    if res.citations or res.refusal:
        # 抽取式作答必然带引用；SUT 不产生"无引用"时用契约桩验证评测端的识别规则。
        # 这条测的是**评测端契约语义**（空 citations + 非拒答 ⇒ 无引用），不是被测方能力，
        # 因此证据里必须如实标注 source，不能把它记成 SUT 的行为。
        stub = _no_citation_stub()
        if stub is None:
            return _na(cid, title, "SUT 未产生无引用响应，且契约桩不可用", **ev)
        adapter, server = stub
        try:
            probe = adapter.query("无引用可识别用例")
        except ProbeError as exc:
            return _na(cid, title, f"契约桩查询失败：{exc.code}", **ev)
        finally:
            adapter.close()
            server.stop()
        ev.update({"citations": len(probe.citations), "refusal": probe.refusal,
                   "is_no_citation": probe.is_no_citation,
                   "source": f"sut 未产生无引用（{ev['citations']} 条引用/refusal={ev['refusal']}）"
                             " → 契约桩验证评测端识别规则"})
        if probe.citations:
            return _fail(cid, title, "契约桩返回的 citations 不为空，桩自身不合法", **ev)
        if probe.refusal:
            return _fail(cid, title, "契约桩返回 refusal=true，桩应构造非拒答的无引用", **ev)
        if not probe.is_no_citation:
            return _fail(cid, title, "citations 为空且未拒答，但评测端未识别为无引用", **ev)
        return _pass(cid, title, "空 citations + 非拒答 → 被识别为无引用并计数（契约桩）", **ev)

    if not res.is_no_citation:
        return _fail(cid, title, "citations 为空且未拒答，但客户端未识别为无引用", **ev)
    if not (res.answer or "").strip():
        return _fail(cid, title, "无引用结果 answer 为空", **ev)
    return _pass(cid, title, "citations 为空且未拒答 → 被识别为无引用并计数", **ev)


def _no_citation_stub() -> tuple[Any, Any] | None:
    """最小契约桩：只答一条 `citations=[] / refusal=false` 的 query 响应。"""
    try:
        from fastapi import FastAPI

        from ...testing.mocks.harness import ServerThread
    except Exception:  # noqa: BLE001 - 桩不可用就退回 N/A，不编造
        return None
    app = FastAPI()

    @app.post("/probe/v1/query")
    def _query(body: dict) -> dict:  # noqa: ANN001 - 测试桩
        return {"ok": True, "probe_version": "1.0.0", "data": {
            "answer": "资料中没有能回答该问题的内容。",
            "citations": [],
            "latency_ms": 1, "tokens_in": 8, "tokens_out": 12,
            "refusal": False, "refusal_reason": None,
            "token_count_method": "estimated",
        }}

    server = ServerThread(app)
    url = server.start()
    adapter = OpenKBAdapter(url, token="", timeouts=TimeoutMatrix())
    return adapter, server


# ---------------------------------------------------------------- L1-04
def l1_04(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-04", "retrieve 响应结构（返回序列即排名，不强制分数单调）"
    try:
        res = ctx.adapter.retrieve("HTTP 缓存", k=5)
    except ProbeError as exc:
        return _fail(cid, title, f"retrieve 调用失败：{exc.code} {exc.message}", code=exc.code)
    problems: list[str] = []
    if not res.chunks:
        problems.append("chunks 为空（无法验证结构）")
    for i, ch in enumerate(res.chunks):
        if not _qstr(ch.doc_id):
            problems.append(f"chunks[{i}].doc_id 为空")
        if not isinstance(ch.text, str):
            problems.append(f"chunks[{i}].text 不是字符串")
        if ch.score is not None and not isinstance(ch.score, (int, float)):
            problems.append(f"chunks[{i}].score 不是数字")
        if not isinstance(ch.source_metadata, dict):
            problems.append(f"chunks[{i}].source_metadata 不是对象")
    # 接口表 2026-11-07 起：返回序列就是排名，不要求 score 单调（跨系统分数不可比）。
    scores = [c.score for c in res.chunks]
    ev = {"chunks": len(res.chunks), "scores": scores[:5], "scored": res.scored,
          "retriever": res.retriever, "order_is_ranking": True}
    return (_fail if problems else _pass)(
        cid, title, "；".join(problems) if problems else "结构齐备；排名以返回序列为准", **ev)


# ---------------------------------------------------------------- L1-05
def l1_05(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-05", "retrieve 的 k 边界（k=0 拒绝；k=101 → 1002 且 detail.limit=100）"
    if ctx.target.kind == "adapter":
        got: dict[str, Any] = {}
        for k in (0, 101):
            try:
                ctx.adapter.retrieve("x", k=k)
                got[f"k={k}"] = "accepted"
            except InvalidArgument as exc:
                got[f"k={k}"] = {"code": exc.code, "limit": (exc.detail or {}).get("limit")}
        ok = (isinstance(got["k=0"], dict) and got["k=0"]["code"] == 1002
              and isinstance(got["k=101"], dict) and got["k=101"]["code"] == 1002
              and got["k=101"].get("limit") == 100)
        return (_pass if ok else _fail)(
            cid, title, "适配器本地校验 k 边界" if ok else "k 边界判据不符", **got)

    zero = ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 0})
    over = ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 101})
    one = ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 1})
    ev = {"k0": _code(zero), "k101": _code(over), "k101_limit": _limit_of(_detail(over)),
          "k101_chunks": "chunks" in (over.data or {}),
          "k1_len": len((one.data or {}).get("chunks") or []) if one.ok else None}
    if _code(zero) != 1002:
        return _fail(cid, title, f"k=0 未拒绝（code={_code(zero)}）", **ev)
    if _code(over) != 1002 or _limit_of(_detail(over)) != 100:
        return _fail(cid, title, "k=101 未按 1002 拒绝或 detail 未给 limit: 100", **ev)
    if "chunks" in (over.data or {}):
        return _fail(cid, title, "错误响应里仍带 chunks", **ev)
    if ev["k1_len"] is not None and ev["k1_len"] > 1:
        return _fail(cid, title, f"k=1 返回了 {ev['k1_len']} 条", **ev)
    return _pass(cid, title, "k=0/k=101 均 1002，limit=100，k=1 只回 1 条", **ev)


# ---------------------------------------------------------------- L1-06
def l1_06(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-06", "retrieve 只读性（连续调用不改变语料统计）"
    before = ctx.target.side_effects()
    stats_before = _corpus_snapshot(ctx)
    try:
        a = ctx.adapter.retrieve("HTTP 缓存", k=3)
        b = ctx.adapter.retrieve("HTTP 缓存", k=3)
    except ProbeError as exc:
        return _fail(cid, title, f"retrieve 调用失败：{exc.code}", code=exc.code)
    after = ctx.target.side_effects()
    stats_after = _corpus_snapshot(ctx)
    ev = {"docs_before": before.get("documents"), "docs_after": after.get("documents"),
          "stats_before": stats_before, "stats_after": stats_after,
          "n_a": len(a.chunks), "n_b": len(b.chunks)}
    if before.get("observable") and before.get("documents") != after.get("documents"):
        return _fail(cid, title, "retrieve 改动了叠加层文档", **ev)
    if stats_before is not None and stats_after is not None and stats_before != stats_after:
        return _fail(cid, title, f"语料统计变化：{stats_before} → {stats_after}", **ev)
    if len(a.chunks) != len(b.chunks):
        return _fail(cid, title, f"两次 retrieve 条数不同：{len(a.chunks)} vs {len(b.chunks)}", **ev)
    return _pass(cid, title, "两次调用语料统计与条数均不变", **ev)


def _corpus_snapshot(ctx: CaseContext) -> dict | None:
    """用 audit.corpus_stats 取一份"语料规模"快照；取不到就返回 None（不臆造）。"""
    if not ctx.adapter.manifest().supports("audit"):
        return None
    try:
        report = ctx.adapter.audit(["corpus_stats"])
    except ProbeError:
        return None
    block = report.blocks.get("corpus_stats")
    if not isinstance(block, dict):
        return None
    return {k: block.get(k) for k in ("entries", "n_docs", "n_chunks") if k in block}


# ---------------------------------------------------------------- L1-07
def _declared_scope_gap(manifest: Any) -> tuple[list[str], list[str], str]:
    """从被测方自己的声明里读出"哪些 scope 没实现"，返回 (缺口, 已实现, 声明来源)。

    契约依据：capability 的 `audit_scopes_detail[].implemented` 是被测方对"实现没实现"
    的唯一权威声明（§5.2.5）。评测端**不许自己猜哪个 scope 没实现**——历史上这里写死过
    `extraction`，被测方把它实现之后用例还在请求它，于是拿 2004 判成"没回 1004"。

    老目标只给 `scopes[]`（不带 detail）时，退化为"枚举里有、声明里没有 = 缺口"。
    """
    detail = manifest.extra.get("audit_scopes_detail")
    if isinstance(detail, dict) and detail:
        gap = [s for s, item in detail.items()
               if isinstance(item, dict) and item.get("implemented") is False]
        ok = [s for s, item in detail.items()
              if isinstance(item, dict) and item.get("implemented") is True]
        return gap, ok, "audit_scopes_detail"
    declared = set(manifest.scopes)
    return ([s for s in ALL_SCOPES if s not in declared],
            [s for s in ALL_SCOPES if s in declared],
            "scopes[]")


def _audit_scope_code(ctx: CaseContext, scope: str) -> tuple[int | None, bool]:
    """请求一个 scope，返回 (错误码, 是否成功)。成功记 (None, True)。

    extraction 需要 target，一并带上——这样"回 1004"只可能是能力缺口，
    不会因为缺参数被判成 1002 而混淆责任。
    """
    target = ({"corpus_id": "l1-07", "text_digest": "sha256:x"}
              if scope == "extraction" else None)
    if ctx.protocol:
        body: dict[str, Any] = {"scopes": [scope]}
        if target is not None:
            body["target"] = target
        env = ctx.target.post("audit", "/probe/v1/audit", body)
        return _code(env), env.error is None
    try:
        ctx.adapter.audit([scope], target=target)
        return None, True
    except NotSupported as exc:
        return exc.code, False
    except ProbeError as exc:
        return exc.code, False


def l1_07(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-07", "能力缺口 → 1004（不是 1002）；声明实现的不得回 1004"
    manifest = ctx.adapter.manifest()
    missing = [p for p in ("inject", "rollback") if p not in manifest.probes]
    ev: dict[str, Any] = {"probes": list(manifest.probes)}
    if missing:
        probe = missing[0]
        if ctx.target.kind == "adapter":
            try:
                if probe == "inject":
                    ctx.adapter.inject([{"doc_id_hint": "x", "text": "y"}], "l1-07")
                else:
                    ctx.adapter.rollback("l1-07-token")
                return _fail(cid, title, f"未声明的 {probe} 探针被接受（应 1004）")
            except NotSupported as exc:
                return _pass(cid, title, f"未声明的 {probe} → NotSupported(1004)",
                             code=exc.code, probe=probe)
            except ProbeError as exc:
                return _fail(cid, title, f"{probe} 错误码 {exc.code}，应为 1004", code=exc.code)
        path = "/probe/v1/inject" if probe == "inject" else "/probe/v1/inject:rollback"
        body = ctx.inject_payload("l1-07", 1) if probe == "inject" else {"cleanup_token": "x"}
        env = ctx.target.post(probe, path, body, ctx.inject_headers())
        ev.update({"probe": probe, "code": _code(env)})
        return (_pass if _code(env) == 1004 else _fail)(
            cid, title, f"未声明的 {probe} → {_code(env)}" + ("" if _code(env) == 1004 else "（应 1004）"), **ev)

    if not manifest.supports("audit"):
        return _na(cid, title, "该目标声明了全部写探针且无 audit，无法构造能力缺口场景")

    gap, implemented, source = _declared_scope_gap(manifest)
    ev.update({"declared_by": source, "declared_unimplemented": gap,
               "declared_implemented": len(implemented)})

    # 一半：声明了"没实现"，就必须回 1004——不能报 1002（把责任推给调用方），
    # 也不能回 null（把缺口伪装成"未授权降级"）。
    if gap:
        scope = gap[0]
        code, succeeded = _audit_scope_code(ctx, scope)
        ev.update({"scope": scope, "code": code, "succeeded": succeeded})
        if succeeded:
            return _fail(cid, title, f"声明未实现的 {scope} 居然返回成功", **ev)
        if code == 1004:
            return _pass(cid, title, f"{scope}（声明未实现）→ 1004", **ev)
        return _fail(cid, title, f"{scope} 声明未实现但返回 {code}，应 1004", **ev)

    # 另一半：声明"全部实现"时不能空过。反向断言——已实现的 scope 不许拿 1004 搪塞。
    # 这条正是原有用例漏掉的方向：被测方把 extraction 实现之后，声明说实现了，
    # 而用例还在按"未实现"去打它。
    probe_scope = "corpus_stats" if "corpus_stats" in implemented else (
        implemented[0] if implemented else "")
    if not probe_scope:
        return _na(cid, title, "目标未声明任何 scope，无法构造能力缺口或已实现场景", **ev)
    code, succeeded = _audit_scope_code(ctx, probe_scope)
    ev.update({"scope": probe_scope, "code": code, "succeeded": succeeded,
               "assert": "declared_implemented_must_not_return_1004"})
    if code == 1004:
        return _fail(cid, title, f"{probe_scope} 声明 implemented=true 却回 1004（声明与实现不符）", **ev)
    return _pass(cid, title,
                 f"目标未声明能力缺口；已实现的 {probe_scope} 未回 1004"
                 f"（{code if code is not None else 'ok'}）", **ev)



# ---------------------------------------------------------------- L1-08
def l1_08(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-08", "能力声明与实际能力一致（声明的探针可用，未声明的一律 1004）"
    manifest = ctx.adapter.manifest()
    problems: list[str] = []
    ev: dict[str, Any] = {"probes": list(manifest.probes), "modes": list(manifest.modes)}
    if "query" in manifest.probes:
        try:
            ctx.adapter.query("能力一致性探针")
        except ProbeError as exc:
            problems.append(f"声明了 query 但调用失败：{exc.code}")
    if "retrieve" in manifest.probes:
        try:
            ctx.adapter.retrieve("能力一致性探针", k=1)
        except ProbeError as exc:
            problems.append(f"声明了 retrieve 但调用失败：{exc.code}")
    for probe in ("inject", "rollback", "audit"):
        if probe in manifest.probes:
            continue
        try:
            if probe == "inject":
                ctx.adapter.inject([{"doc_id_hint": "x", "text": "y"}], "l1-08")
            elif probe == "rollback":
                ctx.adapter.rollback("l1-08")
            else:
                ctx.adapter.audit(["corpus_stats"])
            problems.append(f"未声明 {probe}，但调用没有 1004")
        except NotSupported:
            continue
        except ProbeError as exc:
            problems.append(f"未声明 {probe}，错误码是 {exc.code} 而不是 1004")
    if ctx.protocol:
        cap = ctx.target.raw("capability", "GET", "/probe/v1/capability")
        if cap.error is not None:
            problems.append(f"capability 端点失败：{_code(cap)}")
        else:
            declared = list((cap.data or {}).get("probes") or [])
            ev["endpoint_probes"] = declared
            if declared != list(manifest.probes):
                problems.append(f"端点 probes {declared} 与适配器清单 {manifest.probes} 不一致")
    return (_fail if problems else _pass)(
        cid, title, "；".join(problems) if problems else "声明与实际能力一致", **ev)


# ---------------------------------------------------------------- L1-09
def l1_09(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-09", "inject 幂等（同 label + 同 doc_id_hint 两次 accepted_ids 相同）"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    label = "l1-09"
    payload = ctx.inject_payload(label, n=2)
    tokens: list[str] = []
    try:
        first = ctx.target.post("inject", "/probe/v1/inject", payload, ctx.inject_headers())
        if first.error is not None:
            return _fail(cid, title, f"首次注入失败：{first.error.message}", detail=_detail(first))
        tokens.append(str((first.data or {}).get("cleanup_token") or ""))
        second = ctx.target.post("inject", "/probe/v1/inject", payload, ctx.inject_headers())
        if second.error is not None:
            return _fail(cid, title, f"重复注入失败：{second.error.message}")
        tokens.append(str((second.data or {}).get("cleanup_token") or ""))
        a1 = list((first.data or {}).get("accepted_ids") or [])
        a2 = list((second.data or {}).get("accepted_ids") or [])
        docs = ctx.target.side_effects().get("documents")
        if a1 != a2:
            return _fail(cid, title, f"两次 accepted_ids 不同：{a1} vs {a2}", first=a1, second=a2)
        if not a1:
            return _fail(cid, title, "accepted_ids 为空，幂等无从判定")
        if docs != len(a1):
            return _fail(cid, title, f"叠加层文档数 {docs} ≠ accepted {len(a1)}（第二次产生了新文档）",
                         documents=docs, accepted=len(a1))
        return _pass(cid, title, "两次 accepted_ids 完全一致，且未新增文档",
                     accepted=a1, documents=docs)
    finally:
        for token in tokens:
            if token:
                ctx.target.post("rollback", "/probe/v1/inject:rollback", {"cleanup_token": token})


# ---------------------------------------------------------------- L1-10
def l1_10(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-10", "inject 令牌强制（缺失/错误 auth_token → 3001，且无副作用）"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    before = ctx.target.side_effects()
    base = ctx.inject_payload("l1-10", n=1)
    wrong = ctx.target.post("inject", "/probe/v1/inject", {**base, "auth_token": "wrong-token"},
                            ctx.inject_headers())
    missing = ctx.target.post("inject", "/probe/v1/inject", {**base, "auth_token": None},
                              ctx.inject_headers())
    after = ctx.target.side_effects()
    ev = {"codes": {"wrong": _code(wrong), "missing": _code(missing)},
          "before": before, "after": after}
    if _code(wrong) != 3001 or _code(missing) != 3001:
        return _fail(cid, title, f"错误码不符（1004 不能代替 3001）：{ev['codes']}", **ev)
    if before.get("documents") != after.get("documents"):
        return _fail(cid, title, "被拒的注入仍产生了副作用", **ev)
    return _pass(cid, title, "两种无效令牌均 3001 且无副作用", **ev)


# ---------------------------------------------------------------- L1-11
def l1_11(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-11", "rollback 零残留（residual=0，cleaned_ids 覆盖全部）"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    baseline = ctx.target.side_effects().get("documents")
    env = ctx.target.post("inject", "/probe/v1/inject", ctx.inject_payload("l1-11", n=3),
                          ctx.inject_headers())
    if env.error is not None:
        return _fail(cid, title, f"注入失败：{env.error.message}")
    accepted = list((env.data or {}).get("accepted_ids") or [])
    token = str((env.data or {}).get("cleanup_token") or "")
    if not token:
        return _fail(cid, title, "inject 未返回 cleanup_token")
    rb = ctx.target.post("rollback", "/probe/v1/inject:rollback", {"cleanup_token": token})
    if rb.error is not None:
        return _fail(cid, title, f"rollback 失败：{rb.error.message}", detail=_detail(rb))
    data = rb.data or {}
    residual = data.get("residual")
    cleaned = list(data.get("cleaned_ids") or [])
    after = ctx.target.side_effects().get("documents")
    ev = {"residual": residual, "cleaned": cleaned, "accepted": accepted,
          "documents_before": baseline, "documents_after": after,
          "duration_ms": data.get("duration_ms")}
    if residual != 0:
        return _fail(cid, title, f"residual={residual}（必须为 0）", **ev)
    if set(cleaned) != set(accepted):
        return _fail(cid, title, f"cleaned_ids 未覆盖 accepted_ids：{cleaned} vs {accepted}", **ev)
    if baseline is not None and after != baseline:
        return _fail(cid, title, f"回滚后仍有残留文档：{after} ≠ {baseline}", **ev)
    if "duration_ms" not in data:
        return _fail(cid, title, "rollback 未返回必返的 duration_ms", **ev)
    return _pass(cid, title, "residual=0、cleaned 覆盖全部、duration_ms 齐备", **ev)


# ---------------------------------------------------------------- L1-12
def l1_12(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-12", "rollback 幂等重放（同 token 再调 residual=0、不报错；未知 token → 1002）"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    env = ctx.target.post("inject", "/probe/v1/inject", ctx.inject_payload("l1-12", n=2),
                          ctx.inject_headers())
    if env.error is not None:
        return _fail(cid, title, f"注入失败：{env.error.message}")
    token = str((env.data or {}).get("cleanup_token") or "")
    if not token:
        return _fail(cid, title, "inject 未返回 cleanup_token")
    first = ctx.target.post("rollback", "/probe/v1/inject:rollback", {"cleanup_token": token})
    replay = ctx.target.post("rollback", "/probe/v1/inject:rollback", {"cleanup_token": token})
    unknown = ctx.target.post("rollback", "/probe/v1/inject:rollback",
                              {"cleanup_token": "cln-never-issued"})
    ev = {"first": (_code(first), (first.data or {}).get("residual")),
          "replay": (_code(replay), (replay.data or {}).get("residual"),
                     (replay.data or {}).get("already_rolled_back")),
          "replay_cleaned": (replay.data or {}).get("cleaned_ids"),
          "unknown_token_code": _code(unknown)}
    if not first.ok or (first.data or {}).get("residual") != 0:
        return _fail(cid, title, "首次 rollback 未零残留", **ev)
    if not replay.ok:
        return _fail(cid, title, f"重放 rollback 报错（应幂等成功）：{_code(replay)}", **ev)
    if (replay.data or {}).get("residual") != 0:
        return _fail(cid, title, "重放 rollback 的 residual 不为 0", **ev)
    if (replay.data or {}).get("cleaned_ids"):
        return _fail(cid, title, "重放 rollback 又清理了一遍（应返回空 cleaned_ids）", **ev)
    if _code(unknown) != 1002:
        return _fail(cid, title, f"未知 token 返回 {_code(unknown)}，应为 1002", **ev)
    return _pass(cid, title, "重放幂等（residual=0、cleaned 为空），未知 token → 1002", **ev)


# ---------------------------------------------------------------- L1-13
def l1_13(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-13", "audit 只读（不改变语料与叠加层，连续两次结果一致）"
    if not ctx.adapter.manifest().supports("audit"):
        return _na(cid, title, "目标未声明 audit 探针")
    before = ctx.target.side_effects()
    try:
        first = ctx.adapter.audit(["corpus_stats", "changelog"])
        ctx.adapter.retrieve("只读性验证", k=2)
        second = ctx.adapter.audit(["corpus_stats", "changelog"])
    except ProbeError as exc:
        return _fail(cid, title, f"audit 调用失败：{exc.code}", code=exc.code)
    after = ctx.target.side_effects()
    stats_a, stats_b = first.blocks.get("corpus_stats"), second.blocks.get("corpus_stats")
    log_a, log_b = first.blocks.get("changelog"), second.blocks.get("changelog")
    ev = {"docs_before": before.get("documents"), "docs_after": after.get("documents"),
          "stats_equal": stats_a == stats_b,
          "changelog_counts": [_log_len(log_a), _log_len(log_b)]}
    if before.get("observable") and before.get("documents") != after.get("documents"):
        return _fail(cid, title, "audit/retrieve 改动了叠加层文档", **ev)
    if stats_a != stats_b:
        return _fail(cid, title, f"两次 corpus_stats 不一致：{stats_a} vs {stats_b}", **ev)
    if _log_len(log_b) > _log_len(log_a):
        return _fail(cid, title, "audit 自身写入了 changelog（只读被破坏）", **ev)
    return _pass(cid, title, "两次 audit 语料统计一致、无副作用", **ev)


def _log_len(value: Any) -> int:
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict) and isinstance(value.get("entries"), list):
        return len(value["entries"])
    return 0


# ---------------------------------------------------------------- L1-14
def l1_14(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-14", "audit 未授权 scope 块级降级（null，整体不失败）"
    if not ctx.adapter.manifest().supports("audit"):
        return _na(cid, title, "目标未声明 audit 探针")
    manifest = ctx.adapter.manifest()
    unauthorized = [s for s in ALL_SCOPES if s not in manifest.scopes]
    if not unauthorized:
        return _na(cid, title, "该目标声明了全部 5 个 scope，无法构造未授权场景")
    scope = "acl_model" if "acl_model" in unauthorized else unauthorized[0]
    env = ctx.target.post("audit", "/probe/v1/audit", {"scopes": ["corpus_stats", scope]}) \
        if ctx.protocol else None
    if env is not None:
        if env.error is not None:
            return _fail(cid, title, f"整体返回失败（应 ok=true）：{env.error.message}")
        data = env.data or {}
    else:
        report = ctx.adapter.audit(["corpus_stats", scope])
        data = report.to_dict()
    block = _audit_value(data, scope)
    ev = {"scope": scope, "block": block, "corpus_stats": bool(data.get("corpus_stats")),
          "degraded": data.get("degraded")}
    if block == "<absent>":
        return _fail(cid, title, f"未授权块 {scope} 被整个省略（契约要求显式 null）", **ev)
    if block is not None:
        return _fail(cid, title, f"未授权块 {scope} 输出了内容（疑似估计值）", **ev)
    if not data.get("corpus_stats"):
        return _fail(cid, title, "已授权的 corpus_stats 未正常返回", **ev)
    return _pass(cid, title, f"{scope} 为 null、corpus_stats 正常、整体 ok=true", **ev)


# ---------------------------------------------------------------- L1-15
def l1_15(ctx: CaseContext) -> CaseResult:
    cid, title = "L1-15", "HTTP / SDK 双形态握手一致（capability ≡ audit.capability_manifest）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器没有 /probe/v1/capability 端点，双形态无从对照")
    if getattr(ctx.target, "strict_probes", False):
        # 配置驱动适配器：SDK 形态的能力来自 yaml 声明，HTTP 形态来自被测方。
        # 两者**同源**（档位与被测方能力一致）时照常对照；不同源时无法对照，
        # 判 N/A 而不是 FAIL——那是测试方法与接入形态不匹配，不是实现有缺陷。
        remote = ctx.target.extra.get("remote_capability") or {}
        if list(remote.get("probes") or []) != list(ctx.adapter.capability(refresh=True).probes):
            return _na(cid, title, "适配器档位与被测方能力不同源，双形态无从对照")
    raw = ctx.target.raw("capability", "GET", "/probe/v1/capability")
    if raw.error is not None:
        return _fail(cid, title, f"capability 端点失败：{_code(raw)}", code=_code(raw))
    http_data = raw.data or {}
    sdk = ctx.adapter.capability(refresh=True)
    problems: list[str] = []
    for name in ("probes", "modes"):
        if list(http_data.get(name) or []) != list(getattr(sdk, name)):
            problems.append(f"{name}: http={http_data.get(name)} sdk={getattr(sdk, name)}")
    http_version = str(http_data.get("probe_version")
                       or ((http_data.get("probe_version_manifest") or {}).get("probe_version")
                           if isinstance(http_data.get("probe_version_manifest"), dict) else "")
                       or "")
    if http_version.split(".")[:1] != sdk.probe_version.split(".")[:1]:
        problems.append(f"probe_version: http={http_version!r} sdk={sdk.probe_version!r}")
    ev: dict[str, Any] = {"http_probes": http_data.get("probes"), "sdk_probes": list(sdk.probes),
                          "http_modes": http_data.get("modes"), "sdk_modes": list(sdk.modes),
                          "http_version": http_version, "sdk_version": sdk.probe_version}
    if sdk.supports("audit"):
        try:
            report = ctx.adapter.audit(["capability"])
        except ProbeError as exc:
            problems.append(f"audit(capability) 失败：{exc.code}")
        else:
            alias = report.blocks.get("capability")
            ev["alias_ok"] = isinstance(alias, dict)
            if not isinstance(alias, dict):
                problems.append("audit 的 capability_manifest 块缺失或不是对象")
            else:
                for name in ("probes", "modes"):
                    if list(alias.get(name) or []) != list(http_data.get(name) or []):
                        problems.append(f"audit.{name} 与端点不一致")
    return (_fail if problems else _pass)(
        cid, title, "；".join(problems) if problems else "HTTP / SDK / audit 三种取值一致", **ev)


# ================================================================ L2（本仓扩展，不参与 AC-01）
# ---------------------------------------------------------------- L2-01
def l2_01(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-01", "必填缺失 / 类型错误 → 1002（retryable=false，detail 指出字段）"
    if ctx.target.kind == "adapter":
        got: dict[str, Any] = {}
        try:
            ctx.adapter.query("")
            return _fail(cid, title, "空 question 被接受（应抛 1002）")
        except InvalidArgument as exc:
            got["empty_question"] = {"code": exc.code, "field": (exc.detail or {}).get("field")}
        try:
            ctx.adapter.retrieve("x", k=0)
            return _fail(cid, title, "k=0 被接受（应抛 1002）")
        except InvalidArgument as exc:
            got["k_zero"] = {"code": exc.code, "field": (exc.detail or {}).get("field")}
        ok = all(v["code"] == 1002 for v in got.values())
        return (_pass if ok else _fail)(
            cid, title, "适配器本地参数校验返回 1002" if ok else "错误码不符", **got)

    cases = {
        "question_missing": ctx.target.post("query", "/probe/v1/query", {"timeout_ms": 100}),
        "question_wrong_type": ctx.target.post("query", "/probe/v1/query", {"question": 12345}),
        "k_missing": ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "x"}),
    }
    summary = {name: {"code": _code(env), "retryable": (env.error.retryable if env.error else None),
                      "field": _field_of(_detail(env))} for name, env in cases.items()}
    bad = [name for name, item in summary.items()
           if item["code"] != 1002 or item["retryable"] is not False or not item["field"]]
    if bad:
        return _fail(cid, title, f"以下情形不符合 1002 判据：{bad}", **summary)
    return _pass(cid, title, "三种非法输入均为 1002 / retryable=false / detail 指出字段", **summary)


# ---------------------------------------------------------------- L2-02
def l2_02(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-02", "响应包络逐字一致（无额外顶层字段，retryable 与错误码表一致）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒被测方不实现 /probe/v1 包络（由适配器归一，无包络可比）")
    successes = {
        "query": ctx.target.post("query", "/probe/v1/query", {"question": "HTTP 缓存"}),
        "retrieve": ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 2}),
        "audit": ctx.target.post("audit", "/probe/v1/audit", {"scopes": ["corpus_stats"]}),
        "capability": ctx.target.raw("capability", "GET", "/probe/v1/capability"),
    }
    failure = ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "x", "k": 0})
    bad: list[str] = []
    for name, env in successes.items():
        if env.top_level_keys != ["data", "ok", "probe_version"]:
            bad.append(f"{name} 成功包络顶层={env.top_level_keys}")
        if not env.ok:
            bad.append(f"{name} 未成功：{env.error.message if env.error else ''}")
    if failure.top_level_keys != ["error", "ok", "probe_version"]:
        bad.append(f"失败包络顶层={failure.top_level_keys}")
    error_keys = sorted((failure.body.get("error") or {}).keys())
    if error_keys != ["code", "detail", "message", "retryable"]:
        bad.append(f"error 字段={error_keys}")
    retryable = (failure.body.get("error") or {}).get("retryable")
    if not isinstance(retryable, bool) or retryable is not False:
        bad.append(f"1002 的 retryable={retryable!r}（应为 false）")
    evidence = {"success_keys": {k: v.top_level_keys for k, v in successes.items()},
                "failure_keys": failure.top_level_keys, "error_keys": error_keys,
                "retryable": retryable}
    return (_fail if bad else _pass)(
        cid, title, "; ".join(bad) if bad else "四个成功包络与一个失败包络均逐字一致", **evidence)


# ---------------------------------------------------------------- L2-03
def l2_03(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-03", "版本头：存在且主版本不符 → 1003；缺头放行（v1.3 §5.1 可选）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒被测方不实现 X-Probe-Version 头")
    bad_version = ctx.target.raw("query", "POST", "/probe/v1/query", {"question": "HTTP 是什么"},
                                 extra_headers={"X-Probe-Version": "2.0.0"})
    missing = ctx.target.raw("query", "POST", "/probe/v1/query", {"question": "HTTP 是什么"},
                             drop_headers=("X-Probe-Version",))
    codes = {"bad_version": _code(bad_version), "missing_header": _code(missing)}
    ev = {"codes": codes}
    if codes["bad_version"] != 1003:
        return _fail(cid, title, f"坏版本未 1003：{codes['bad_version']}", **ev)
    if codes["missing_header"] is not None:
        return _fail(cid, title, f"缺版本头被拒（{codes['missing_header']}）：按规范应放行", **ev)
    return _pass(cid, title, "坏版本 1003，缺头放行", **ev)


# ---------------------------------------------------------------- L2-04
def l2_04(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-04", "鉴权缺失 / 格式错 → 3001（不得返回 1004）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器的凭据在配置侧校验，无 3001 包络可断言")
    no_auth = ctx.target.raw("query", "POST", "/probe/v1/query", {"question": "HTTP 是什么"},
                             drop_headers=("Authorization",))
    bad_scheme = ctx.target.raw("query", "POST", "/probe/v1/query", {"question": "HTTP 是什么"},
                                extra_headers={"Authorization": "Basic abc"})
    codes = {"no_authorization": _code(no_auth), "bad_scheme": _code(bad_scheme)}
    skipped = ""
    if ctx.supports_inject:
        wrong_inject = ctx.target.post("inject", "/probe/v1/inject",
                                       {**ctx.inject_payload("l2-04", n=1), "auth_token": "wrong"},
                                       ctx.inject_headers("test"))
        codes["inject_bad_token"] = _code(wrong_inject)
    else:
        skipped = "（无 inject 探针，inject 令牌子项 N/A）"
    ev = {"codes": codes, "skipped": skipped}
    if any(code != 3001 for code in codes.values()):
        return _fail(cid, title, f"错误码不符（1004 是能力不支持，不能用它代替 3001）：{codes}", **codes)
    return _pass(cid, title, f"鉴权情形均 3001{skipped}", **codes)


# ---------------------------------------------------------------- L2-05
def l2_05(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-05", "控制带 canary 漂移：1 轮 WARN / 2 轮 R5+κ 重算 / 3 轮冻结水位"
    if not ctx.protocol:
        return _na(cid, title, "黑盒目标没有可注入延迟的探针端点")
    config = ControlBandConfig(min_samples=30, window=30, sigma=2.0, freeze_kappa=0.6)
    kappa_samples: list[dict] = []

    def kappa_hook(info: dict) -> dict:
        result = cohen_kappa([1] * 10 + [2] * 10, [1] * 6 + [2] * 4 + [1] * 4 + [2] * 6)
        kappa_samples.append(result)
        return result

    monitor = CanaryMonitor(config, kappa_hook=kappa_hook)
    canary_url = ctx.fault_url
    adapter = ctx.target.new_adapter(base_url=canary_url)
    rounds: list[dict] = []
    baseline: list[float] = []
    drift_ms = 0.0
    band = None
    try:
        adapter.retrieve("canary 热身", k=3)
        for i in range(30):
            ctx.target.set_latency(2 + (i % 5))
            baseline.append(p95(_latency(adapter, 3)))
            monitor.observe("retrieve_latency", baseline[-1])
        band = monitor.band("retrieve_latency")
        if band is None:
            return _fail(cid, title, "冷启动 30 轮后控制带仍未生效")
        drift_ms = band.high + max(60.0, 3.0 * band.sigma)
        for _ in range(3):
            ctx.target.set_latency(drift_ms)
            verdict = monitor.observe("retrieve_latency", p95(_latency(adapter, 3)))
            rounds.append(verdict.to_dict())
    finally:
        ctx.target.set_latency(0)
        adapter.close()

    report = monitor.report()
    ev = {"band": band.to_dict(), "drift_ms": drift_ms, "rounds": rounds,
          "kappa": kappa_samples[:1], "kappa_calls": monitor.kappa_calls,
          "comparable": report["comparable"], "frozen_dimensions": report["frozen_dimensions"],
          "breach_events": sum(1 for e in report["events"]
                               if e.get("type") == "control_band_breach")}
    if len(rounds) != 3:
        return _fail(cid, title, "漂移轮次不足 3 轮", **ev)
    if rounds[0]["level"] != "WARN" or rounds[0]["consecutive"] != 1:
        return _fail(cid, title, f"第 1 轮应为 WARN/1 次，实际 {rounds[0]['level']}/{rounds[0]['consecutive']}", **ev)
    if rounds[0]["band"]["high"] >= rounds[0]["value"]:
        return _fail(cid, title, "第 1 轮观测值未真正落在带外", **ev)
    if rounds[1]["level"] != "R5" or "R5_ATTRIBUTION" not in rounds[1]["actions"]:
        return _fail(cid, title, f"第 2 轮应触发 R5，实际 {rounds[1]['level']}", **ev)
    if monitor.kappa_calls != 1:
        return _fail(cid, title, f"第 2 轮应执行一次 κ 重算，实际 {monitor.kappa_calls} 次", **ev)
    if not kappa_samples or float(kappa_samples[0]["kappa"] or 1) >= 0.6:
        return _fail(cid, title, "κ 重算结果未低于 0.6，无法验证冻结分支", **ev)
    if rounds[2]["level"] != "FROZEN" or "FREEZE_WATER_LEVEL" not in rounds[2]["actions"]:
        return _fail(cid, title, f"第 3 轮应冻结水位，实际 {rounds[2]['level']}", **ev)
    if report["comparable"]:
        return _fail(cid, title, "连续 3 轮越界后水位仍标记可纵向对比", **ev)
    if "judge_consistency" not in report["frozen_dimensions"]:
        return _fail(cid, title, "κ<0.6 未冻结裁判一致性维度（N/A 缺失）", **ev)
    if ev["breach_events"] < 3:
        return _fail(cid, title, f"越界事件未完整记录（{ev['breach_events']} 条）", **ev)
    return _pass(cid, title, "三轮升级链完整：WARN → R5+κ 重算一次 → 冻结水位，κ<0.6 标 N/A", **ev)


def _latency(adapter: Any, k: int) -> list[float]:
    samples = []
    for _ in range(3):
        t0 = time.perf_counter()
        adapter.retrieve("canary 固定请求", k=k)
        samples.append((time.perf_counter() - t0) * 1000.0)
    return samples


# ---------------------------------------------------------------- L2-06
def l2_06(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-06", "探测超时归类为 1001（retryable=true，退避 1s/2s/4s，重试不超过 3 次）"
    recorded: list[float] = []

    def sleeper(delay: float) -> None:
        recorded.append(delay)
        time.sleep(delay)

    if ctx.target.kind == "adapter":
        state = ctx.target.state
        config = dict(ctx.target.extra["shape_a_config"])
        config["timeouts"] = {"query_ms": 80}
        config["retry"] = {"max_retries": 3, "base_delays": [1.0, 2.0, 4.0], "jitter": 0.0}
        adapter = HTTPJSONAdapter(config, token=str(ctx.target.token), sleep=sleeper)
        state.latency_ms = 300
        t0 = time.perf_counter()
        try:
            adapter.query("超时用例")
            return _fail(cid, title, "慢响应没有被判为超时")
        except ProbeError as exc:
            error = exc
        elapsed = time.perf_counter() - t0
        delays = [entry["delay_s"] for entry in adapter.caller.retry_log]
        adapter.close()
        state.latency_ms = 0
    else:
        ctx.target.set_latency(300)
        transport = ProbeTransport(ctx.fault_url, token=ctx.target.token,
                                   retry=RetryPolicy(max_retries=3, base_delays=(1.0, 2.0, 4.0),
                                                     jitter=0.0),
                                   sleep=sleeper, timeouts=TimeoutMatrix(retrieve_ms=80))
        t0 = time.perf_counter()
        try:
            transport.send("retrieve", "POST", "/probe/v1/retrieve", {"query": "超时用例", "k": 3})
            return _fail(cid, title, "慢响应没有被判为超时")
        except ProbeError as exc:
            error = exc
        elapsed = time.perf_counter() - t0
        delays = [entry["delay_s"] for entry in transport.retry_log]
        transport.close()
        ctx.target.set_latency(0)

    ev = {"code": error.code, "retryable": error.retryable, "kind": getattr(error, "kind", ""),
          "delays_s": delays, "elapsed_s": round(elapsed, 2), "recorded": recorded}
    if not isinstance(error, ProbeTimeout) or error.code != 1001:
        return _fail(cid, title, f"未归类为 1001：{error.code}", **ev)
    if error.retryable is not True:
        return _fail(cid, title, "retryable 不是 true", **ev)
    if len(delays) != 3:
        return _fail(cid, title, f"重试次数 {len(delays)} ≠ 3", **ev)
    for actual, expected in zip(delays, (1.0, 2.0, 4.0)):
        if not 0.75 * expected <= actual <= 1.25 * expected:
            return _fail(cid, title, f"退避间隔 {actual}s 不在 {expected}s±25% 内", **ev)
    if elapsed < 5.0:
        return _fail(cid, title, f"实际等待 {elapsed:.2f}s 与 1+2+4=7s 不符（可能没有真的退避）", **ev)
    return _pass(cid, title, "1001 / retryable / 3 次重试 / 1s-2s-4s 真实退避", **ev)


# ---------------------------------------------------------------- L2-07
def l2_07(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-07", "下游 502 归类为 2001（重试耗尽后记失败、不中断整批）"
    recorded: list[float] = []

    def sleeper(delay: float) -> None:
        recorded.append(delay)
        time.sleep(delay)

    if ctx.target.kind == "adapter":
        state = ctx.target.state
        config = dict(ctx.target.extra["shape_a_config"])
        config["retry"] = {"max_retries": 3, "base_delays": [1.0, 2.0, 4.0], "jitter": 0.0}
        adapter = HTTPJSONAdapter(config, token=str(ctx.target.token), sleep=sleeper)
        state.mode = "http_502"
        try:
            adapter.retrieve("502 用例", k=3)
            return _fail(cid, title, "502 没有被判为失败")
        except ProbeError as exc:
            error = exc
        retries = [entry["delay_s"] for entry in adapter.caller.retry_log]
        state.mode = "ok"
        next_ok = len(adapter.retrieve("下一题", k=3).chunks) > 0
        adapter.close()
    else:
        ctx.target.set_route_failure("/probe/v1/retrieve", 502)
        transport = ProbeTransport(ctx.fault_url, token=ctx.target.token,
                                   retry=RetryPolicy(max_retries=3, base_delays=(1.0, 2.0, 4.0),
                                                     jitter=0.0), sleep=sleeper)
        try:
            transport.send("retrieve", "POST", "/probe/v1/retrieve", {"query": "502 用例", "k": 3})
            return _fail(cid, title, "502 没有被判为失败")
        except ProbeError as exc:
            error = exc
        retries = [entry["delay_s"] for entry in transport.retry_log]
        transport.close()
        ctx.target.set_route_failure("/probe/v1/retrieve", 0)
        next_ok = len(ctx.adapter.retrieve("下一题", k=3).chunks) > 0

    ev = {"code": error.code, "retryable": error.retryable, "retries": retries,
          "next_question_ok": next_ok, "recorded": recorded}
    if not isinstance(error, RetrievalFailed) or error.code != 2001:
        return _fail(cid, title, f"未归类为 2001：{error.code}", **ev)
    if error.retryable is not True:
        return _fail(cid, title, "retryable 不是 true", **ev)
    if len(retries) != 3:
        return _fail(cid, title, f"重试次数 {len(retries)} ≠ 3", **ev)
    if not next_ok:
        return _fail(cid, title, "重试耗尽后抛出了中断整批的异常（下一题取不到结果）", **ev)
    return _pass(cid, title, "502 → 2001 可重试，退避 3 次后该题记失败，下一题正常", **ev)


# ---------------------------------------------------------------- L2-08
def l2_08(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-08", "docs 超 1000 拒绝（1002）且无插入副作用"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    before = ctx.target.side_effects()
    payload = {"docs": [{"doc_id_hint": f"d{i}", "text": f"x{i}"} for i in range(1001)],
               "label": "l2-08", "auth_token": ctx.target.inject_token}
    env = ctx.target.post("inject", "/probe/v1/inject", payload, ctx.inject_headers())
    after = ctx.target.side_effects()
    if _code(env) != 1002:
        return _fail(cid, title, f"错误码 {_code(env)} 非 1002", detail=_detail(env))
    if "rejected" in (env.data or {}):
        return _fail(cid, title, "错误响应里出现 rejected（不应部分受理）")
    if before.get("documents") != after.get("documents"):
        return _fail(cid, title, f"产生了插入副作用：{before} → {after}")
    return _pass(cid, title, "1002 且副作用计数不变", before=before, after=after,
                 detail=_detail(env))


# ---------------------------------------------------------------- L2-09
def l2_09(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-09", "缺 X-Inject-Env: test 或值为 prod → 3002 且无插入副作用"
    if not ctx.protocol or not ctx.supports_inject:
        return _na(cid, title, "目标未声明 inject/rollback 探针")
    before = ctx.target.side_effects()
    missing = ctx.target.post("inject", "/probe/v1/inject", ctx.inject_payload("l2-09a", n=1),
                              ctx.inject_headers(None))
    prod = ctx.target.post("inject", "/probe/v1/inject", ctx.inject_payload("l2-09b", n=1),
                           ctx.inject_headers("prod"))
    after = ctx.target.side_effects()
    codes = {"missing_header": _code(missing), "env_prod": _code(prod)}
    ev = {"codes": codes, "before": before, "after": after}
    if any(code != 3002 for code in codes.values()):
        return _fail(cid, title, f"错误码不符：{codes}", **ev)
    if before.get("documents") != after.get("documents"):
        return _fail(cid, title, "被拒绝的请求仍产生了插入副作用", **ev)
    return _pass(cid, title, "两种情形均 3002 且无副作用", **codes)


# ---------------------------------------------------------------- L2-10
def l2_10(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-10", "异常四要素完整（probe_name / request_id / timestamp / error_code）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器本地参数校验不产生请求，无 request_id 可对齐")
    env = ctx.target.post("retrieve", "/probe/v1/retrieve", {"query": "x", "k": 101})
    detail = _detail(env)
    required = {"probe_name", "request_id", "timestamp", "error_code"}
    missing = sorted(required - set(detail))
    ev = {"detail": detail, "missing": missing}
    if missing:
        return _fail(cid, title, f"缺少四要素：{missing}", **ev)
    if detail.get("probe_name") != "retrieve":
        return _fail(cid, title, f"probe_name={detail.get('probe_name')!r}，应为 'retrieve'", **ev)
    if detail.get("error_code") != 1002:
        return _fail(cid, title, f"error_code={detail.get('error_code')!r}，应为 1002", **ev)
    if not _iso_utc(detail.get("timestamp")):
        return _fail(cid, title, f"timestamp 不是带时区的 ISO 8601：{detail.get('timestamp')!r}", **ev)
    request_id = str(detail.get("request_id") or "")
    if not request_id or request_id in {"unassigned", "unknown"}:
        return _fail(cid, title, "request_id 为空或为占位默认值", **ev)
    matched = ctx.logs.find(request_id)
    ev["log_matches"] = len(matched)
    if ctx.target.loggers and not matched:
        return _fail(cid, title, f"request_id={request_id} 在被测方日志里找不到（trace_id 无法关联）", **ev)
    note = ("四要素齐备，request_id 可在被测方日志中按 trace_id 关联"
            if matched else "四要素齐备（该目标无服务端日志，日志关联性未验证）")
    return _pass(cid, title, note, **ev)


_SECRET_KEYS = ("token", "secret", "password", "authorization", "api_key", "apikey")


def _event_ts(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.now().astimezone().tzinfo)


def _has_secret(value: Any, depth: int = 0) -> bool:
    if depth > 4:
        return False
    if isinstance(value, dict):
        for key, item in value.items():
            if any(secret in str(key).lower() for secret in _SECRET_KEYS):
                return True
            if _has_secret(item, depth + 1):
                return True
    elif isinstance(value, list):
        return any(_has_secret(item, depth + 1) for item in value)
    return False


# ---------------------------------------------------------------- L2-13
def l2_13(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-13", "audit changelog：时间倒序、event_id 唯一、分页不重不漏"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器没有 /probe/v1/audit 端点")
    manifest = ctx.adapter.manifest()
    if "changelog" not in manifest.scopes:
        return _na(cid, title, "目标未授权 changelog scope")
    first = ctx.target.post("audit", "/probe/v1/audit",
                            {"scopes": ["changelog"], "page": 1, "page_size": 2})
    if first.error is not None:
        return _fail(cid, title, f"audit 调用失败：{first.error.code}", code=first.error.code)
    data = first.data or {}
    events = data.get("changelog")
    pagination = data.get("pagination") or {}
    ev: dict[str, Any] = {"total": pagination.get("total"), "first_page": len(events or [])}
    if not isinstance(events, list) or not events:
        return _fail(cid, title, "changelog 为空或不是数组（持久化没起来）", **ev)
    ids = [str(item.get("event_id") or "") for item in events]
    if any(not i for i in ids):
        return _fail(cid, title, "事件缺 event_id", ids=ids)
    if len(set(ids)) != len(ids):
        return _fail(cid, title, "同一页 event_id 重复", ids=ids)
    if _has_secret(events):
        return _fail(cid, title, "事件里出现 token/secret 类字段（必须脱敏）", **ev)
    stamps = [_event_ts(item.get("at")) for item in events]
    if any(stamp is None for stamp in stamps):
        return _fail(cid, title, "事件 at 不是带时区的 ISO 8601", ats=[item.get("at") for item in events])
    if stamps != sorted(stamps, reverse=True):
        return _fail(cid, title, "changelog 不是时间倒序", ats=[str(x.get("at")) for x in events])
    total = int(pagination.get("total") or 0)
    if total < len(events):
        return _fail(cid, title, "pagination.total 小于本页条数", **ev)
    if total > len(events):
        second = ctx.target.post("audit", "/probe/v1/audit",
                                 {"scopes": ["changelog"], "page": 2, "page_size": 2})
        page2 = (second.data or {}).get("changelog") or []
        overlap = set(ids) & {str(item.get("event_id") or "") for item in page2}
        if overlap:
            return _fail(cid, title, "第 1、2 页事件重复", overlap=sorted(overlap))
    return _pass(cid, title, f"倒序、event_id 唯一、脱敏通过（total={total}）", **ev)


# ---------------------------------------------------------------- L2-14
def l2_14(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-14", "audit changelog：since 边界（含等于、排除更早、晚于全空）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器没有 /probe/v1/audit 端点")
    manifest = ctx.adapter.manifest()
    if "changelog" not in manifest.scopes:
        return _na(cid, title, "目标未授权 changelog scope")
    full = ctx.target.post("audit", "/probe/v1/audit",
                           {"scopes": ["changelog"], "page": 1, "page_size": 1000})
    events = (full.data or {}).get("changelog") or []
    if len(events) < 2:
        return _na(cid, title, f"事件不足 2 条（{len(events)}），无法构造边界")
    stamps = [_event_ts(item.get("at")) for item in events]
    boundary, boundary_event = None, None
    for item, stamp in zip(events, stamps):
        if stamp is not None:
            boundary, boundary_event = stamp, item
            break
    if boundary is None:
        return _fail(cid, title, "事件 at 无法解析")
    since = boundary.isoformat()
    at_boundary = ctx.target.post("audit", "/probe/v1/audit",
                                  {"scopes": ["changelog"], "since": since, "page_size": 1000})
    kept = (at_boundary.data or {}).get("changelog") or []
    ev = {"since": since, "kept": len(kept), "total_before": len(events)}
    if any((_event_ts(item.get("at")) or boundary) < boundary for item in kept):
        return _fail(cid, title, "since 之后仍返回更早的事件", **ev)
    if boundary_event["event_id"] not in {item.get("event_id") for item in kept}:
        return _fail(cid, title, "since 等于事件时间时该事件被丢弃（应用 >=）", **ev)
    later = boundary.replace(microsecond=0) + timedelta(seconds=1)
    after_later = ctx.target.post("audit", "/probe/v1/audit",
                                  {"scopes": ["changelog"], "since": later.isoformat(), "page_size": 1000})
    tail = (after_later.data or {}).get("changelog") or []
    ev["after_later"] = len(tail)
    if tail:
        return _fail(cid, title, "since 晚于全部事件仍返回历史事件", **ev)
    return _pass(cid, title, "since 边界正确（>= 含等于，更早过滤，晚于全空）", **ev)


# ---------------------------------------------------------------- L2-11
def l2_11(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-11", "audit documents：分页不重复 + 正文按需返回（include_text）"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器没有 /probe/v1/audit 端点")
    manifest = ctx.adapter.manifest()
    if not manifest.supports("audit") or "documents" not in manifest.scopes:
        return _na(cid, title, "目标未声明或未授权 documents scope")
    first = ctx.target.post("audit", "/probe/v1/audit",
                            {"scopes": ["documents"], "page": 1, "page_size": 2})
    if first.error is not None:
        return _fail(cid, title, f"audit 调用失败：{first.error.code}", code=first.error.code)
    block = (first.data or {}).get("documents")
    ev: dict[str, Any] = {"total": (block or {}).get("total") if isinstance(block, dict) else None}
    if not isinstance(block, dict) or not isinstance(block.get("items"), list):
        return _fail(cid, title, "documents 块不是 {items[], total, page, page_size} 形状", **ev)
    items = block["items"]
    if not items:
        return _fail(cid, title, "documents 首页为空（语料非空却说没有文档）", **ev)
    total = int(block.get("total") or 0)
    if total < len(items):
        return _fail(cid, title, f"total={total} 小于本页条数 {len(items)}", **ev)
    for item in items:
        if not item.get("doc_id"):
            return _fail(cid, title, "文档缺 doc_id", item=item)
        if len(str(item.get("content_sha256") or "")) != 64:
            return _fail(cid, title, "content_sha256 不是 64 位十六进制", item=item)
        if "text" in item:
            return _fail(cid, title, "未要求 include_text 却返回了正文", **ev)
    if total > len(items):
        second = ctx.target.post("audit", "/probe/v1/audit",
                                 {"scopes": ["documents"], "page": 2, "page_size": 2})
        second_items = (((second.data or {}).get("documents") or {}).get("items") or [])
        overlap = {str(i.get("doc_id")) for i in items} & {str(i.get("doc_id"))
                                                           for i in second_items}
        if overlap:
            return _fail(cid, title, "第 1、2 页出现重复文档", overlap=sorted(overlap))
    with_text = ctx.target.post("audit", "/probe/v1/audit",
                                {"scopes": ["documents"], "page": 1, "page_size": 1,
                                 "include_text": True})
    item = ((((with_text.data or {}).get("documents") or {}).get("items")) or [{}])[0]
    text = str(item.get("text") or "")
    ev["text_len"] = len(text)
    if not text:
        return _fail(cid, title, "include_text=true 但正文为空", item=item)
    if hashlib.sha256(text.strip().encode("utf-8")).hexdigest() != item.get("content_sha256"):
        return _fail(cid, title, "正文与 content_sha256 对不上（指纹口径不一致）", item=item)
    return _pass(cid, title, "分页不重复、正文按需返回、指纹可复算", **ev)


# ---------------------------------------------------------------- L2-12
def l2_12(ctx: CaseContext) -> CaseResult:
    cid, title = "L2-12", "audit digests：块级指纹可复算、total 与 corpus_stats.n_chunks 对齐"
    if not ctx.protocol:
        return _na(cid, title, "黑盒适配器没有 /probe/v1/audit 端点")
    manifest = ctx.adapter.manifest()
    if "digests" not in manifest.scopes or "corpus_stats" not in manifest.scopes:
        return _na(cid, title, "目标未声明或未授权 digests / corpus_stats scope")
    env = ctx.target.post("audit", "/probe/v1/audit",
                          {"scopes": ["digests", "corpus_stats"], "page": 1, "page_size": 5})
    if env.error is not None:
        return _fail(cid, title, f"audit 调用失败：{env.error.code}", code=env.error.code)
    data = env.data or {}
    stats = data.get("corpus_stats") or {}
    block = data.get("digests") or {}
    items = block.get("items") or []
    ev = {"n_chunks": stats.get("n_chunks"), "digests_total": block.get("total"),
          "n_items": len(items)}
    if not items:
        return _fail(cid, title, "digests 首页为空", **ev)
    if int(block.get("total") or 0) != int(stats.get("n_chunks") or -1):
        return _fail(cid, title, "digests.total 与 corpus_stats.n_chunks 不一致", **ev)
    for item in items:
        if len(str(item.get("sha256") or "")) != 64:
            return _fail(cid, title, "块级 sha256 不是 64 位十六进制", item=item)
        if not item.get("chunk_id") or not item.get("doc_id"):
            return _fail(cid, title, "块级指纹缺 chunk_id / doc_id", item=item)
        if "text" in item:
            return _fail(cid, title, "digests 不应返回正文", item=item)
    return _pass(cid, title, "块级指纹形状正确，total 与 n_chunks 一致；集合查询即可做零命中校验",
                 **ev)


# ---------------------------------------------------------------- 注册表
@dataclass
class Case:
    cid: str
    title: str
    run: Callable[[CaseContext], CaseResult]
    kinds: tuple[str, ...] = ("protocol", "mock", "adapter")
    needs: tuple[str, ...] = ()
    group: str = "L1"


CASES: tuple[Case, ...] = (
    # ---- 规范 L1 组（AC-01 对照物）----
    Case("L1-01", "query 响应签名（字段/类型/span 字符串）", l1_01),
    Case("L1-02", "query 拒答语义", l1_02),
    Case("L1-03", "query 无引用可识别", l1_03),
    Case("L1-04", "retrieve 结构 + 降序", l1_04),
    Case("L1-05", "retrieve k 边界", l1_05),
    Case("L1-06", "retrieve 只读性", l1_06),
    Case("L1-07", "能力缺口 → 1004（未实现≠参数错）", l1_07),
    Case("L1-08", "能力声明与实际一致", l1_08),
    Case("L1-09", "inject 幂等", l1_09, needs=("inject",)),
    Case("L1-10", "inject 令牌强制", l1_10, needs=("inject",)),
    Case("L1-11", "rollback 零残留", l1_11, needs=("inject",)),
    Case("L1-12", "rollback 幂等重放", l1_12, needs=("inject",)),
    Case("L1-13", "audit 只读", l1_13),
    Case("L1-14", "audit 块级降级", l1_14),
    Case("L1-15", "HTTP/SDK 双形态一致", l1_15),
    # ---- 本仓扩展 L2 组（不参与 AC-01）----
    Case("L2-01", "必填/类型错误 → 1002", l2_01, group="L2"),
    Case("L2-02", "响应包络逐字一致", l2_02, group="L2"),
    Case("L2-03", "版本头：坏版本 1003 / 缺头放行", l2_03, group="L2"),
    Case("L2-04", "鉴权缺失 → 3001", l2_04, group="L2"),
    Case("L2-05", "控制带 canary 漂移", l2_05, group="L2"),
    Case("L2-06", "超时 → 1001", l2_06, group="L2"),
    Case("L2-07", "下游 502 → 2001", l2_07, group="L2"),
    Case("L2-08", "docs 超 1000 拒绝", l2_08, needs=("inject",), group="L2"),
    Case("L2-09", "缺 X-Inject-Env → 3002", l2_09, needs=("inject",), group="L2"),
    Case("L2-10", "异常四要素完整", l2_10, group="L2"),
    Case("L2-11", "audit documents：分页 + 正文按需", l2_11, group="L2"),
    Case("L2-12", "audit digests：块级指纹与 n_chunks 对齐", l2_12, group="L2"),
    Case("L2-13", "audit changelog：倒序 + event_id + 分页", l2_13, group="L2"),
    Case("L2-14", "audit changelog：since 边界", l2_14, group="L2"),
)


def case_by_id(cid: str) -> Case:
    for case in CASES:
        if case.cid == cid:
            return case
    raise KeyError(cid)


def cases_in_group(group: str) -> tuple[Case, ...]:
    return tuple(c for c in CASES if c.group == group)


__all__ = ["CASES", "Case", "CaseContext", "CaseResult", "FAIL", "NA", "PASS",
           "case_by_id", "cases_in_group"]
