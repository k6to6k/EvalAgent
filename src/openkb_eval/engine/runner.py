"""评测主循环：逐题调适配器、算指标、做适用性门。"""
from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from ..datasets.validator import Benchmark

# 组员的 stats.py 只有区间函数（bootstrap_mean_interval 等）；本仓的 bootstrap_ci
# 在驱动层，熔断与置信区间仍用它，语义不变。
from ..metric_driver.stats_rules import bootstrap_ci

# 检索口径直接用组员的指标模块（[本仓改动 2026-12-12]）：
# 以前取 metric_driver.legacy_retrieval，那份是我们自研的公式，已按口径要求下线。
# MRR 不在组员的指标集里（他的 recall 明细只带 hit_count），故不再输出 mrr@k。
from ..metrics.retrieval import dedup_docs, hit_at_k, ndcg_at_k, recall_at_k

# 熔断只看"可重试"的错误：1002/1004 这类是我们自己的参数错，重试也不会好。
_RETRYABLE_CODES = frozenset({1001, 2001, 2002, 2003})


def evaluate(bench: Benchmark, adapter: Any, *, k: int = 10, fetch_k: int | None = None,
             retriever: str | None = None, limit: int = 0,
             progress: Any = None, max_failure_rate: float = 0.2,
             abort_after: int = 5, workers: int = 1) -> dict:
    """用适配器逐题 retrieve，算指标；返回可直接写盘的 dict。

    `workers > 1` 时按批并发跑题（慢 SUT 上墙钟时间线性下降；每题的 `latency_ms`
    仍是各自单次调用的耗时，不因并发被平均）。并发模式仍按顺序检查熔断，
    但每批最多已经发出去 `workers * 4` 题，比串行模式多跑几条。

    单题失败**不中断整批**：失败项记 `error`，指标只对成功项计算，并在
    `run.failure_rate` / `run.usable` 里显式披露。失败率超过 `max_failure_rate`
    时 `usable=false`，CLI 会拒绝把它当成一次正常跑分。

    **熔断**：连续 `abort_after` 题都是可重试错误（1001/2001/2002/2003）时判目标不可用，
    提前中止并标 `status=aborted`——避免对已经挂掉的目标白跑几百题、刷满重试预算。
    不可重试错误（1002/1004/3001/3002 等）不触发熔断：那是配置问题，换环境再跑即可。

    语料没换对时（返回文档大量不属于本基准）仍整体拒绝打分，状态 `corpus_mismatch`。
    """
    k = max(1, min(int(k), 100))
    fetch_k = max(k, min(int(fetch_k or k), 100))
    # 探针层门：检索探针不可用（模式不允许 / 未声明）就直接拒绝，而不是跑到一半抛异常，
    # 让"跑不起来"和"跑出来很难看"这两件事在报告里分得开。
    layer = getattr(adapter, "probe_layer", None)
    if layer is not None:
        layer.gate("retrieve")
    queries = bench.queries[:limit] if limit else bench.queries

    rows: list[dict] = []
    failures: list[dict] = []
    consecutive_retryable = 0
    aborted = False
    abort_reason = ""
    workers = max(1, int(workers or 1))
    started = time.time()

    def _one(query: Any) -> tuple[dict, dict | None]:
        """跑一题，返回 (row, 错误明细或 None)。纯计算，串行与并发共用。"""
        gold_map = bench.gold(query.query_id)
        gold = sorted(gold_map)
        t0 = time.perf_counter()
        kwargs: dict[str, Any] = {}
        if retriever:
            kwargs["retriever"] = retriever
        try:
            result = adapter.retrieve(query.question, k=fetch_k, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 单题失败不得中断整批
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            detail = _error_detail(exc, query.query_id, elapsed_ms)
            return {
                "query_id": query.query_id,
                "question": query.question,
                "type": query.type,
                "answerable": query.answerable,
                "gold": gold,
                "returned": [],
                "error": detail,
                "latency_ms": elapsed_ms,
            }, detail
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        ranked = dedup_docs([getattr(c, "doc_id", "") for c in result.chunks])[:k]
        return {
            "query_id": query.query_id,
            "question": query.question,
            "type": query.type,
            "answerable": query.answerable,
            "gold": gold,
            "returned": ranked,
            "recall_at_5": recall_at_k(ranked, gold, 5) if k >= 5 else None,
            "recall_at_k": recall_at_k(ranked, gold, k),
            "ndcg_at_k": ndcg_at_k(ranked, gold_map, k),
            "hit_at_k": hit_at_k(ranked, gold, k),
            "latency_ms": int(result.latency_ms or elapsed_ms),
        }, None

    def _consume(index: int, query: Any, row: dict, detail: dict | None) -> bool:
        """记录一题结果，返回是否触发熔断（应中止整批）。"""
        nonlocal consecutive_retryable, aborted, abort_reason
        rows.append(row)
        if detail is None:
            consecutive_retryable = 0
        else:
            failures.append(detail)
            retryable = bool(detail.get("retryable")) or detail.get("code") in _RETRYABLE_CODES
            consecutive_retryable = consecutive_retryable + 1 if retryable else 0
            if bool(abort_after) and consecutive_retryable >= int(abort_after):
                aborted = True
                abort_reason = (f"连续 {consecutive_retryable} 题可重试失败"
                                f"（{detail.get('symbol') or detail.get('type')}），"
                                "判定目标不可用，提前中止（熔断）")
                return True
        if progress:
            progress(index, len(queries), query.query_id)
        return False

    if workers == 1:
        for i, query in enumerate(queries, start=1):
            row, detail = _one(query)
            if _consume(i, query, row, detail):
                break
    else:
        # 并发只对慢 SUT 有意义：批内并行、批间检查熔断，避免对挂掉的目标白跑太多
        from concurrent.futures import ThreadPoolExecutor

        batch_size = max(workers * 4, workers)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(queries), batch_size):
                batch = queries[start:start + batch_size]
                outcomes = list(pool.map(_one, batch))
                stop = False
                for offset, (query, (row, detail)) in enumerate(zip(batch, outcomes, strict=False), start=1):
                    stop = _consume(start + offset, query, row, detail)
                    if stop:
                        break
                if stop:
                    break

    ok_rows = [r for r in rows if not r.get("error")]
    returned_total = sum(len(r["returned"]) for r in rows)
    in_corpus_total = sum(1 for r in rows for d in r["returned"] if d in bench.doc_ids)
    overlap = (in_corpus_total / returned_total) if returned_total else 0.0
    if aborted:
        status, reason = "aborted", abort_reason
    elif not ok_rows:
        status, reason = ("all_failed", f"全部 {len(failures)} 题失败，无法出分") if failures             else ("no_results", "没有任何可判分的查询")
    elif returned_total == 0:
        status, reason = "no_results", "成功的查询也没有返回任何文档"
    elif overlap < 0.5:
        status, reason = "corpus_mismatch", (
            f"返回文档中只有 {overlap:.1%} 属于本基准语料；目标库很可能没有导入这份语料，"
            "指标会变成假 0，拒绝打分")
    elif failures:
        status, reason = "partial", f"{len(failures)}/{len(rows)} 题失败，指标只按成功项计算"
    else:
        status, reason = "ok", ""

    failure_rate = round(len(failures) / len(rows), 4) if rows else 0.0
    usable = status in {"ok", "partial"} and failure_rate <= max_failure_rate
    if status == "partial" and not usable:
        reason += f"；失败率 {failure_rate:.1%} 超过阈值 {max_failure_rate:.0%}，本次跑分不可用"

    metric_specs = [
        ("recall@5", "recall_at_5"),
        (f"recall@{k}", "recall_at_k"),
        (f"ndcg@{k}", "ndcg_at_k"),
        (f"hit@{k}", "hit_at_k"),
    ]
    if k < 5:
        metric_specs = [spec for spec in metric_specs if spec[0] != "recall@5"]
    metrics: dict[str, dict] = {}
    if status in {"ok", "partial"}:
        for label, key in metric_specs:
            values = [r[key] for r in ok_rows if r.get(key) is not None]
            if not values:
                continue
            metrics[label] = {
                "value": round(sum(values) / len(values), 6),
                "n": len(values),
                "ci": bootstrap_ci(values),
            }

    latencies = sorted(r["latency_ms"] for r in ok_rows)
    latency = {
        "p50_ms": latencies[len(latencies) // 2] if latencies else None,
        "p95_ms": latencies[min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))]
        if latencies else None,
        "mean_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
    }

    return {
        "benchmark": bench.summary(),
        "system": {
            "adapter": getattr(adapter, "name", type(adapter).__name__),
            "base_url": getattr(adapter, "base_url", ""),
            # 接入级别：优先取探针层的判定，没有探针层的适配器退回自己声明的 modes
            "mode": (getattr(layer, "mode", "") if layer is not None
                     else (str(getattr(adapter, "modes", ("",))[0]).lower()
                           if getattr(adapter, "modes", ()) else "")),
            "kb": getattr(adapter, "kb", None),
            "retriever": retriever,
            "k": k,
            "fetch_k": fetch_k,
            "probe_stats": adapter.stats() if callable(getattr(adapter, "stats", None)) else {},
            "defects": adapter.defects() if callable(getattr(adapter, "defects", None)) else [],
        },
        "run": {
            "started_at": datetime.fromtimestamp(started, tz=UTC).isoformat(timespec="seconds"),
            "duration_s": round(time.time() - started, 2),
            "n_queries": len(rows),
            "n_ok": len(ok_rows),
            "n_failed": len(failures),
            "failure_rate": failure_rate,
            "aborted": aborted,
            "abort_reason": abort_reason,
            "n_planned": len(queries),
            "usable": usable,
            "status": status,
            "reason": reason,
            "corpus_overlap": round(overlap, 4),
        },
        "failures": failures,
        "metrics": metrics,
        "latency": latency,
        "per_query": rows,
    }


def _error_detail(exc: BaseException, query_id: str, elapsed_ms: int) -> dict:
    """把单题异常折成可归档的失败项；不改异常语义，不吞错误。"""
    detail = {
        "query_id": query_id,
        "type": type(exc).__name__,
        "message": str(exc)[:500],
        "latency_ms": elapsed_ms,
    }
    for attr in ("code", "symbol", "retryable", "kind", "request_id"):
        value = getattr(exc, attr, None)
        if value is not None:
            detail[attr] = value
    return detail
