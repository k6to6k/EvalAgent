# B 侧本地联调编号与跨库/跨接口字段对应核对表

> **用途**：响应 2026-12-26 数据集组/数据库组关于「现有本地联调编号需进一步核对字段对应关系」的反馈，向探针指标组、报告组、数据集组与前端组明确 B 侧全链路 5 层（`8901 Provider` ↔ `report_store.db` ↔ `shared_v13_company.sqlite3` ↔ `formal.sqlite` ↔ `8122 API`）中各编号字段的准确定义、落库位置与脱敏实测样例。  
> **口径说明**：本文档仅做脱敏字段映射核对，不包含任何密码、令牌、内网私钥或未脱敏原始题面；正式运行编号与报告中心跨入口访问授权仍待探针指标组与报告组统一提供。

---

## 一、核心编号跨层对应总表

| 业务概念 | `8901` Provider HTTP | `report_store.db`（方案 A 文件 1） | `shared_v13_company.sqlite3`（方案 A 文件 2） | `formal.sqlite`（方案 A 文件 3） | `8122` 管理端 API 字段 | 核对要点（防混用） |
|---|---|---|---|---|---|---|
| **批次主标识（核心串联键）** | `task_detail.metric_run_id` / `batch_id` | `eval_batches.batch_id` & `eval_batch_runs.batch_id` | `run.run_code`（同步器以 `batch_id` 作为 `run_code` 写入） | `measurement_ledger.batch_id` / 复测绑定 `batch_id` | `/measurements`：`batch_id`；`/environment`：`shared_runs[].run_code` | **重点注意**：`shared_v13.run.run_code` 存的是 32 位十六进制 `batch_id`，而非 `RUN-YYYYMMDD-NNNN` |
| **评测运行编号** | `runs/{run_id}.json` 文件名 / `run_id` | `eval_batch_runs.run_id` | —（留存于 `run_metric.caliber_json` 溯源或 RUN JSON） | `run.run_code`（历史 R5 治理库）/ `measurement_ledger.source_run_id` | `/measurements`：`run_id`；`/runs/{run_id}`：`run_id` | 本地 `8901` 落盘的 `RUN-20261226-9102` 为联调生成号；正式报告中心编号需与报告组对齐 |
| **Provider 异步任务号** | `POST /tasks/create` 返回 `task_id`（`PROV-...`） | `eval_batches.payload.results[].provenance.provider_task_id` | `run_metric.caliber_json` 透传 | `provider_response.json` | `/measurements/{id}` 溯源明细 | 仅用于向 `8901` 轮询任务详情与 5 参数回读指标详情 |
| **Provider 诊断上下文号** | `POST /tasks/create` 必填入参 `diagnostic_id` | **`eval_batches.payload.diagnostic_id = null`**（原值保底写入 `provenance.provider_diagnostic_id`） | 同左 | `provider_response.json` | 不作为正式批次主标识 | 正式 `eval_batches` 必须保持顶层 `diagnostic_id = null` 才能被 `report_store` 正式同步器识别 |
| **B 侧测量账本号** | —（B 侧本地生成） | — | — | `measurement_ledger.measurement_id`（`MEAS-...`） | `POST /measurements` 返回 `measurement_id` | 配合 `Idempotency-Key` / `X-Idempotency-Key` 保证重试零重复派发 |
| **报告中心报告号** | — | — | — | `report.report_code`（如历史 `R5-RUN-20261222-0004`） | `GET /reports/{report_id}` & `/reports/{report_id}/evidence/{evidence_id}` | 历史 R5 为开发回归样例；公司库正式报告号待报告组提供锚点 |
| **进化循环 / 提案 / 归档号** | — | — | — | `evolution_loop.loop_code`、`change_request.chg_code`、`evolution_archive` | `/evolution/loops`、`proposal_ref`、`archive_ref` | `falsified` 归档行 `gain_pp = null`、`gain_unit = null`，`summary` 为全局聚合（不受筛选影响） |
| **证据条目号** | `metric_detail.evidence_refs[]` | `eval_evidence.evidence_id` & `payload.evidence[].evidence_id` | `evidence.evidence_code`（每批 119 题 + 汇总 = 120 条） | `handoff_evidence.evidence_code` | `/reports/{id}/evidence/{eid}` | `agent_shared_input.py` 读取 `payload.evidence` 列表并按 `evidence_id` 去重入库 |

---

## 二、已核验脱敏联调样例对照（3 组实据）

| 场景 | `run_id` | `batch_id`（= `shared_v13.run.run_code`） | `provider_task_id` | `diagnostic_id`（`eval_batches` 顶层 / `provenance`） | `dataset_version` / `corpus_fingerprint` | 样本量与状态口径 |
|---|---|---|---|---|---|---|
| **1. 公司库基线（`fresh` / `v5`）** | `RUN-20261224-0001` | `11dadfa2a1324bb387b3d7be9dad9dea` | `PROV-fb7aef51dfa945d589419827e266df7c` | `null` / `fresh-smoke-20261224` | `7096430d542668be` / `e4e06c870a061b1c` | `n=119 < 200`，`status=observation`，`status_light=trend`，不出灯 |
| **2. 12/26 `8122 → 8901` 实测新批次** | `RUN-20261226-9102` | `a24fab66513643f492399a288cbc7ca2` | 见单次脱敏交付 JSON | `null` / 见 `provider_diagnostic_id` | `7096430d542668be` / `e4e06c870a061b1c` | `n=119 < 200`，`status=observation`，`closeout_eligible=false`，`status_light=trend` |
| **3. 历史 R5 前端联调回归（非公司库基线）** | `RUN-20261222-0004-BASELINE` | 历史 HNU 归档批次 | — | — | 旧合成数据（`deprecated`） | 仅用于前端 `8122` R5 跨报告证据隔离与软删 `404` 回归验证 |

---

## 三、待探针指标组与报告组最终核对的 3 个字段问题

1. **正式 `run_code` 命名口径**：报告中心跨入口反查时，主查询键是以 32 位 `batch_id`（当前 `shared_v13.run.run_code`）为准，还是以 `RUN-YYYYMMDD-NNNN`（`eval_batch_runs.run_id`）为准？若两者并存，建议报告中心同时索引 `batch_id` 与 `run_id`。
2. **`falsified` 归档与 `summary` 展示口径**：B 侧 `/api/v1/evolution/archive` 已保持 `falsified` 行 `gain_pp = null` / `gain_unit = null` 且增量返回 `gain_empty_reason`、`gain_note`、`summary.scope = "global_unfiltered"`、`summary.scope_note`，并在 `web/evolution.html` 页面显式标识；请报告组确认甲方前端是否直接复用上述说明字段。
3. **公司库正式报告锚点与访问授权**：待正式批次落入报告中心后，请同步对应 `report_id` / `run_code` 及只读反查入口，B 侧即可补齐跨入口同单反查联调。
