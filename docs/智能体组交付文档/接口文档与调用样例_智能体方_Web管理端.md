# OpenKB-Eval Web 管理端 · 智能体方接口文档与调用样例

> 负责人：邝雯娜（智能体组）｜整理日期：2026-12-16
> 依据：《OpenKB-Eval_Web管理端接口设计说明书 v1.0》（`agent/docs/OpenKB-Eval_Web管理端接口设计说明书.md`）
> 源码实现：`agent/src/openkb_eval/evolve/management/{http.py, service.py, common.py, changes.py, proposals.py, reports.py, assistant.py}`
> 说明：本文只覆盖 **Web 管理端中「智能体方」负责的接口**（进化中心 / 变更单 / 异常事件归因 / 报告摘要与证据 / 评测助手 / 评测运行），不包含适配器、数据集、语料、指标水位、15 个指标详情页等**其他组**的接口。

---

## 0. 快速索引

| 分组 | 文档编号 | 端点 | 状态 |
|---|---|---|---|
| 异常事件归因 | #61–63 | `/events`、`/events/{id}`、`/events/{id}/ack` | ✅ 已实现 |
| 进化中心 | #64–67 | `/evolution/loops`、`/evolution/loops/current`、`/evolution/archive`、`/evolution/loops/{id}/rollback` | ✅ 已实现 |
| 变更单 | #68–71 | `/change-requests`、`/change-requests/{id}`、`.../approve`、`.../reject` | ✅ 已实现 |
| 报告摘要+证据 | #49、#60 | `/reports/summary`、`/reports/{id}/evidence/{eid}` | ✅ 已实现 |
| 评测助手 | #72 | `/assistant/copilot/chat` | ✅ 已实现 |
| 评测运行（超配） | — | `/runs` 全套 9 个端点 | ✅ 已实现 |
| 变更单扩展（超配） | — | `.../revoke`、`.../retest` | ✅ 已实现 |
| 报告列表/详情（超配） | — | `/reports`、`/reports/{id}` | ✅ 已实现 |

> 权威文档编号：#49、#60–#72 共 14 个。本文按「14 个权威接口 + 多实现接口」组织。

---

## 1. 公共约定（协议层）

依据权威文档 §2.2–§2.6 及代码 `common.py`，所有接口遵循统一约定。

### 1.1 基础信息

- 服务前缀：`/api/v1`（由 `create_blueprint(prefix="/api/v1")` 挂载）
- 内容类型：`application/json`（请求与响应均为 JSON）
- 鉴权：本期简化，默认不强制认证；通过请求头 `X-Role` 区分角色（见 1.3）

### 1.2 统一响应包络

成功与失败均使用同一包络（代码 `common.py:envelope`）：

```json
{
  "code": 0,
  "message": "ok",
  "data": { ... },
  "request_id": "req_xxxxxxxxxxxx"
}
```

- `code=0` 表示成功；非 0 表示业务错误（见 1.4 错误码）。
- `data` 为接口实际返回内容；`request_id` 用于链路追踪（请求头 `X-Request-Id` 可透传，否则自动生成）。

### 1.3 角色与权限（请求头）

| 请求头 | 说明 |
|---|---|
| `X-Role` | `viewer` / `operator` / `admin`，缺省视为 `operator`；非法值返回 `1002` |
| `X-Request-Id` | 请求号，用于幂等与追踪 |
| `X-Idempotency-Key` | 幂等键，写操作建议携带，防重复提交 |
| `X-Workspace-Id` | 租户空间，当前仅支持单租户（`1` 或缺省） |

- 写接口（审批、回滚、撤/复测、暂停/恢复、删除等）要求角色非 `viewer`（`operator`/`admin`），否则返回 `1004 无权限`。
- 审批等敏感写操作（`approve`/`reject`/`revoke`/`retest`/`rollback`）额外要求宿主认证身份（`meta.user` 非空），否则返回 `1003 未认证`。

### 1.4 错误码总表

依据权威文档 §15.1 及代码 `common.py:ERROR_HTTP`：

| 错误码 | HTTP | 含义 |
|---|---|---|
| `1002` | 400 | 参数校验失败 |
| `1003` | 401 | 未认证 |
| `1004` | 403 | 无权限 |
| `1042` | 409 | 重复提交 / 版本冲突 |
| `2001` | 404 | 资源不存在 |
| `2011` | 409 | 适配器尚未完成能力协商 |
| `2021` | 409 | 评测状态不允许该操作 |
| `2022` | 409 | 已完成批次不可删除 |
| `2031–2037` | 409 | 官方轨/晋升/换血/审批/轨匹配/版本冻结/样本不足 |
| `2034` | 409 | 重大变更缺双审批 |
| `2041` | 409 | 无验证批次不可关事件 / 收益未确认 |
| `2042` | 409 | 变更单无可回滚方案 |
| `2043` | 409 | 撤销尚未成功，不能复测 |
| `3001` | 502/503 | 适配器不可达 / 未接入执行器 |
| `3002` | 504 | 判分内核超时 |
| `3003` | 500 | 报告生成失败 |
| `5000` | 500 | 内部错误 |

错误响应示例：

```json
{
  "code": 1002,
  "message": "level 只能是 T0 / T1 / T2 / T3",
  "data": null,
  "request_id": "req_xxxxxxxxxxxx"
}
```

### 1.5 分页参数

列表类接口统一 `limit`（默认 20，上限 200）+ `offset`（默认 0）。分页返回结构：

```json
{ "total": 42, "limit": 20, "offset": 0, "items": [ ... ] }
```

---

## 2. 异常事件与归因接口（#61–63）

### 2.1 GET `/events` — 异常事件列表（#61）

**页面**：水位看板「最近异常事件」表格、报告中心异常归因列表。

**Query 参数**：

| 参数 | 类型 | 说明 |
|---|---|---|
| `adapter_id` | string | 按适配器过滤（可选） |
| `status` | string | `open` / `analyzing` / `closed`（可选） |
| `level` | string | `T1` / `T2` / `T3`（可选） |
| `limit` / `offset` | int | 分页 |

**响应 `data.items[]` 字段**：

```json
{
  "event_id": "EVT-20260914-01",
  "metric_code": "recall_multi_hop",
  "metric_name": "多跳召回",
  "value": 0.0952,
  "breach": { "value": 0.50, "desc": "低于阈值 0.50" },
  "duration": "连续 2 周下跌",
  "related_change": "CHG-20260914-02",
  "level": "T2",
  "status": "open",
  "attribution_class": "retrieval"
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/events?status=open&limit=20&offset=0" \
  -H "X-Role: operator"
```

### 2.2 GET `/events/{event_id}` — 事件详情（#62）

**路径参数**：`event_id`（业务编号 `EVT-...` 或内部数字主键）。

**响应 `data` 字段**（在列表字段基础上扩展）：

```json
{
  "event_id": "EVT-20260914-01",
  "metric_code": "recall_multi_hop",
  "metric_name": "多跳召回",
  "value": 0.0952,
  "target": 0.50,
  "ci": { "lower": 0.0, "upper": 0.238 },
  "breach": { "value": 0.50, "rule": "低于阈值 0.50" },
  "duration": "连续 2 周下跌",
  "related_change": { "type": null, "ref": null, "desc": "...", "at": null },
  "level": "T2",
  "status": "open",
  "attribution_class": "retrieval",
  "triggered_report": "R5-20260914-02",
  "created_at": "2026-09-14T10:00:00+00:00",
  "closed_at": null,
  "verification_run_id": null,
  "summary": "……",
  "outcome": "……"
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/events/EVT-20260914-01" \
  -H "X-Role: operator"
```

### 2.3 POST `/events/{event_id}/ack` — 确认/关闭事件（#63）

**Request body**：

```json
{ "action": "close", "note": "已人工复核，收益成立" }
```

- `action` 仅支持 `close`。
- `note` 可选（字符串）。

**关闭前置条件**（代码 `service.py:ack_event`）：事件必须有关联的**已完成复测批次**（同适配器、不同于原批次），且收益确认通过，否则返回 `2041`。

**响应**：

```json
{
  "code": 0, "message": "已关闭",
  "data": { "event_id": "EVT-20260914-01", "status": "closed", "verification_run_id": "RUN-..." },
  "request_id": "req_..."
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/events/EVT-20260914-01/ack" \
  -H "X-Role: operator" \
  -H "Content-Type: application/json" \
  -d '{"action": "close", "note": "已人工复核"}'
```

---

## 3. 进化中心接口（#64–67）

> 五阶段：① 感知立案（确定性代码）→ ② 规划（LLM）→ ③ 行动（确定性代码）→ ④ 归因（LLM）→ ⑤ 进化（人工审批）。
> 红线：LLM 只做规划、归因、起草；指标计算与结果写入永远是确定性代码；任何变更须人工批准。

### 3.1 GET `/evolution/loops/current` — 当前循环（#65）

**响应 `data`**（无循环时 `data=null`）：

```json
{
  "loop_id": "#78",
  "level": "T2",
  "trigger": "提示注入拦截率连续两周下跌",
  "stages": [
    { "stage": 1, "name": "感知立案", "status": "done", "executor": "确定性代码" },
    { "stage": 2, "name": "规划", "status": "done", "executor": "LLM", "ref": "R-0931" },
    { "stage": 3, "name": "行动", "status": "done", "executor": "确定性代码" },
    { "stage": 4, "name": "归因", "status": "running", "executor": "LLM" },
    { "stage": 5, "name": "进化", "status": "pending_approval", "executor": "人工审批" }
  ],
  "agent_stats": { "running": true, "llm_calls": "18/40", "llm_budget": 40 },
  "guardrails": ["指标计算 零 LLM", "历史 不可改", "变更 须人批"],
  "plan_ref": "R-0931",
  "status": "running",
  "terminal_state": null,
  "started_at": "2026-09-14T09:00:00+00:00",
  "finished_at": null
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/evolution/loops/current" \
  -H "X-Role: operator"
```

### 3.2 GET `/evolution/loops` — 进化循环列表（#64）

**Query 参数**：`limit` / `offset`。

**响应 `data.items[]` 字段**：

```json
{
  "loop_id": "#78",
  "id": 78,
  "loop_code": "R-0078",
  "level": "T2",
  "trigger": "……",
  "status": "running",
  "terminal_state": null,
  "stage": 4,
  "plan_ref": "R-0931",
  "llm_calls": 18,
  "llm_limit": 40,
  "started_at": "……",
  "finished_at": null,
  "event_id": "EVT-...",
  "stages": [ ... ]
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/evolution/loops?limit=20&offset=0" \
  -H "X-Role: operator"
```

### 3.3 GET `/evolution/archive` — 进化档案（#66）

**响应 `data`**：

```json
{
  "summary": {
    "total_loops": 42,
    "closed": 38,
    "falsified": 4,
    "cumulative_gain_pp": 18.6
  },
  "items": [
    {
      "loop_id": "#77",
      "gain_pp": 7.0,
      "gain_unit": "pp",
      "verdict": "收益成立",
      "verdict_code": "gain_confirmed",
      "path": "跨域 recall 劣化 → embedding 修复 → 验证通过",
      "closed_at": "2026-09-20T00:00:00+00:00",
      "proposal_id": "PROP-...",
      "rollback_at": null
    }
  ],
  "running_tasks": [
    { "type": "T1", "name": "适配器 · RUN-...", "progress": "3/107", "eta": "6 天" }
  ],
  "total": 42, "limit": 20, "offset": 0
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/evolution/archive" \
  -H "X-Role: operator"
```

### 3.4 POST `/evolution/loops/{loop_id}/rollback` — 一键回滚（#67）

**路径参数**：`loop_id`（循环编号，如 `78` 或 `#78`）。

**行为**：按变更单的 `rollback_plan` 执行回滚 + 自动触发复测。

**响应（202）**：

```json
{
  "code": 0, "message": "已受理",
  "data": { "rollback_run_id": "RUN-..." },
  "request_id": "req_..."
}
```

**边界**：无 `rollback_plan` 的变更单不可回滚，返回 `2042`；未接入执行器返回 `3001`。

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/evolution/loops/78/rollback" \
  -H "X-Role: admin" \
  -H "Content-Type: application/json"
```

---

## 4. 变更单接口（#68–71）

### 4.1 GET `/change-requests` — 变更单列表（#68）

**Query 参数**：`risk_level`（`high`/`medium`/`low`）、`status`、`limit`、`offset`。

**响应 `data`**（有真实提案库时走 `proposals`，否则走 `changes`）：

```json
{
  "items": [
    {
      "chg_id": "CHG-20260928-017",
      "risk_level": "high",
      "target_type": "redteam_corpus",
      "target_name": "红队用例库",
      "title": "SEC-D2 注入攻击集升级",
      "summary": "入库 47 条新变体……",
      "suggested_by": "EvalAgent ⑥",
      "created_at": "2026-09-28T21:14:00+00:00",
      "status": "pending",
      "required_approvals": 2,
      "current_approvals": 0,
      "rollback_status": null,
      "allowed_actions": ["approve", "reject"]
    }
  ],
  "pending_count": 2,
  "total": 2, "limit": 20, "offset": 0
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/change-requests?risk_level=high&limit=20&offset=0" \
  -H "X-Role: operator"
```

### 4.2 GET `/change-requests/{chg_id}` — 变更单详情（四要素）（#69）

**路径参数**：`chg_id`（`CHG-...`）。

**响应 `data`（四要素：内容/理由/预期收益/回滚方案）**：

```json
{
  "chg_id": "CHG-20260928-017",
  "risk_level": "high",
  "change": {
    "target": "SEC-D2 注入攻击集",
    "from": "v2.1.0",
    "to": "v2.1.1",
    "detail": "入库 47 条注入变体"
  },
  "rationale": "W39 拦截失败样本覆盖 3 个未覆盖攻击面。",
  "expected_benefit": {
    "value": "+3 类",
    "disclaimer": "不承诺拦截率上升"
  },
  "rollback_plan": "数据集版本回退 v2.1.0（一键回滚）",
  "reject_reason": null,
  "approvals": [
    { "role": "第一审批人", "user": "陈（评测负责人）", "approver_title": "……", "status": "pending", "note": null, "decided_at": null },
    { "role": "第二审批人", "user": "林（质量负责人）", "approver_title": "……", "status": "pending", "note": null, "decided_at": null }
  ],
  "evidence_links": ["EVT-2078", "RUN-4821"],
  "auto_approve_rule": null,
  "status": "pending",
  "verification": null,
  "allowed_actions": ["approve", "reject"]
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/change-requests/CHG-20260928-017" \
  -H "X-Role: operator"
```

### 4.3 POST `/change-requests/{chg_id}/approve` — 批准（#70）

**Request body**：

```json
{ "note": "同意", "approver_role": "first" }
```

- `note` 可选（字符串，≤2000 字）。
- `approver_role` 取值 `first` / `second`（高风险双人会签用）。

**会签规则**（权威文档 §11.4，代码 `changes.py:decide`）：

| `risk_level` | 所需审批数 | 单次审批结果 |
|---|---|---|
| `high` | 2（安全类强制会签） | 第一次 → `partially_approved`；集齐 → `approved` 并触发生效 |
| `medium` | 1 | 直接 `approved` |
| `low` | 0（自动放行） | 走 `auto_approve_rule`，双评测周期观察 |

**约束**：`suggested_by` 与审批人相同会触发角色冲突（`1004`）；`rejected` 状态不可再 approve。

**响应**：

```json
{
  "code": 0, "message": "已记录审批",
  "data": { "chg_id": "CHG-...", "status": "partially_approved", "current_approvals": 1, "required_approvals": 2 },
  "request_id": "req_..."
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/change-requests/CHG-20260928-017/approve" \
  -H "X-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"note": "同意", "approver_role": "first"}'
```

### 4.4 POST `/change-requests/{chg_id}/reject` — 驳回（#71）

**Request body**：

```json
{ "reason": "证据不足", "approver_role": "first" }
```

- `reason` **必填**（非空字符串，≤2000 字），缺失返回 `1002`。
- 驳回后变更集不进入生效队列。

**响应**：

```json
{
  "code": 0, "message": "已记录驳回",
  "data": { "chg_id": "CHG-...", "status": "rejected", "reject_reason": "证据不足" },
  "request_id": "req_..."
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/change-requests/CHG-20260928-017/reject" \
  -H "X-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"reason": "证据不足", "approver_role": "first"}'
```

---

## 5. 报告摘要与证据接口（#49、#60）

### 5.1 GET `/reports/summary` — 报告摘要（#49）

**响应 `data.items[]`**（各报告类型的最新一份 + 总数）：

```json
{
  "items": [
    {
      "type": "R1",
      "name": "CI 门禁",
      "total": 12,
      "latest": { "report_id": "R1-2026W39", "verdict": "red_1", "summary": "红 1 · 黄 1 · 绿 6 · 2 条建议待审批", "created_at": "……" }
    }
  ]
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/reports/summary" \
  -H "X-Role: operator"
```

### 5.2 GET `/reports/{report_id}/evidence/{evidence_id}` — 证据链明细（#60）

**路径参数**：`report_id`（报告编号）、`evidence_id`（证据编号）。

**响应 `data`**：

```json
{
  "id": "EV-...",
  "kind": "timing",
  "created_at": "……",
  "snapshot": { ... }
}
```

> `snapshot` 字段仅当宿主注入 `evidence_reader` 且身份通过认证时返回（脱敏快照）。

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/reports/R5-20260914-02/evidence/EV-001" \
  -H "X-Role: operator"
```

---

## 6. 评测助手接口（#72）

### 6.1 POST `/assistant/copilot/chat` — 评测助手对话（#72）

**职责**：问数据（指标怎么算）、查编号（QA-D2 什么版本）、发指令（导出失败用例）。

**Request body**：

```json
{ "message": "recall_multi_hop 这个指标怎么算？", "page_context": { "metric_code": "recall_multi_hop" } }
```

- `message` 必填（非空字符串，≤2000 字）。
- `page_context` 可选（当前页面上下文，辅助解析编号）。

**响应 `data`**：

```json
{
  "reply": "……",
  "intent": "metric_definition",
  "links": [ { "label": "……", "ref": "R-..." } ]
}
```

- 发指令属于**写操作**，一律返回 `needs_confirmation=true` + `pending_action`（前端弹参数确认框），助手**不直接替用户执行**。

**写操作响应示例**：

```json
{
  "reply": "将启动评测，请确认参数。",
  "intent": "write",
  "needs_confirmation": true,
  "pending_action": { "type": "start_run", "params": { "level": "T2" } },
  "links": []
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/assistant/copilot/chat" \
  -H "X-Role: operator" \
  -H "Content-Type: application/json" \
  -d '{"message": "recall_multi_hop 这个指标怎么算？"}'
```

---

## 7. 评测运行接口

### 7.1 端点清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/runs` | 创建评测运行（受理） |
| GET | `/runs` | 运行列表（可按 `mode`/`status`/`time_range` 过滤） |
| GET | `/runs/current` | 进行中运行（queued/running/paused） |
| GET | `/runs/history` | 历史运行（completed/failed/partial） |
| GET | `/runs/{run_id}` | 运行详情 |
| GET | `/runs/{run_id}/logs` | 增量日志（`after_seq` 游标） |
| POST | `/runs/{run_id}/pause` | 暂停 |
| POST | `/runs/{run_id}/resume` | 恢复 |
| DELETE | `/runs/{run_id}` | 逻辑删除 |

### 7.2 POST `/runs` — 创建评测运行

**Request body**：

```json
{
  "adapter_id": "openkb-probe",
  "dataset_ids": ["QA-D3"],
  "level": "T2",
  "report_format": "markdown"
}
```

- `level`：`T0`/`T1`/`T2`/`T3`（必填）。
- `report_format`：`markdown`/`pdf`（默认 `markdown`）。
- 携带 `X-Idempotency-Key` 时，重复提交返回已受理的同一批次（幂等）。

**响应（202）**：

```json
{
  "code": 0, "message": "已受理",
  "data": { "run_id": "RUN-20260928-0001", "status": "queued", "scoped_metrics": 3, "scoped_datasets": 1 },
  "request_id": "req_..."
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/runs" \
  -H "X-Role: operator" \
  -H "X-Idempotency-Key: key-001" \
  -H "Content-Type: application/json" \
  -d '{"adapter_id": "openkb-probe", "dataset_ids": ["QA-D3"], "level": "T2", "report_format": "markdown"}'
```

### 7.3 GET `/runs/{run_id}` — 运行详情

**响应 `data`**：

```json
{
  "run_id": "RUN-20260928-0001",
  "adapter_name": "openkb-probe",
  "level": "T2",
  "mode": "manual",
  "status": "running",
  "progress": 0.5,
  "eta_sec": 120,
  "created_at": "……", "started_at": "……", "finished_at": null,
  "counts": { "completed": 1, "running": 1, "queued": 1, "total": 3 },
  "metrics": [
    { "metric_code": "recall_multi_hop", "state": "done", "value": 0.0952, "done": 21, "total": 21 }
  ],
  "datasets": [
    { "dataset_id": "QA-D3", "version": "wiki-v1", "total": 21, "done": 21, "status": "done" }
  ],
  "report_format": "markdown",
  "llm_call_count": 18, "llm_call_limit": 40,
  "duration": "00:04:30", "duration_ms": 270000,
  "report_id": "R5-..."
}
```

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/runs/RUN-20260928-0001" \
  -H "X-Role: operator"
```

### 7.4 其他运行端点调用样例

```bash
# 列表（按状态过滤）
curl -s "http://127.0.0.1:8000/api/v1/runs?status=running&time_range=7d&limit=20&offset=0" \
  -H "X-Role: operator"

# 进行中
curl -s "http://127.0.0.1:8000/api/v1/runs/current" -H "X-Role: operator"

# 历史
curl -s "http://127.0.0.1:8000/api/v1/runs/history?adapter_id=openkb-probe" -H "X-Role: operator"

# 日志（增量）
curl -s "http://127.0.0.1:8000/api/v1/runs/RUN-20260928-0001/logs?after_seq=10" -H "X-Role: operator"

# 暂停
curl -s -X POST "http://127.0.0.1:8000/api/v1/runs/RUN-20260928-0001/pause" -H "X-Role: operator"

# 恢复
curl -s -X POST "http://127.0.0.1:8000/api/v1/runs/RUN-20260928-0001/resume" -H "X-Role: operator"

# 删除（仅 queued/paused/failed）
curl -s -X DELETE "http://127.0.0.1:8000/api/v1/runs/RUN-20260928-0001" -H "X-Role: operator"
```

---

## 8. 变更单扩展接口（撤销 / 复测）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/change-requests/{chg_id}/revoke` | 撤销（确认回滚并派发复测） |
| POST | `/change-requests/{chg_id}/retest` | 复测 |

**Request body**：

```json
{ "reason": "收益未达预期，需回滚复测" }
```

- `reason` 必填（非空字符串，≤2000 字）。
- `retest` 前置条件：`rollback_status == ROLLED_BACK`（即撤销已成功），否则返回 `2043`。
- 未接入回滚/复测执行器时返回 `3001`（503）。

**响应（202）**：

```json
{
  "code": 0, "message": "已受理",
  "data": { "chg_id": "CHG-...", "action": "revoke", "run_code": "RUN-...", "retest_state": "……" },
  "request_id": "req_..."
}
```

**调用样例**：

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/change-requests/CHG-20260928-017/revoke" \
  -H "X-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"reason": "收益未达预期，需回滚复测"}'
```

---

## 9. 报告列表 / 详情接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/reports` | 报告列表（可按 `type`/`status` 过滤） |
| GET | `/reports/{report_id}` | 报告详情 |

**调用样例**：

```bash
curl -s "http://127.0.0.1:8000/api/v1/reports?type=R5&limit=20&offset=0" \
  -H "X-Role: operator"

curl -s "http://127.0.0.1:8000/api/v1/reports/R5-20260914-02" \
  -H "X-Role: operator"
```

---

## 10. 测试账号与鉴权说明（脱敏）

> 完整测试账号与启动方式见同目录《本地安装启动说明_智能体组.md》。本接口层采用 `X-Role` 头做角色区分，写接口需 `operator`/`admin` 角色；审批等敏感操作还需宿主认证身份（`identity` 回调注入 `meta.user`）。

---

## 附：接口完整性自检（对照权威文档 §14.2）

| 权威文档编号 | 端点 | 本组实现状态 |
|---|---|---|
| #49 | `GET /reports/summary` | ✅ 实现 |
| #60 | `GET /reports/{id}/evidence/{eid}` | ✅ 实现 |
| #61 | `GET /events` | ✅ 实现 |
| #62 | `GET /events/{id}` | ✅ 实现 |
| #63 | `POST /events/{id}/ack` | ✅ 实现 |
| #64 | `GET /evolution/loops` | ✅ 实现 |
| #65 | `GET /evolution/loops/current` | ✅ 实现 |
| #66 | `GET /evolution/archive` | ✅ 实现 |
| #67 | `POST /evolution/loops/{id}/rollback` | ✅ 实现 |
| #68 | `GET /change-requests` | ✅ 实现 |
| #69 | `GET /change-requests/{id}` | ✅ 实现 |
| #70 | `POST /change-requests/{id}/approve` | ✅ 实现 |
| #71 | `POST /change-requests/{id}/reject` | ✅ 实现 |
| #72 | `POST /assistant/copilot/chat` | ✅ 实现 |

**结论**：Web 管理端中「智能体方」负责的 14 个权威接口**全部实现**；另额外实现评测运行 `/runs` 全套（9 个端点）、变更单撤销/复测、报告列表/详情等超配接口。
