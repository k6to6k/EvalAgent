# 四期语料增长趋势 · A 侧消费字段说明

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
