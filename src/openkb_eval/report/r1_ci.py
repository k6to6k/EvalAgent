"""R1 置信区间报告：点估计 + 95% 区间 + 逐题明细，JSON 与 Markdown 双份。

当前实现吃 `datasets.benchmark.evaluate()` 的结果（含 `benchmark/run/metrics/per_query`）。
按 RUN + cases 重写的版本尚未接入；这里先从 git 历史恢复被骨架化的实现，
让公共基线集的 `bench` 报告与现有集成测试重新可用。
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

_SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_label(label: str) -> str:
    return _SAFE_LABEL.sub("-", label).strip("-") or "system"


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.4f}"


def write_report(result: dict, out_dir: str | Path, *, label: str = "") -> dict[str, str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if label:
        result.setdefault("system", {})["label"] = label
    bench = result.get("benchmark") or {}
    system = result.get("system") or {}
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem = (
        f"bench_{bench.get('name', 'bench')}_"
        f"{_safe_label(label or system.get('adapter', 'system'))}_{ts}"
    )
    jp, mp = out / f"{stem}.json", out / f"{stem}.md"
    jp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_text(render_markdown(result), encoding="utf-8")
    return {"json": str(jp), "md": str(mp)}


def render_markdown(result: dict) -> str:
    bench = result.get("benchmark") or {}
    system = result.get("system") or {}
    run = result.get("run") or {}
    lines: list[str] = []
    display = system.get("label") or system.get("adapter", "")
    lines.append(f"# 公共基线集结果：{bench.get('name', '')} × {display}")
    lines.append("")
    lines.append(f"- 基线版本：{bench.get('version', '')}（{bench.get('title', '')}）")
    lines.append(
        f"- 语料指纹：`{str(bench.get('corpus_sha256', ''))[:16]}…`"
        f" · 文档 {bench.get('doc_count')} · 题目 {bench.get('query_count')}"
    )
    lines.append(f"- 许可 / 来源：{bench.get('license', '')} · {bench.get('source', '')}")
    lines.append(
        f"- 被测系统：`{display}`"
        f" · adapter `{system.get('adapter', '')}`"
        f" · base_url `{system.get('base_url', '') or '—'}`"
        f" · kb `{system.get('kb') or '—'}`"
        f" · retriever `{system.get('retriever') or '—'}`"
    )
    lines.append(
        f"- 评测参数：k={system.get('k')}（取数 {system.get('fetch_k')}）"
        f" · n={run.get('n_queries')} · 成功 {run.get('n_ok', run.get('n_queries'))}"
        f" · 失败 {run.get('n_failed', 0)} · 耗时 {run.get('duration_s')}s"
    )
    if run.get("usable") is False:
        lines.append(f"- **本次跑分不可用**：{run.get('reason', '')}")
    lines.append("")
    lines.append("## 适用性门")
    lines.append("")
    lines.append(f"- 状态：**{run.get('status')}**")
    lines.append(f"- 返回文档属于本基准语料的比例：{run.get('corpus_overlap')}")
    if run.get("reason"):
        lines.append(f"- 原因：{run.get('reason')}")
    lines.append("")
    if run.get("status") in {"ok", "partial"}:
        lines.append("## 指标")
        lines.append("")
        lines.append("| 指标 | 均值 | 95% CI | n |")
        lines.append("|---|---|---|---|")
        for name, item in (result.get("metrics") or {}).items():
            ci = item.get("ci") or {}
            ci_text = (
                f"[{_fmt(ci.get('low'))}, {_fmt(ci.get('high'))}]"
                if ci.get("low") is not None
                else "—"
            )
            lines.append(f"| {name} | {_fmt(item.get('value'))} | {ci_text} | {item.get('n')} |")
        lines.append("")
        latency = result.get("latency") or {}
        lines.append(
            f"延迟：p50 {latency.get('p50_ms')} ms · p95 {latency.get('p95_ms')} ms"
            f" · mean {latency.get('mean_ms')} ms"
        )
        lines.append("")
        lines.append(
            "> 口径：文档级去重后截 k；recall 按 gold 文档集合；nDCG 增益 2^grade-1；"
            "区间为固定种子的 percentile bootstrap。"
        )
        lines.append("")
        if result.get("failures"):
            lines.append("## 失败项")
            lines.append("")
            lines.append("| query | 错误 | code | retryable |")
            lines.append("|---|---|---|---|")
            for item in result["failures"][:20]:
                lines.append(
                    f"| {item.get('query_id')} | {item.get('message', '')[:80]} "
                    f"| {item.get('code', '—')} | {item.get('retryable', '—')} |"
                )
            lines.append("")
        lines.append("## 逐题明细（前 30 条）")
        lines.append("")
        lines.append("| query | 返回首条 | gold | recall@5 | nDCG@k |")
        lines.append("|---|---|---|---|---|")
        for row in (result.get("per_query") or [])[:30]:
            if row.get("error"):
                lines.append(
                    f"| {row.get('query_id')} | `ERROR` | "
                    f"{', '.join(row.get('gold') or []) or '—'} | — | — |"
                )
                continue
            first = row["returned"][0] if row.get("returned") else "—"
            lines.append(
                f"| {row.get('query_id')} | `{first}` | "
                f"{', '.join(row.get('gold') or []) or '—'} "
                f"| {_fmt(row.get('recall_at_5'))} | {_fmt(row.get('ndcg_at_k'))} |"
            )
    else:
        lines.append(
            "本次不输出指标：先确认目标库已导入本基准语料（`corpus.jsonl`），"
            "再重新跑；把不匹配的库算成 0 分是假数字。"
        )
    if bench.get("disclaimer"):
        lines.append("")
        lines.append(f"> 说明：{bench['disclaimer']}")
    lines.append("")
    return "\n".join(lines)
