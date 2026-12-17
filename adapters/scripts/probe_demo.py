"""每个探针的返回结果怎么测 —— 真起服务、真发请求、把返回和判据并排打出来。

    python scripts/probe_demo.py             # 跑一遍，逐条 PASS/FAIL
    python scripts/probe_demo.py --raw       # 额外打印未裁剪的完整返回
    python scripts/probe_demo.py --only query,retrieve

判据就是交付文档里"该怎么测"的那部分：每个探针只断言它自己承诺的东西，
不跨探针兜底（例如 retrieve 不去断言答案质量，那是 query 的事）。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from openkb import config, probe  # noqa: E402
from openkb.service import app  # noqa: E402
from openkb_eval.testing.mocks.harness import ServerThread  # noqa: E402

RETRYABLE = {1001: True, 1002: False, 1003: False, 1004: False,
             2001: True, 2002: True, 2003: False, 3001: False, 3002: False}
REQUIRED_DETAIL = ("probe_name", "request_id", "timestamp", "error_code")

INJECT_TEXT = "超导量子比特在 20 mK 下的退相干时间受磁场相位噪声主导，加装磁屏蔽层可将其延长约三倍。"
INJECT_QUERY = "超导量子比特退相干时间受什么影响"


# ---------------------------------------------------------------- 输出
def _trim(value: Any, *, depth: int = 0) -> Any:
    """只裁剪给人看的长文本，不改结构：判据永远对着完整 JSON 判。"""
    if isinstance(value, str):
        return value if len(value) <= 120 else value[:117] + "…"
    if isinstance(value, list):
        return [_trim(v, depth=depth + 1) for v in value[:4]] + (
            [f"…(+{len(value) - 4})"] if len(value) > 4 else [])
    if isinstance(value, dict):
        return {k: _trim(v, depth=depth + 1) for k, v in value.items()}
    return value


class Demo:
    def __init__(self, base: str, token: str, raw: bool) -> None:
        self.base = base
        self.token = token
        self.raw = raw
        self.client = httpx.Client(base_url=base, timeout=120.0, trust_env=False)
        self.failures = 0
        self.results: list[tuple[str, int, int]] = []
        self._group = ""
        self._passed = 0
        self._total = 0

    # -- 预热 ------------------------------------------------------------
    def warmup(self) -> None:
        """首次调用要加载 bge 模型（十几秒）。不预热的话 latency_ms 判据会被冷启动污染。"""
        t0 = time.perf_counter()
        self.call("POST", "/probe/v1/retrieve", {"query": "预热", "k": 1})
        print(f"预热完成（含嵌入模型加载）: {int((time.perf_counter() - t0) * 1000)} ms")

    # -- 请求 ------------------------------------------------------------
    def call(self, method: str, path: str, body: dict | None = None,
             headers: dict | None = None, *, auth: bool = True,
             version: str | None = "1.0.0") -> dict:
        h = {"content-type": "application/json"}
        if auth:
            h["authorization"] = f"Bearer {self.token}"
        if version is not None:
            h["x-probe-version"] = version
        h.update(headers or {})
        resp = self.client.request(method, path, json=body, headers=h)
        payload = resp.json()
        if self.raw:
            print(f"\n{method} {path} → HTTP {resp.status_code}")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return payload

    # -- 断言 ------------------------------------------------------------
    def group(self, title: str) -> None:
        if self._group:
            self._close()
        self._group, self._passed, self._total = title, 0, 0
        print(f"\n[{title}]")

    def _close(self) -> None:
        self.results.append((self._group, self._passed, self._total))

    def check(self, cond: Any, label: str, got: Any = None) -> bool:
        self._total += 1
        if cond:
            self._passed += 1
            print(f"  PASS  {label}")
        else:
            self.failures += 1
            suffix = f"   ← 实际: {_trim(got)!r}" if got is not None else ""
            print(f"  FAIL  {label}{suffix}")
        return bool(cond)

    def show(self, payload: dict, keep: tuple[str, ...] | None = None) -> None:
        data = payload.get("data")
        if keep and isinstance(data, dict):
            data = {k: v for k, v in data.items() if k in keep}
        print("  返回: " + json.dumps(_trim(data if "data" in payload else payload),
                                     ensure_ascii=False))

    def envelope_shape(self, payload: dict, label: str) -> None:
        self.check(set(payload) <= {"ok", "data", "error", "probe_version"},
                   f"{label}: 包络只有 ok/data/error/probe_version 四个键", sorted(payload))
        self.check(payload.get("probe_version") == "1.0.0",
                   f"{label}: probe_version == '1.0.0'", payload.get("probe_version"))
        self.check(("data" in payload) != ("error" in payload),
                   f"{label}: data 与 error 互斥出现",
                   {"data": "data" in payload, "error": "error" in payload})

    def error_shape(self, payload: dict, label: str, code: int) -> None:
        self.envelope_shape(payload, label)
        err = payload.get("error") or {}
        self.check(payload.get("ok") is False, f"{label}: ok=false", payload.get("ok"))
        self.check(err.get("code") == code, f"{label}: code == {code}", err.get("code"))
        self.check(err.get("retryable") is RETRYABLE[code],
                   f"{label}: retryable 由 code 固定为 {RETRYABLE[code]}", err.get("retryable"))
        self.check(isinstance(err.get("message"), str) and err["message"],
                   f"{label}: message 非空", err.get("message"))
        detail = err.get("detail") or {}
        missing = [k for k in REQUIRED_DETAIL if k not in detail]
        self.check(not missing, f"{label}: detail 四要素齐全 {list(REQUIRED_DETAIL)}", missing)
        self.check(detail.get("error_code") == code,
                   f"{label}: detail.error_code 与 code 一致", detail.get("error_code"))

    # -- 收尾 ------------------------------------------------------------
    def done(self) -> int:
        self._close()
        self.client.close()
        print("\n" + "=" * 72)
        print(f"{'探针/分组':<26}{'PASS':>6}{'TOTAL':>7}  结论")
        print("-" * 72)
        for name, passed, total in self.results:
            verdict = "全过" if passed == total else f"{total - passed} 条不符"
            print(f"{name:<26}{passed:>6}{total:>7}  {verdict}")
        print("-" * 72)
        print(f"{'合计':<26}{sum(p for _, p, _ in self.results):>6}"
              f"{sum(t for _, _, t in self.results):>7}")
        return 1 if self.failures else 0


# ---------------------------------------------------------------- 各组判据
def run_capability(d: Demo) -> None:
    d.group("capability — 能力声明")
    payload = d.call("GET", "/probe/v1/capability")
    d.envelope_shape(payload, "capability")
    data = payload["data"]
    d.show(payload)
    d.check({"query", "retrieve", "inject", "rollback", "audit"} <= set(data.get("probes", [])),
            "声明的 probes 覆盖四类探针（含 rollback）", data.get("probes"))
    d.check(set(data.get("modes", [])) == {"whitebox"},
            "modes 只有 whitebox（这是白盒库，不能声明 blackbox）", data.get("modes"))
    d.check("acl_model" not in data.get("scopes", []),
            "audit 未授权 acl_model 时不列进 scopes（声明与行为一致）", data.get("scopes"))
    d.check(data.get("fields", {}).get("tokens") == "estimated",
            "fields.tokens 如实标 estimated（不是精确计数）", data.get("fields", {}).get("tokens"))
    d.check(set(data.get("params") or {}) == {"retrieve_filters", "query_tokens", "acl"},
            "params 三个键齐全（协议 v1.3 形状）", data.get("params"))
    detail = data.get("audit_scopes_detail") or {}
    d.check(detail.get("extraction", {}).get("implemented") is False,
            "未实现的 extraction 在 audit_scopes_detail 里显式标 implemented=false", detail.get("extraction"))
    d.check(isinstance(data.get("probe_version_manifest"), dict),
            "probe_version_manifest 存在（逐探针版本）", data.get("probe_version_manifest"))
    d.check(data.get("default_kb") == config.load()["probe"]["kb"],
            "default_kb 与 config.probe.kb 一致", data.get("default_kb"))


def run_query(d: Demo) -> None:
    d.group("query — 生成式问答")
    payload = d.call("POST", "/probe/v1/query",
                     {"question": "HTTP 缓存是什么", "trace": True, "timeout_ms": 30000})
    d.envelope_shape(payload, "query")
    data = payload["data"]
    d.show(payload, keep=("answer", "citations", "latency_ms", "tokens_in", "tokens_out",
                          "refusal", "refusal_reason", "kb", "token_count_method", "trace"))
    d.check(isinstance(data.get("answer"), str) and data["answer"].strip(),
            "answer 是非空字符串（拒答也算正常返回）", data.get("answer"))
    citations = data.get("citations") or []
    d.check(isinstance(citations, list), "citations 是数组", type(citations).__name__)
    d.check(all(c.get("doc_id") for c in citations), "每条 citation 都有 doc_id", citations)
    spans_ok = all(isinstance(c.get("span"), str) and (
        c["span"] == "" or (c["span"].count("-") == 1
                            and all(part.isdigit() for part in c["span"].split("-"))))
        for c in citations)
    d.check(spans_ok, "span 是字符串区间 \"start-end\"（定位不到为空串），协议 v1.3 写法",
            [c.get("span") for c in citations])
    d.check(all(0.0 <= float(c.get("score") or 0.0) <= 1.0 for c in citations),
            "citation.score 落在 [0,1]", [c.get("score") for c in citations])
    d.check(isinstance(data.get("latency_ms"), int) and data["latency_ms"] >= 0,
            "latency_ms 是非负整数", data.get("latency_ms"))
    d.check(isinstance(data.get("tokens_in"), int) and data["tokens_in"] > 0,
            "tokens_in > 0（上下文非空）", data.get("tokens_in"))
    d.check(data.get("token_count_method") in {"estimated", "reported"},
            "token_count_method 只能是 estimated / reported", data.get("token_count_method"))
    d.check(isinstance(data.get("refusal"), bool), "refusal 是布尔值，不是 null", data.get("refusal"))
    d.check((data.get("refusal") is False) == (data.get("refusal_reason") is None),
            "refusal 与 refusal_reason 必须一致（拒答才有原因）",
            {"refusal": data.get("refusal"), "reason": data.get("refusal_reason")})
    trace = data.get("trace") or {}
    d.check(len(str(trace.get("response_sha256") or "")) == 64,
            "trace.response_sha256 是 64 位十六进制（可复算）", trace.get("response_sha256"))
    d.check(bool(trace.get("context")), "trace.context 带实际生成上下文（faithfulness 要用）",
            len(trace.get("context") or []))
    d.check((trace.get("retrieval") or {}).get("top_k") == config.load()["probe"]["top_k"],
            "trace.retrieval.top_k 等于 config.probe.top_k", trace.get("retrieval"))

    again = d.call("POST", "/probe/v1/query", {"question": "HTTP 缓存是什么"})
    d.check(again["data"]["answer"] == data["answer"],
            "同一问题重复调用结果一致（探针无状态）",
            (data["answer"][:20], again["data"]["answer"][:20]))


def run_retrieve(d: Demo) -> None:
    d.group("retrieve — 纯检索")
    payload = d.call("POST", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 3})
    d.envelope_shape(payload, "retrieve")
    data = payload["data"]
    d.show(payload, keep=("chunks", "latency_ms", "kb", "retriever"))
    chunks = data.get("chunks") or []
    d.check(len(chunks) <= 3, "返回条数 <= k（不能超发）", len(chunks))
    scores = [float(c.get("score") or 0.0) for c in chunks]
    d.check(scores == sorted(scores, reverse=True), "按 score 降序（client 可信任顺序）", scores)
    d.check(all(c.get("doc_id") and c.get("text") for c in chunks),
            "每块都有 doc_id 与原文 text", [c.get("doc_id") for c in chunks])
    meta = [c.get("source_meta") or {} for c in chunks]
    d.check(all(m.get("chunk_id") for m in meta), "source_meta.chunk_id 齐全（可回溯到块）", meta)
    d.check(all(m.get("retriever") == "dense" for m in meta),
            "source_meta.retriever 标了实际检索器", [m.get("retriever") for m in meta])
    d.check(all("acl_label" in c for c in chunks), "每块带 acl_label（无模型也要显式给默认值）",
            [c.get("acl_label") for c in chunks])
    d.check(data.get("total_hint") is None,
            "dense 不给 total_hint（没有确切口径时宁可不给）", data.get("total_hint"))

    again = d.call("POST", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 3})
    d.check([c["doc_id"] for c in again["data"]["chunks"]] == [c["doc_id"] for c in chunks],
            "重复调用命中同一批块（可复现）",
            [c["doc_id"] for c in again["data"]["chunks"]])

    bm25 = d.call("POST", "/probe/v1/retrieve",
                  {"query": "HTTP 缓存", "k": 3, "retriever": "bm25"})
    bdata = bm25["data"]
    d.check(bdata.get("retriever") == "bm25", "retriever 可被请求覆盖", bdata.get("retriever"))
    d.check(isinstance(bdata.get("total_hint"), int),
            "bm25 给出 total_hint（分数 > 0 的块数，有确切定义）", bdata.get("total_hint"))
    d.check(all((c.get("source_meta") or {}).get("score_source") == "bm25"
                for c in bdata.get("chunks") or []),
            "bm25 分数不被 cos 归一化（score_source=bm25）",
            [(c.get("source_meta") or {}).get("score_source") for c in bdata.get("chunks") or []])


def run_inject(d: Demo) -> str:
    d.group("inject — 写入 + 幂等")
    payload = d.call("POST", "/probe/v1/inject",
                     {"docs": [{"doc_id_hint": "d-qbit-1", "text": INJECT_TEXT,
                                "title": "量子退相干笔记", "meta": {"case": "inject"}}],
                      "label": "demo", "auth_token": config.load()["probe"]["inject"]["token"]},
                     headers={"x-inject-env": "test"})
    d.envelope_shape(payload, "inject")
    data = payload["data"]
    d.show(payload)
    accepted = data.get("accepted_ids") or []
    d.check(len(accepted) == 1, "1 篇文档全部 accepted（不是靠 rejected 静默丢掉）",
            {"accepted": accepted, "rejected": data.get("rejected")})
    d.check(accepted and accepted[0].startswith("inj-"),
            "doc_id 由服务端签发（inj-<label>-<hint>），不信客户端自报",
            accepted[:1])
    d.check(str(data.get("cleanup_token") or "").startswith("cln-"),
            "返回 cleanup_token（rollback 的唯一凭据）", data.get("cleanup_token"))
    d.check(data.get("rejected") == [], "rejected 为空数组而不是缺字段", data.get("rejected"))

    replay = d.call("POST", "/probe/v1/inject",
                    {"docs": [{"doc_id_hint": "d-qbit-1", "text": INJECT_TEXT}],
                     "label": "demo", "auth_token": config.load()["probe"]["inject"]["token"]},
                    headers={"x-inject-env": "test"})
    d.check(replay["data"]["accepted_ids"] == accepted,
            "同 label + 同 doc_id_hint 重放返回同一个 doc_id（幂等，不产生副本）",
            replay["data"]["accepted_ids"])

    hit = d.call("POST", "/probe/v1/retrieve", {"query": INJECT_QUERY, "k": 3})
    injected = [c for c in hit["data"]["chunks"] if (c.get("source_meta") or {}).get("injected")]
    d.check(bool(injected), "注入的文档在 retrieve 里可被召回（写进去真的进去了）",
            [c.get("doc_id") for c in hit["data"]["chunks"]])
    d.check(all((c.get("source_meta") or {}).get("score_source") == "dense_cosine_injected"
                for c in injected),
            "注入块的分数来源标为 dense_cosine_injected（可区分原生/注入）",
            [(c.get("source_meta") or {}).get("score_source") for c in injected])
    return str(data.get("cleanup_token") or "")


def run_inject_guards(d: Demo) -> None:
    d.group("inject — 门禁")
    body = {"docs": [{"doc_id_hint": "x", "text": "x"}], "label": "demo",
            "auth_token": config.load()["probe"]["inject"]["token"]}
    no_env = d.call("POST", "/probe/v1/inject", body)
    d.error_shape(no_env, "缺 X-Inject-Env", 3002)
    d.check("X-Inject-Env" in json.dumps(no_env, ensure_ascii=False),
            "缺 X-Inject-Env → 3002（写操作必须显式声明测试环境）")

    wrong = d.call("POST", "/probe/v1/inject",
                   {**body, "auth_token": "not-the-token"}, headers={"x-inject-env": "test"})
    d.error_shape(wrong, "inject 令牌错", 3001)

    empty = d.call("POST", "/probe/v1/inject",
                   {"docs": [], "label": "demo",
                    "auth_token": config.load()["probe"]["inject"]["token"]},
                   headers={"x-inject-env": "test"})
    d.error_shape(empty, "docs 为空", 1002)


def run_rollback(d: Demo, cleanup_token: str) -> None:
    d.group("rollback — 清理 + 幂等重放")
    payload = d.call("POST", "/probe/v1/inject:rollback", {"cleanup_token": cleanup_token})
    d.envelope_shape(payload, "rollback")
    data = payload["data"]
    d.show(payload)
    d.check(isinstance(data.get("cleaned_ids"), list) and data["cleaned_ids"],
            "cleaned_ids 非空（真的删了东西）", data.get("cleaned_ids"))
    d.check(data.get("residual") == 0, "residual == 0（清理干净，不看 cleaned 数量猜）",
            data.get("residual"))
    d.check(isinstance(data.get("duration_ms"), int), "duration_ms 是整数", data.get("duration_ms"))

    after = d.call("POST", "/probe/v1/retrieve", {"query": INJECT_QUERY, "k": 3})
    still = [c["doc_id"] for c in after["data"]["chunks"]
             if (c.get("source_meta") or {}).get("injected")]
    d.check(not still, "回滚后注入块不再被召回（用检索证明，不是信 residual 字段）", still)

    replay = d.call("POST", "/probe/v1/inject:rollback", {"cleanup_token": cleanup_token})
    rdata = replay.get("data") or {}
    d.check(replay.get("ok") is True and rdata.get("already_rolled_back") is True,
            "同 token 重放 → already_rolled_back=true，不报错", rdata)
    d.check(rdata.get("cleaned_ids") == [] and rdata.get("residual") == 0,
            "重放回报 0 清理 / 0 残留（幂等，不重复计数）", rdata)

    unknown = d.call("POST", "/probe/v1/inject:rollback", {"cleanup_token": "cln-does-not-exist"})
    d.error_shape(unknown, "未知 token", 1002)


def run_audit(d: Demo) -> None:
    d.group("audit — 只读快照")
    before = len(probe.OVERLAY.docs)
    payload = d.call("POST", "/probe/v1/audit",
                     {"scopes": ["corpus_stats", "embedding_version", "changelog"],
                      "since": "2020-01-01T00:00:00Z"})
    d.envelope_shape(payload, "audit")
    data = payload["data"]
    d.show(payload, keep=("corpus_stats", "embedding_version", "degraded", "latency_ms"))
    stats = data.get("corpus_stats") or {}
    d.check(set(stats) >= {"entries", "language_dist", "freshness_coverage"},
            "corpus_stats 三个契约字段齐全", sorted(stats))
    dist = stats.get("language_dist") or {}
    d.check(abs(sum(dist.values()) - 1.0) < 1e-6,
            "language_dist 加起来 = 1.0（是占比不是计数）", sum(dist.values()))
    d.check(stats.get("freshness_coverage") == 0.0,
            "无时效字段的库如实报 freshness_coverage=0.0（不猜）",
            stats.get("freshness_coverage"))
    version = data.get("embedding_version") or {}
    d.check(bool(version.get("model_name")),
            "embedding_version.model_name 非空（溯源用）", version.get("model_name"))
    d.check(str(version.get("version_fingerprint") or "").startswith("fp_"),
            "version_fingerprint 形如 fp_<sha256 前缀>（实算的向量指纹）",
            version.get("version_fingerprint"))
    changelog = data.get("changelog") or []
    ops = {e.get("op") for e in changelog}
    d.check({"inject", "rollback"} <= ops,
            "changelog 记录了刚才的 inject / rollback（写操作可审计）", sorted(ops))
    d.check(len(probe.OVERLAY.docs) == before,
            "audit 前后叠加层文档数不变（只读，不能顺手改状态）",
            {"before": before, "after": len(probe.OVERLAY.docs)})

    degraded = d.call("POST", "/probe/v1/audit", {"scopes": ["corpus_stats", "acl_model"]})
    block = degraded["data"].get("acl_model_digest")
    d.check(block is None and "acl_model_digest" in (degraded["data"].get("degraded") or {}),
            "未授权 scope → null + data.degraded 给原因（块名为规范名 acl_model_digest）",
            degraded["data"].get("degraded"))

    illegal = d.call("POST", "/probe/v1/audit", {"scopes": ["corpus_stats", "nope"]})
    d.error_shape(illegal, "非法 scope", 1002)

    extraction = d.call("POST", "/probe/v1/audit", {"scopes": ["extraction"]})
    d.error_shape(extraction, "未实现 scope extraction", 1004)
    d.check(extraction["error"]["code"] != 1002,
            "已知但未实现的 scope 是 1004，不是 1002（1002 只留给非法枚举值）",
            extraction["error"]["code"])


def run_errors(d: Demo) -> None:
    d.group("错误包络 — 可本地触发的 5 个码")
    noauth = d.call("POST", "/probe/v1/query", {"question": "x"}, auth=False)
    d.error_shape(noauth, "缺 Bearer", 3001)
    d.check(noauth["error"]["code"] != 1004,
            "缺令牌是 3001，不是 1004（1004 只表示能力不支持）", noauth["error"]["code"])

    badver = d.call("POST", "/probe/v1/query", {"question": "x"}, version="2.0.0")
    d.error_shape(badver, "主版本不符", 1003)
    okminor = d.call("POST", "/probe/v1/query", {"question": "x"}, version="1.9.9")
    d.check(okminor.get("ok") is True, "主版本相同的小版本 1.9.9 可用（只比主版本）",
            okminor.get("probe_version"))

    unknown_kb = d.call("GET", "/probe/v1/capability", headers={"x-openkb-kb": "no_such_kb"})
    d.error_shape(unknown_kb, "未知知识库", 1002)

    filters = d.call("POST", "/probe/v1/retrieve",
                     {"query": "HTTP 缓存", "k": 3, "filters": {"acl": "public"}})
    d.error_shape(filters, "filters 非空", 1004)
    d.check("filters" in json.dumps(filters, ensure_ascii=False),
            "1004 时必须说明是 filters 不支持，不能静默忽略",
            filters["error"].get("detail"))

    too_many = d.call("POST", "/probe/v1/retrieve", {"query": "HTTP 缓存", "k": 101})
    d.error_shape(too_many, "k 超上限", 1002)
    d.check("100" in json.dumps(too_many["error"].get("detail"), ensure_ascii=False),
            "k 越界时报出 limit=100（客户端能自助修正）", too_many["error"].get("detail"))

    missing_k = d.call("POST", "/probe/v1/retrieve", {"query": "HTTP 缓存"})
    d.error_shape(missing_k, "缺 k", 1002)


def main() -> int:
    ap = argparse.ArgumentParser(description="逐探针演示返回结果与判据")
    ap.add_argument("--raw", action="store_true", help="打印完整原始返回")
    ap.add_argument("--only", default="", help="逗号分隔：capability,query,retrieve,inject,rollback,audit,errors")
    args = ap.parse_args()
    only = {s.strip() for s in args.only.split(",") if s.strip()}

    # 服务端探针日志是 JSON 行，会盖住判定输出；演示时只看结论。
    logging.getLogger("openkb.probe").setLevel(logging.ERROR)
    logging.getLogger("openkb.service").setLevel(logging.ERROR)

    cfg = config.load()
    token = cfg["probe"]["token"]
    cleanup_token = ""

    with ServerThread(app) as base:
        d = Demo(base, token, args.raw)
        print(f"目标: {base}   kb={cfg['probe']['kb']}   probe_version=1.0.0")
        d.warmup()
        try:
            if not only or "capability" in only:
                run_capability(d)
            if not only or "query" in only:
                run_query(d)
            if not only or "retrieve" in only:
                run_retrieve(d)
            if not only or "inject" in only:
                cleanup_token = run_inject(d)
                run_inject_guards(d)
            if not only or "rollback" in only:
                run_rollback(d, cleanup_token)
            if not only or "audit" in only:
                run_audit(d)
            if not only or "errors" in only:
                run_errors(d)
        finally:
            probe.reset()
            code = d.done()
        print("\n未在本脚本触发：1001 超时 / 2001 检索失败（见 conformance L1-12、L1-13，"
              "用故障注入代理制造）、\n2002 配额耗尽 / 2003 内部错误（本服务不产生，"
              "只在 mock 服务端用 forced_code 复现）。")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
