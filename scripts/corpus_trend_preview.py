"""P0-13 real four-period corpus-growth preview (read-only; isolated validation copy).

Reads the *real* tool shared DB and simulation manifest.  Because the original
rows do not yet carry the optional ``comparison_series`` declaration, this
script copies the DB into the output directory and adds ONLY that declaration
(a clearly-labelled local validation supplement; original DB is never written).
It then builds:

* machine-readable real trend JSON (``openkb.corpus_growth_trend.v1``);
* a Markdown four-period report + strict no-declaration comparison;
* a standalone, real-data HTML preview (no CDN, no external JS/CSS);
* A-side field contract.

The preview is candidate-only: ``review_pending=true`` and no Incident is
created/persisted; no planner/attribution/execution/LLM/Probe call is made.
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.evolve import corpus_trend as ct  # noqa: E402

METRIC_ORDER = ("recall_in_domain", "recall_cross_domain", "recall_multi_hop")
STATE_LABELS = {
    "candidate_matched": "候选规则命中（仅预览）",
    "incomparable": "不可比",
    "not_matched": "可比未命中",
    "window_insufficient": "窗口不足",
    "insufficient_sample": "样本不足",
    "result_not_ready": "结果未就绪",
    "missing": "缺期/缺测",
    "rule_config_error": "规则配置错误",
}
SHORT_STATE = {
    "candidate_matched": "候选命中",
    "incomparable": "不可比",
    "not_matched": "未命中",
    "window_insufficient": "窗口不足",
    "insufficient_sample": "样本不足",
    "result_not_ready": "未就绪",
    "missing": "缺期",
    "rule_config_error": "规则错误",
}


def _metric_index(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("metric_id")): item
        for item in ((report.get("current") or {}).get("metrics") or [])
        if isinstance(item, Mapping)
    }


def _window_metric(window: Mapping[str, Any], metric_id: str) -> dict[str, Any] | None:
    for item in window.get("metrics") or []:
        if isinstance(item, Mapping) and item.get("metric_id") == metric_id:
            return dict(item)
    return None


def _full_series(report: Mapping[str, Any], metric_id: str) -> list[dict[str, Any]]:
    """Return all four real stage points (one per incremental window)."""
    out: list[dict[str, Any]] = []
    for window in report.get("windows") or []:
        entry = _window_metric(window, metric_id)
        if not entry:
            continue
        current = entry.get("current") or {}
        stages = window.get("stages") or []
        if not current:
            continue
        out.append({
            "stage": current.get("stage", stages[-1] if stages else None),
            "week": current.get("week"),
            "doc_count": current.get("doc_count"),
            "batch_id": current.get("batch_id"),
            "corpus_version": current.get("corpus_fingerprint"),
            "value_display": entry.get("current", {}).get("value_display"),
            "sample_size": current.get("sample_size"),
            "ci_display": (current.get("ci") or {}).get("display"),
            "target": current.get("target"),
            "delta_prev_pp_display": entry.get("delta_prev_pp_display"),
            "delta_first_pp_display": entry.get("delta_first_pp_display"),
            "state": entry.get("state"),
            "state_label": STATE_LABELS.get(str(entry.get("state")), entry.get("state_label")),
            "reason": entry.get("reason"),
            "candidate_rule_hit": bool(entry.get("candidate_rule_hit")),
            "window_count": window.get("index"),
        })
    return out


def _markdown(report: Mapping[str, Any], strict: Mapping[str, Any] | None, prep: Mapping[str, Any] | None) -> str:
    src = report.get("source") or {}
    decl = report.get("declaration") or {}
    growth = report.get("growth") or {}
    lines: list[str] = []
    lines += [
        "# 四期语料增长趋势报告（真实数据预览）",
        "",
        "> **仅候选规则预览**：`review_pending=true`；未创建/未落库 Incident，未启动规划、归因、执行、LLM 或 Probe；`write_operations=0`。",
        "> 本报告的数字全部来自真实工具包共享库；`comparison_series` 为**本地验证补充声明**（隔离副本），不是评测侧正式写入。",
        "",
        f"- schema：`{report.get('schema')}`",
        f"- 生成时间：`{report.get('generated_at')}`",
        f"- 来源共享库 SHA256：`{src.get('shared_db_sha256')}`（读取前后未变：{src.get('shared_db_unchanged')}）",
        f"- manifest SHA256：`{src.get('manifest_sha256')}`；规则 SHA256：`{src.get('rules_sha256')}`",
        f"- 受控序列：`{growth.get('series_id')}` / policy=`{growth.get('policy')}` / axis=`{growth.get('corpus_axis')}`",
        f"- 声明来源：`{decl.get('origin')}`（本地验证补充={decl.get('local_validation_supplement')}）",
        "",
    ]
    if prep:
        lines += [
            "## 隔离副本声明差异",
            "",
            f"- 源库未修改：源读取前后 SHA256 相同；副本：`{prep.get('dest_sha256')}`。",
            f"- 为四期主批次补写 `comparison_series`：{prep.get('rows_changed')} 行；仅新增该字段，去掉该字段后各行原始 caliber 摘要一致。",
            "",
        ]
    lines += [
        "## 四期主轴（真实 manifest 核对）",
        "",
        "| 期 | 模拟周 | 文档量 | 主批次 | 真实语料版本 | 题卷版本 | 实际评测时间（UTC） |",
        "|---:|---|---:|---|---|---|---|",
    ]
    for stage in report.get("stages") or []:
        lines.append(
            f"| {stage.get('stage')} | {stage.get('simulated_week')} | {stage.get('doc_count')} | "
            f"`{stage.get('batch_id')}` | `{stage.get('corpus_version')}` | "
            f"{','.join(stage.get('dataset_versions') or [])} | {stage.get('actual_eval_started_at')} → {stage.get('actual_eval_finished_at')} |"
        )
    lines += ["", "## 四期真实值与逐期变化（全四期；百分点 = 原始比率差×100 后舍入）", ""]
    for metric_id in METRIC_ORDER:
        metric = _metric_index(report).get(metric_id)
        if not metric:
            continue
        series = _full_series(report, metric_id)
        lines += [
            f"### {metric_id}（{metric.get('label')}）",
            "",
            f"- 当前状态：**{STATE_LABELS.get(str(metric.get('state')), metric.get('state'))}**；候选命中={bool(metric.get('candidate_rule_hit'))}；仅预览={bool(metric.get('preview_only'))}",
            f"- 判定理由：{metric.get('reason')}",
            "",
            "| 期 | 文档量 | 原始值 | 环比(pp) | 相对首期(pp) | 样本量 | 95% CI | 目标线 | 批次 | 状态 |",
            "|---:|---:|---:|---:|---:|---:|---|---|---|---|",
        ]
        for point in series:
            target = point.get("target") or {}
            target_text = f"{target.get('relation','')}{target.get('value')}"
            lines.append(
                f"| {point.get('stage')} | {point.get('doc_count')} | {point.get('value_display')} | "
                f"{point.get('delta_prev_pp_display') or '—'} | {point.get('delta_first_pp_display') or '—'} | "
                f"{point.get('sample_size')} | {point.get('ci_display') or '—'} | {target_text} | "
                f"`{str(point.get('batch_id') or '')[:12]}…` | {STATE_LABELS.get(str(point.get('state')), point.get('state'))} |"
            )
        rw = metric.get("rule_window") or {}
        lines += ["", f"规则窗口：所需 {rw.get('required_periods')} 期；实际 {rw.get('available_periods')} 期；覆盖期次 {rw.get('stages')}；候选命中={bool(metric.get('candidate_rule_hit'))}。", ""]
    lines += [
        "## 逐期追加窗口（1→4 期）",
        "",
        "| 输入期数 | 锚点批次 | 同域 | 跨域 | 多跳 |",
        "|---:|---|---|---|---|",
    ]
    metric_index = _metric_index(report)
    for window in report.get("windows") or []:
        cells = []
        for metric_id in METRIC_ORDER:
            entry = _window_metric(window, metric_id)
            cells.append(SHORT_STATE.get(str(entry.get("state")), str(entry.get("state"))) if entry else "—")
        lines.append(f"| {window.get('index')} | `{str(window.get('anchor'))[:12]}…` | " + " | ".join(cells) + " |")
    lines += [
        "",
        "说明：同域/多跳候选规则窗口为最近 3 期（R5-RETRIEVAL），跨域为 4 期（R5-CROSS）；窗口不足与不可比均不会命中。",
        "",
        "## 严格比较反例（未声明 comparison_series 的原始库）",
        "",
    ]
    if strict:
        rows = []
        for metric_id in METRIC_ORDER:
            m = _metric_index(strict).get(metric_id) or {}
            rows.append(f"| {metric_id} | {STATE_LABELS.get(str(m.get('state')), m.get('state'))} | {m.get('reason')} |")
        lines += [
            "对原始共享库按旧逻辑读取（无声明）时，三个指标均保持严格语料指纹比较并被拒绝跨语料比较，证明默认行为未被放宽：",
            "",
            "| 指标 | 原始库状态 | 理由 |",
            "|---|---|---|",
            *rows,
            "",
        ]
    lines += [
        "## 证据与语义边界",
        "",
        "- 原始证据定位：`periods[].evidence.index_key` → `evidence_index[key].evidence_refs`；`raw_locator` 给出数据库/表/行。",
        "- `growth.controlled_corpus_drift=true` 仅表示允许跨语料版本观察同题卷指标；**不得自动归因为检索能力退化**，语料增长应作为候选因素。",
        "- 模拟周仅用于实验序列；不是正式收益证伪周期或 8110 新测量。",
        "- 未修改任何全局规则/阈值/正式门槛；候选命中不自动建单、不自动归因、不自动执行。",
        "",
        "## A 侧消费字段",
        "",
        "完整字段说明见 `corpus_growth_trend_contract.md`。最小读取路径：`current.metrics[]`（当前值/上一期/首期/差值/rule_window/state/reason）、`windows[]`（1..N 期逐期窗口）、`state_matrix`/`window_matrix`（状态矩阵）、`growth`（语料增长标识）、`stages[]`（文档量/批次/版本/时间）。",
        "",
    ]
    return "\n".join(lines).rstrip() + "\n"


def _contract() -> str:
    return """# 四期语料增长趋势 · A 侧消费字段说明

schema: `openkb.corpus_growth_trend.v1`（只读、仅预览）。B 侧独立预览入口：JSON 报告 + Markdown 报告 + `web/corpus_trend.html`；查询由 `scripts/corpus_trend_preview.py` 或 `openkb_eval.evolve.corpus_trend.build_trend_report()` 提供。

## 1. 顶层字段

| 字段 | 含义 |
|---|---|
| `schema` / `generated_at` | 报告 schema 与生成时间（UTC） |
| `read_only`, `preview_only`, `review_pending` | 恒为 true；候选规则未审批 |
| `incident_created`, `incident_persisted`, `planning_started`, `attribution_started`, `execution_started` | 恒为 false；不触发后续阶段 |
| `llm_calls`, `write_operations` | 恒为 0 |
| `source` | 输入共享库/manifest/规则 SHA256，`shared_db_unchanged`；`declaration_origin`、`local_validation_supplement` |
| `declaration` | `comparison_series` 的来源说明；本地验证补充必须显示为本地验证 |
| `manifest` / `manifest_check` | 四期批次/题卷/文档量/语料版本/模拟周/实际评测时间核对结果 |
| `stages[]` | 四期主轴：`stage`, `batch_id`, `run_id`, `doc_count`, `chunk_count`, `corpus_version`, `dataset_versions`, `simulated_week`, `actual_eval_started_at`, `actual_eval_finished_at` |
| `current.metrics[]` | 当前（第4期）三指标结果：`metric_id`, `label`, `state`, `state_label`, `reason`, `candidate_rule_hit`, `preview_only`, `current`, `previous`, `first`, `delta_prev_pp*`, `delta_first_pp*`, `rule_window`, `rule_results`, `comparability` |
| `windows[]` | 逐期追加 1..4 期：`index`, `anchor`, `anchors`, `stages`, `metrics[]`, `perception_outcome`, `preview_outcome`, `incident_*` 等；每项 `metrics[]` 的 `current` 为该期真实值 |
| `state_matrix` | `metric_id -> stage(1..4) -> state`（窗口不足/不可比/未命中/候选命中等） |
| `window_matrix` | 每个输入期数对应的指标状态矩阵 |
| `evidence_index` | `index_key` → `evidence_refs`, `raw_locator`；`periods[].evidence.index_key` 指向这里 |
| `other_metrics` | 仅严格对照的指标（ndcg、recall_summary 等），不进入结论 |
| `growth` | `controlled_corpus_drift`, `series_id`, `policy`, `corpus_axis`, `doc_counts`, `declared_metric_ids`, `controlled_metrics` |
| `disclaimers`, `state_legend`, `trend_legend`, `rounding_policy` | 语义边界/状态字典/舍入规则 |

## 2. 单个指标（`current.metrics[]`）关键字段

- `current` / `previous` / `first`：`stage`, `doc_count`, `week`, `value`, `value_display`, `sample_size`, `ci`（`lower/upper/display`）, `target`, `corpus_fingerprint`, `dataset_version`, `comparison_key_kind`。`first` 是当前规则窗口的首期（同域/多跳=第2期，跨域=第1期）；全四期数值请读 `windows[]`。
- `delta_prev_pp` / `delta_prev_pp_display`：当前相对窗口上一期的百分点差；`delta_first_pp*` 相对窗口首期；`*_unrounded` 为原始值，展示值按 HALF_UP 保留 2 位。
- `rule_window`：`required_periods`, `available_periods`, `complete`, `stages`, `weeks`, `batch_ids`, `periods[]`, `first/previous/current`, `delta_*`, `trend`。
- `rule_results[]`：`rule_id`, `rule_version`, `status`, `matched`, `candidate_only`, `reason`；仅 `preview=True`。
- `state`：`window_insufficient` / `incomparable` / `not_matched` / `candidate_matched` / ...；只有 `candidate_matched` 表示候选规则命中。
- `comparability`：比较键类型（`series` 或 `strict`）、比较问题、每期原始语料指纹仍在 `current/periods`。

## 3. 逐期窗口

- 同域、多跳：R5-RETRIEVAL（最近 3 期，累计下降 >0pp）。
- 跨域：R5-CROSS（最近 4 期，累计下降 ≥10pp）。
- 1、2 期窗口不足；3 期时跨域仍窗口不足；4 期三指标均进入候选求值。
- 候选命中不改变 `review_pending`；不落 Incident，不自动建单/归因/执行。

## 4. 可比性边界

- **评测侧 2026-12-23 范围限制（N3）**：只有 `recall_in_domain`、`recall_cross_domain`、`recall_multi_hop` 三项允许跨语料版本比较。实际授权 = 上游声明 `metric_ids` ∩ 本地固定允许范围；上游即使写入 `ndcg` 等指标，非三项仍按原始语料指纹严格比较。
- wire `comparison_series` 保持 5 字段；报告只读视图附 `local_allowed_metric_ids/effective_metric_ids/out_of_scope_metric_ids`；`growth.declared_metric_ids` 仅列生效三项。
- 只有 `comparison_series` 声明完整一致、指标在 `metric_ids` 白名单、且各期原始 `fingerprints.corpus` 存在时，才允许语料版本沿 `snapshot_version` 轴变化；其余 target/adapter/track/dataset/题卷版本/指标版本/单位/目标线等继续严格校验。
- 缺声明、混序列、未知 policy、缺原始指纹 → 严格比较并拒绝；`state=incomparable`。
- 原始报告库/工具共享库不被修改；`comparison_series` 当前仅存在于本地隔离验证副本，需评测侧正式写入后才可用于正式联调。

## 5. 数据来源与重跑

```powershell
python -B scripts/corpus_trend_preview.py ^
  --source-db "$env:OPENKB_EVAL_MAIN_ROOT/eval/agent_input/shared_v13.sqlite3" ^
  --manifest "$env:OPENKB_EVAL_MAIN_ROOT/eval/agent_input/simulation_manifest.json" ^
  --rules config/rules/retrieval_weekly_review.yaml ^
  --out-dir <runtime>/trend --json-out docs/corpus_growth_trend_report.json ^
  --markdown-out docs/corpus_growth_trend_report.md --html-out web/corpus_trend.html
```
"""


def _svg_chart(metric_id: str, series: Sequence[Mapping[str, Any]]) -> str:
    width, height = 560, 220
    left, right, top, bottom = 48, 18, 18, 34
    plot_w, plot_h = width - left - right, height - top - bottom
    points = []
    for i, item in enumerate(series[:4]):
        try:
            value = float(item.get("value_display"))
        except (TypeError, ValueError):
            value = 0.0
        x = left + (plot_w * i / 3)
        y = top + plot_h * (1 - min(max(value, 0.0), 1.0))
        points.append((x, y, value, item))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _v, _i in points)
    grid = []
    for gy in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = top + plot_h * (1 - gy)
        grid.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        grid.append(f'<text x="{left-8}" y="{y+4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{gy:.2f}</text>')
    labels = []
    for x, _y, _v, item in points:
        week = html.escape(str(item.get("week") or ""))
        doc = html.escape(str(item.get("doc_count") or ""))
        labels.append(f'<text x="{x:.1f}" y="{height-12}" text-anchor="middle" font-size="11" fill="#374151">{week}</text>')
        labels.append(f'<text x="{x:.1f}" y="{height-1}" text-anchor="middle" font-size="10" fill="#6b7280">{doc} 篇</text>')
    dots = []
    for x, y, value, item in points:
        state = str(item.get("state") or "")
        color = "#b45309" if state == "candidate_matched" else "#2563eb"
        dots.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" stroke="#fff" stroke-width="2"/>')
        dots.append(f'<text x="{x:.1f}" y="{y-11:.1f}" text-anchor="middle" font-size="12" font-weight="700" fill="#111827">{value:.4f}</text>')
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(metric_id)} 四期趋势" class="chart">'
        + "".join(grid)
        + f'<polyline points="{poly}" fill="none" stroke="#2563eb" stroke-width="2.5" stroke-linejoin="round"/>'
        + "".join(dots) + "".join(labels) + "</svg>"
    )


def _html(report: Mapping[str, Any], strict: Mapping[str, Any] | None) -> str:
    src = report.get("source") or {}
    growth = report.get("growth") or {}
    esc = html.escape
    cards: list[str] = []
    metric_index = _metric_index(report)
    for metric_id in METRIC_ORDER:
        metric = metric_index.get(metric_id)
        if not metric:
            continue
        series = _full_series(report, metric_id)
        rw = metric.get("rule_window") or {}
        state = str(metric.get("state") or "")
        badge = "hit" if state == "candidate_matched" else ("bad" if state == "incomparable" else "wait")
        rows = []
        for item in series:
            rows.append(
                "<tr>"
                f"<td>{esc(str(item.get('stage')))}</td><td>{esc(str(item.get('doc_count')))} 篇</td>"
                f"<td class='num'>{esc(str(item.get('value_display')))}</td>"
                f"<td class='num'>{esc(str(item.get('delta_prev_pp_display') or '—'))}</td>"
                f"<td class='num'>{esc(str(item.get('delta_first_pp_display') or '—'))}</td>"
                f"<td class='num'>{esc(str(item.get('sample_size')))}</td>"
                f"<td>{esc(str(item.get('ci_display') or '—'))}</td>"
                f"<td><code>{esc(str(item.get('batch_id') or ''))}</code></td>"
                f"<td>{esc(str(item.get('corpus_version') or ''))}</td>"
                f"<td><span class='state {esc(str(item.get('state')))}'>{esc(str(STATE_LABELS.get(str(item.get('state')), item.get('state'))))}</span></td>"
                "</tr>"
            )
        cards.append(
            f'<section class="card" id="{esc(metric_id)}">'
            f'<div class="card-head"><div><h2>{esc(metric_id)}</h2><p class="muted">{esc(str(metric.get("label") or ""))} · 所需窗口 {esc(str(rw.get("required_periods")))} 期 · 当前窗口 {esc(str(rw.get("available_periods")))} 期</p></div>'
            f'<div class="badges"><span class="state {esc(state)}">{esc(str(STATE_LABELS.get(state, state)))}</span><span class="badge">review_pending</span></div></div>'
            f'<div class="chart-wrap">{_svg_chart(metric_id, series)}</div>'
            f'<p class="reason"><strong>判定：</strong>{esc(str(metric.get("reason") or ""))}</p>'
            f'<div class="table-wrap"><table><thead><tr><th>期</th><th>文档量</th><th>原始值</th><th>环比 pp</th><th>相对首期 pp</th><th>n</th><th>95% CI</th><th>批次</th><th>语料版本</th><th>状态</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            "</section>"
        )
    state_rows = []
    metric_index = _metric_index(report)
    for metric_id in METRIC_ORDER:
        if metric_id not in metric_index:
            continue
        cells = []
        for stage in (1, 2, 3, 4):
            st = ((report.get("state_matrix") or {}).get(metric_id) or {}).get(str(stage), "")
            cells.append(f'<td><span class="state {esc(str(st))}">{esc(str(SHORT_STATE.get(str(st), st)))}</span></td>')
        state_rows.append(f"<tr><td><code>{esc(metric_id)}</code></td>{''.join(cells)}</tr>")
    strict_html = ""
    if strict:
        rows = []
        for metric_id in METRIC_ORDER:
            m = _metric_index(strict).get(metric_id) or {}
            rows.append(f"<tr><td><code>{esc(metric_id)}</code></td><td><span class='state {esc(str(m.get('state')))}'>{esc(str(STATE_LABELS.get(str(m.get('state')), m.get('state'))))}</span></td><td>{esc(str(m.get('reason') or ''))}</td></tr>")
        strict_html = (
            '<section class="card"><h2>严格比较反例（原始无声明共享库）</h2>'
            '<p class="muted">未修改原库；不声明受控序列时，旧逻辑按原始语料指纹严格比较并拒绝跨语料比较。</p>'
            '<div class="table-wrap"><table><thead><tr><th>指标</th><th>状态</th><th>理由</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></div></section>"
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>四期语料增长趋势 · 真实数据预览</title>
<style>
:root{{color-scheme:light}}*{{box-sizing:border-box}}body{{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;background:#f3f4f6;color:#111827}}
header{{background:linear-gradient(135deg,#0f172a,#1e3a8a);color:#fff;padding:28px 32px}}header h1{{margin:0 0 8px;font-size:24px}}header p{{margin:4px 0;color:#cbd5e1;font-size:13px}}
main{{max-width:1240px;margin:0 auto;padding:24px}}.notice{{background:#fff7ed;border:1px solid #fdba74;color:#7c2d12;padding:12px 16px;border-radius:10px;margin-bottom:16px;font-size:13px;line-height:1.6}}
.meta{{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 18px}}.pill{{background:#fff;border:1px solid #e5e7eb;border-radius:999px;padding:6px 10px;font-size:12px;color:#374151}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:18px 20px;margin:0 0 18px;box-shadow:0 1px 2px rgba(0,0,0,.04)}}.card h2{{margin:0 0 4px;font-size:18px}}.card-head{{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}}.muted{{color:#6b7280;font-size:12px;margin:4px 0}}
.badges{{display:flex;gap:6px;flex-wrap:wrap}}.badge,.state{{display:inline-block;border-radius:999px;padding:3px 8px;font-size:11px;font-weight:600;white-space:nowrap}}.badge{{background:#eef2ff;color:#3730a3}}
.state.candidate_matched{{background:#fef3c7;color:#92400e}}.state.window_insufficient{{background:#e0f2fe;color:#075985}}.state.incomparable{{background:#fee2e2;color:#991b1b}}.state.not_matched{{background:#dcfce7;color:#166534}}.state{{background:#f3f4f6;color:#374151}}
.chart-wrap{{margin:8px 0 2px}}.chart{{width:100%;height:auto;display:block}}.reason{{font-size:13px;color:#374151;background:#f9fafb;border-left:3px solid #93c5fd;padding:8px 10px;border-radius:4px}}
.table-wrap{{overflow:auto;margin-top:8px}}table{{border-collapse:collapse;width:100%;font-size:12px}}th,td{{border-bottom:1px solid #e5e7eb;padding:7px 8px;text-align:left;vertical-align:top}}th{{color:#4b5563;font-weight:600;background:#f9fafb}}td.num{{font-variant-numeric:tabular-nums;text-align:right}}code{{font-size:11px;word-break:break-all}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}}footer{{color:#6b7280;font-size:12px;padding:8px 0 32px;line-height:1.7}}
</style></head><body>
<header><h1>四期语料增长趋势 · 真实数据预览</h1><p>FastGPT · fg_whitebox · PUBLIC · LOCAL-2026-EXPANDED（ed723a175597a21a） · 500 → 900 → 1300 → 1613 篇</p><p>B 侧独立预览 · schema {esc(str(report.get('schema')))} · 生成 {esc(str(report.get('generated_at')))}</p></header>
<main>
<div class="notice"><strong>仅候选规则预览：</strong>review_pending=true；不自动建单、不自动归因、不自动执行。Incident 未创建/未落库；LLM 调用与写操作均为 0。<br><strong>声明来源：</strong>{esc(str(growth.get('series_id')))} 的 comparison_series 为本地隔离副本的验证补充声明，不是评测侧正式写入；原始共享库未修改（SHA256 {esc(str((src.get('shared_db_sha256') or '')[:16]))}…）。模拟周不是正式收益证伪周期。</div>
<div class="meta"><span class="pill">来源库未修改：{esc(str(src.get('shared_db_unchanged')))}</span><span class="pill">策略：{esc(str(growth.get('policy')))} / v{esc(str(growth.get('version')))}</span><span class="pill">轴：{esc(str(growth.get('corpus_axis')))}</span><span class="pill">文档量：{esc(str((growth.get('doc_counts') or [])))}</span><span class="pill">manifest 核对：{esc(str((report.get('manifest_check') or {}).get('ok')))}</span></div>
{''.join(cards)}
<section class="card"><h2>逐期追加状态矩阵（1 → 4 期输入）</h2><p class="muted">同域/多跳：最近 3 期；跨域：4 期。窗口不足与不可比不命中。</p><div class="table-wrap"><table><thead><tr><th>指标</th><th>第1期</th><th>第1–2期</th><th>第1–3期</th><th>第1–4期</th></tr></thead><tbody>{''.join(state_rows)}</tbody></table></div></section>
{strict_html}
<section class="card"><h2>语义边界与证据</h2><p class="muted">controlled_corpus_drift 仅允许跨语料版本观察同题卷指标；指标下降不能自动归因为检索能力退化，语料增长应作为候选因素。完整原始证据：报告 JSON 的 <code>periods[].evidence.index_key → evidence_index</code>；A 侧字段见 <code>docs/corpus_growth_trend_contract.md</code>。</p></section>
<footer>只读预览由 <code>scripts/corpus_trend_preview.py</code> 从真实共享库、simulation_manifest.json 与候选规则生成；未改全局规则/阈值/门槛。本页仅展示真实四期数据与候选预览，不构成正式收益结论。</footer>
</main></body></html>"""


def _write(path: str | Path | None, text: str) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _sanitize_machine_paths(value: Any) -> Any:
    """Replace local absolute workspace prefixes in generated public docs.

    Runtime evidence keeps real paths; repository docs should be portable and
    not disclose a developer's local directory layout.  Hashes/versions are
    untouched.
    """
    # Derive the roots instead of publishing one machine's absolute layout.
    # Candidate repo lives at <workspace-parent>/<candidate>; the materials
    # root R is a sibling of the candidate repo.
    candidate_root = Path(__file__).resolve().parents[1]
    keyan_root = candidate_root.parent
    workspace_root = keyan_root / "openkb-eval_src"
    tool_root = workspace_root / "openkb-eval-main" / "openkb-eval-main"
    pairs: list[tuple[str, str]] = [(str(tool_root), "<tool>")]
    for runtime in sorted(workspace_root.glob("_b_*")):
        if runtime.is_dir():
            pairs.append((str(runtime), "<runtime>"))
    pairs.extend([
        (str(candidate_root), "<candidate>"),
        (str(workspace_root), "<workspace>"),
        (str(keyan_root), "<workspace>"),
        (candidate_root.as_posix(), "<candidate>"),
        (workspace_root.as_posix(), "<workspace>"),
        (keyan_root.as_posix(), "<workspace>"),
    ])
    replacements = tuple(pairs)
    if isinstance(value, str):
        out = value
        for old, new in replacements:
            out = out.replace(old, new)
        return out
    if isinstance(value, list):
        return [_sanitize_machine_paths(item) for item in value]
    if isinstance(value, dict):
        return {key: _sanitize_machine_paths(item) for key, item in value.items()}
    return value


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="P0-13 real four-period corpus-growth trend preview")
    ap.add_argument("--source-db", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--rules", default=str(ROOT / "config" / "rules" / "retrieval_weekly_review.yaml"))
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--anchors", nargs="*", default=None)
    ap.add_argument("--no-validation-copy", action="store_true", help="read existing comparison_series directly (future official data)")
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--markdown-out", default=None)
    ap.add_argument("--html-out", default=None)
    ap.add_argument("--contract-out", default=None)
    ap.add_argument("--sanitize-machine-paths", action="store_true",
                    help="replace local workspace prefixes with placeholders in generated docs (runtime evidence untouched)")
    args = ap.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = ct.load_manifest(args.manifest)
    anchors = list(args.anchors) if args.anchors else ct.resolve_anchors(manifest)
    prep: dict[str, Any] | None = None
    working_db = Path(args.source_db).resolve()
    if not args.no_validation_copy:
        validation_db = out_dir / "shared_v13.validation.sqlite3"
        prep = ct.prepare_validation_copy(
            working_db, validation_db, anchors=anchors, overwrite=True,
        )
        working_db = validation_db
        _write(out_dir / "validation_copy.json", json.dumps(prep, ensure_ascii=False, indent=2) + "\n")
    report = ct.build_trend_report(
        working_db, args.manifest, rules_path=args.rules, anchors=anchors,
        declaration_origin="local_validation_supplement" if prep else "existing_declarations",
    )
    strict = None
    if prep:
        strict = ct.build_trend_report(
            args.source_db, args.manifest, rules_path=args.rules, anchors=anchors,
            declaration_origin="original_no_declaration",
        )
    if args.sanitize_machine_paths:
        report = _sanitize_machine_paths(report)
        strict = _sanitize_machine_paths(strict)
    json_out = Path(args.json_out) if args.json_out else out_dir / "corpus_growth_trend_report.json"
    md_out = Path(args.markdown_out) if args.markdown_out else out_dir / "corpus_growth_trend_report.md"
    html_out = Path(args.html_out) if args.html_out else out_dir / "corpus_trend.html"
    contract_out = Path(args.contract_out) if args.contract_out else out_dir / "corpus_growth_trend_contract.md"
    _write(json_out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if strict:
        _write(out_dir / "strict_no_series_report.json", json.dumps(strict, ensure_ascii=False, indent=2) + "\n")
    _write(md_out, _markdown(report, strict, prep))
    _write(html_out, _html(report, strict))
    _write(contract_out, _contract())
    summary = {
        "report_json": str(json_out), "markdown": str(md_out), "html": str(html_out),
        "validation_copy": str(out_dir / "shared_v13.validation.sqlite3") if prep else None,
        "source_unchanged": (report.get("source") or {}).get("shared_db_unchanged"),
        "states": {m.get("metric_id"): m.get("state") for m in (report.get("current") or {}).get("metrics", [])},
        "strict_states": {
            m.get("metric_id"): m.get("state") for m in ((strict or {}).get("current") or {}).get("metrics", [])
        },
        "review_pending": report.get("review_pending"),
        "incident_created": report.get("incident_created"),
        "incident_persisted": report.get("incident_persisted"),
        "write_operations": report.get("write_operations"),
        "growth": report.get("growth"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
