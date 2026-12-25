#!/usr/bin/env python
"""四类探针现场演示（fg_whitebox）：capability / retrieve / query / audit / inject+rollback。

用法：
    C:\\Python312\\python.exe scripts\\demo_probes.py

说明：
  * 只做演示，不写 RUN 台账；
  * 注入的文档在 finally 中保证回滚，并校验 residual=0、回滚后检索不可见；
  * cleanup_token 只显示前缀，不在终端完整打印。
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.sdk import adapter_from_registry  # noqa: E402


def _load_local_inject_token() -> str:
    """从本仓 config.yaml 读取注入令牌并设置到环境变量；不打印令牌。"""
    if os.environ.get("OPENKB_EVAL_INJECT_AUTH_TOKEN"):
        return os.environ["OPENKB_EVAL_INJECT_AUTH_TOKEN"]
    try:
        import yaml

        cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
        token = str(((cfg.get("probe") or {}).get("inject") or {}).get("token") or "")
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        os.environ["OPENKB_EVAL_INJECT_AUTH_TOKEN"] = token
    return token


def _mask(token: str) -> str:
    if not token:
        return "(空)"
    return token[:6] + "…" + f"({len(token)} chars)"


def _section(title: str) -> None:
    print("\n" + "=" * 82, flush=True)
    print(title, flush=True)
    print("=" * 82, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="四类探针演示")
    ap.add_argument("--adapter", default="fg_whitebox")
    ap.add_argument("--question", default="研究生网上评教的系统网址是什么？")
    ap.add_argument("--demo-question", default="知识库的日常维护流程是什么？维护窗口在什么时候？")
    args = ap.parse_args()

    _load_local_inject_token()
    adapter = adapter_from_registry(args.adapter)
    layer = adapter.probe_layer
    manifest = layer.manifest()
    try:
        _section("0. capability：先协商能力（四类探针 / 接入档位 / 可达指标）")
        print(f"适配器：{adapter.name}（{getattr(adapter, 'base_url', '')}）", flush=True)
        print(f"接入模式：{manifest.modes}", flush=True)
        print(f"可用探针：{manifest.probes}", flush=True)
        print(f"声明 scopes：{sorted(manifest.scopes)}", flush=True)
        reachable, na = manifest.metrics()
        print(f"能力矩阵（旧 26 项口径）：可达 {len(reachable)} 项；"
              f"显式 N/A {len(na)} 项", flush=True)
        print("（最终 36 项台账由引擎按能力逐项出值或显式 N/A。）", flush=True)

        _section("1. retrieve 探针：按查询检索 Top-K（检索类指标的数据来源）")
        res = layer.retrieve(args.question, k=3)
        print(f"query={args.question!r}  k=3  chunks={len(res.chunks)}  "
              f"latency_ms={res.latency_ms}", flush=True)
        for i, c in enumerate(res.chunks, 1):
            snippet = " ".join(str(c.text or "").split())[:90]
            print(f"  {i}. doc_id={c.doc_id}  score={c.score}  text={snippet!r}", flush=True)

        _section("2. query 探针：回答 + 引用 + 本次生成上下文 / trace")
        qres = layer.query(args.question, trace=True)
        trace = qres.trace_info
        trace_id = (trace.get("trace_id") if isinstance(trace, dict)
                    else getattr(trace, "trace_id", None))
        contexts = (getattr(qres, "raw", {}) or {}).get("contexts") or []
        print(f"answer：{str(qres.answer)[:220]}", flush=True)
        print(f"refusal={qres.refusal}  citations={len(qres.citations)}  "
              f"contexts={len(contexts)}  trace_id={trace_id}", flush=True)
        if qres.citations:
            c = qres.citations[0]
            print(f"首条引用：doc_id={c.doc_id}  span={c.span!r}  score={c.score}", flush=True)

        _section("3. audit 探针：只读快照（语料计数 / 嵌入版本 / 变更日志）")
        if manifest.supports("audit"):
            report = layer.audit(["corpus_stats", "embedding_version", "changelog"])
            stats = report.get("corpus_stats") or {}
            emb = report.get("embedding_version") or {}
            changelog = report.get("changelog")
            print(f"corpus_stats：n_docs={stats.get('n_docs')}  "
                  f"n_chunks={stats.get('n_chunks') or stats.get('entries')}", flush=True)
            print(f"embedding_version：model={emb.get('model_name')}  dim={emb.get('dim')}  "
                  f"fingerprint={emb.get('version_fingerprint') or emb.get('current_fingerprint')}",
                  flush=True)
            print(f"changelog：{len(changelog) if isinstance(changelog, list) else type(changelog).__name__} 条",
                  flush=True)
        else:
            print("该适配器未声明 audit。", flush=True)

        _section("4. inject → retrieve → rollback：写测试文档 / 清理凭证 / 零残留")
        label = "demo-probe-" + uuid.uuid4().hex[:8]
        demo_doc = {
            "doc_id_hint": "demo-probe-doc",
            "text": ("内部运维手册：知识库的日常维护流程为每日增量备份，"
                     "维护窗口为每周日凌晨 2:00-4:00。演示标记 DEMO-PROBE-2026。"),
            "meta": {"origin": "demo-probe", "synthetic": True},
        }
        accepted: list[str] = []
        token = ""
        ok = True
        try:
            injected = layer.inject([demo_doc], label, auth_token=_load_local_inject_token())
            accepted = list(injected.accepted_ids)
            token = injected.cleanup_token
            print(f"inject：accepted_ids={accepted}  rejected={injected.rejected}  "
                  f"cleanup_token={_mask(token)}", flush=True)
            print(f"label={label}", flush=True)
            after_inject = layer.retrieve(args.demo_question, k=5)
            hit = [c for c in after_inject.chunks if c.doc_id in set(accepted)]
            print(f"注入后检索：命中注入文档 {len(hit)} 条；"
                  f"首条 score={hit[0].score if hit else '—'}", flush=True)
            for c in after_inject.chunks[:3]:
                snippet = " ".join(str(c.text or "").split())[:80]
                mark = "  <== 注入文档" if c.doc_id in set(accepted) else ""
                print(f"  doc_id={c.doc_id}  score={c.score}  {snippet!r}{mark}", flush=True)
        finally:
            if token:
                report = layer.rollback(token)
                clean = report.residual == 0
                print(f"rollback：cleaned_ids={report.cleaned_ids}  residual={report.residual}  "
                      f"duration_ms={report.duration_ms}  complete={clean}", flush=True)
                after_rollback = layer.retrieve(args.demo_question, k=5)
                still = [c for c in after_rollback.chunks if c.doc_id in set(accepted)]
                print(f"回滚后检索：注入文档仍可见 {len(still)} 条（应为 0）", flush=True)
                ok = clean and not still
                print("结果：" + ("OK（零残留，清理后可复现）" if ok else "FAIL（清理未完成）"),
                      flush=True)
            else:
                ok = False
                print("结果：FAIL（没有拿到 cleanup_token，注入状态不明）", flush=True)
        return 0 if ok else 1
    finally:
        adapter.close()


if __name__ == "__main__":
    raise SystemExit(main())
