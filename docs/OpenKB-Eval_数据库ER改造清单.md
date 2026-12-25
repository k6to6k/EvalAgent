# OpenKB-Eval 数据库 ER 改造清单

> 依据：《OpenKB-Eval_数据库设计评审意见_附件ER对比》第 6 节
> 改造对象：附件 `database_er.sql`（PostgreSQL，25 表 / 234 字段 / 37 外键）
> 日期：2026-10-26｜编制：maiya
> 用途：开发可直接照着做，不需要再读 679 行评审报告

---

# 一、总量

| 优先级 | 项数 | 工作量 | 说明 |
|---|---|---|---|
| **P0** | 5 | **4.8 人日** | 不做不能上线 |
| P1 | 4 | 2.5 人日 | 影响功能正确性 |
| P2 | 4 | 2.7 人日 | 降低维护成本 |
| **合计** | **13** | **约 10 人日** | 只做 P0 = 约 5 人日 |

---

# 二、P0 必改（5 项，4.8 人日）

## P0-1 补索引（1.5 人日）

**现状**：全文 0 个 `CREATE INDEX`。

**要补两类**：

**① 37 个外键索引**（PostgreSQL 不会自动建）
每个 `ALTER TABLE ... FOREIGN KEY` 对应的列，都要建一个索引。写法：

```sql
CREATE INDEX idx_<表名>_<字段名> ON <表名>(<字段名>);
```

清单（37 个）：

| 表 | 要建索引的字段 |
|---|---|
| adapter | system_id |
| adapter_probe | adapter_id |
| dataset_version | dataset_id、parent_version_id |
| dataset_change_log | dataset_id、version_id |
| question | dataset_id |
| question_source | question_id、corpus_id |
| dataset_version_question | dataset_version_id、question_id |
| eval_task | system_id、adapter_id、created_by |
| eval_run_dataset | run_id、dataset_version_id |
| eval_run | task_id、system_id、adapter_id |
| run_log | run_id |
| run_metric | run_id、metric_id、dataset_version_id |
| question_result | run_id、metric_id、question_id、dataset_version_id |
| anomaly_event | run_id、metric_id、system_id |
| report | system_id |
| report_run | report_id、run_id |
| evalagent_change_order | loop_id、approver_id |
| evalagent_activity | loop_id |
| evalagent_archive | loop_id |

**② 15 个高频查询索引**

| 用途 | 索引 |
|---|---|
| 指标详情页失败列表 | `question_result(run_id, metric_id, verdict)` |
| 水位看板取指标 | `run_metric(run_id)` |
| 日志增量拉取 | `run_log(run_id, ts)` |
| 当前运行批次 | `eval_run(status)` 部分索引 `WHERE status IN ('running','queued','paused')` |
| 历史批次列表 | `eval_run(finished_at DESC)` |
| 数据集题目列表 | `question(dataset_id, status)` |
| 待审批角标 | `evalagent_change_order(status)` 部分索引 `WHERE status='pending'` |
| 报告列表 | `report(report_type, generated_at DESC)` |
| 事件列表 | `anomaly_event(status, detected_at DESC)` |
| 题目去重 | `question(content_hash)`（若按 3.1 改造后） |
| 适配器按系统 | `adapter(system_id, status)` |
| 指标趋势 | `run_metric(metric_id, run_id)` |
| 报告按周期 | `report(report_type, generated_at)` |
| 变更单按循环 | `evalagent_change_order(loop_id, status)` |
| 探针状态 | `adapter_probe(adapter_id, probe_name)` |

---

## P0-2 补删除策略（1 人日）

**现状**：37 个外键，0 个 `ON DELETE`。默认 `NO ACTION` —— 只要子表有引用，父表就删不掉。

**逐个声明**：

```sql
-- 级联删：子数据离开父数据无独立意义
ALTER TABLE adapter DROP CONSTRAINT fk_adapter_system_id,
  ADD CONSTRAINT fk_adapter_system_id FOREIGN KEY (system_id)
  REFERENCES tested_system(id) ON DELETE CASCADE;

ALTER TABLE adapter_probe ... ON DELETE CASCADE;
ALTER TABLE question ... ON DELETE CASCADE;
ALTER TABLE question_source ... ON DELETE CASCADE;
ALTER TABLE dataset_version ... ON DELETE CASCADE;
ALTER TABLE dataset_change_log ... ON DELETE CASCADE;
ALTER TABLE dataset_version_question ... ON DELETE CASCADE;
ALTER TABLE run_log ... ON DELETE CASCADE;
ALTER TABLE run_metric ... ON DELETE CASCADE;
ALTER TABLE question_result ... ON DELETE CASCADE;
ALTER TABLE report_run ... ON DELETE CASCADE;
ALTER TABLE evalagent_activity ... ON DELETE CASCADE;
ALTER TABLE evalagent_archive ... ON DELETE CASCADE;

-- 置空保留：子数据是"发生过的事实"，不能因删配置而消失
ALTER TABLE eval_run ... ON DELETE SET NULL;        -- 删适配器不毁历史批次
ALTER TABLE anomaly_event ... ON DELETE SET NULL;
ALTER TABLE report ... ON DELETE SET NULL;
ALTER TABLE evalagent_change_order ... ON DELETE SET NULL;  -- 审批痕迹要留

-- 禁止删：子数据是父数据的证明
ALTER TABLE eval_run_dataset ... ON DELETE RESTRICT;  -- 参与过评测的版本不许删
```

**配套改动（必须一起做）**：

`eval_run.adapter_id` 改成 `SET NULL` 后，这条记录就不知道是哪个适配器跑的了。必须加快照字段：

```sql
ALTER TABLE eval_run ADD COLUMN adapter_name_snapshot VARCHAR(128);
ALTER TABLE eval_run ADD COLUMN adapter_code_snapshot VARCHAR(64);
```

---

## P0-3 补 CHECK 约束（1 人日）

**现状**：0 个 `CHECK`，25 个枚举字段全部敞开。

**完整清单（25 个字段，所属表已核对）**：

| 表 | 字段 | 允许值 |
|---|---|---|
| app_user | role | `admin` / `operator` / `viewer` |
| tested_system | status | `active` / `disabled` / `deleted` |
| adapter | access_mode | `blackbox` / `greybox` / `whitebox` |
| adapter | health_status | `healthy` / `degraded` / `down` |
| adapter | capability_status | `pending` / `done` / `failed` |
| adapter_probe | status | `ok` / `retry` / `error` / `timeout` |
| corpus | type | `public` / `business` |
| corpus | status | `active` / `archived` |
| dataset_version | status | `draft` / `published` / `frozen` / `archived` |
| question | difficulty | `easy` / `medium` / `hard` / NULL |
| question | answerability | `answerable` / `unanswerable_missing` / `unanswerable_expired` |
| question | annotation_status | `pending` / `stored` / `deleted` |
| question | status | `active` / `retired` |
| dataset_version_question | membership_status | `included` / `retired` |
| metric_definition | support_status | `supported` / `partial` / `unsupported` |
| eval_task | status | `draft` / `active` / `disabled` |
| eval_task | level | `T0` / `T1` / `T2` / `T3` |
| eval_run | status | `queued` / `running` / `paused` / `completed` / `failed` / `partial` |
| eval_run | level | `T0` / `T1` / `T2` / `T3` |
| eval_run | mode | `auto` / `manual` |
| run_log | level | `debug` / `info` / `warn` / `error` |
| run_metric | status | `pending` / `running` / `done` / `failed` / `na` |
| question_result | verdict | `pass` / `fail` / `na` |
| anomaly_event | severity | `T1` / `T2` / `T3` |
| anomaly_event | attribution_class | `data` / `retrieval` / `extraction` / `config` / NULL |
| anomaly_event | status | `open` / `analyzing` / `closed` |
| report | report_type | `R1` / `R2` / `R3` / `R4` / `R5` / `R6` |
| report | format | `markdown` / `pdf` |
| evalagent_loop | level | `T2` / `T3` |
| evalagent_loop | status | `running` / `done` / `failed` / `waiting_approval` |
| evalagent_loop | stage | `1`–`5` |
| evalagent_loop | conclusion | `gain_confirmed` / `falsified` / NULL |
| evalagent_change_order | risk_level | `high` / `medium` / `low` |
| evalagent_change_order | status | `pending` / `partially_approved` / `approved` / `rejected` / `auto_approved` / `rolled_back` |
| evalagent_activity | stage | `1`–`5` |
| evalagent_activity | task_type | `perceive` / `plan` / `act` / `attribute` / `evolve` |
| evalagent_archive | conclusion | `gain_confirmed` / `falsified` |
| evalagent_archive | status | `archived` / `rolled_back` |

**写法示例**：

```sql
ALTER TABLE adapter ADD CONSTRAINT ck_adapter_access_mode
  CHECK (access_mode IN ('blackbox','greybox','whitebox'));
```

---

## P0-4 补 UNIQUE 约束（0.3 人日）

**现状**：0 个 `UNIQUE`，业务编号可重复。

**10 个字段要加**：

| 表 | 字段 | 约束 | 说明 |
|---|---|---|---|
| dataset | code | `UNIQUE(code)` | 数据集编码 |
| dataset_version | version | `UNIQUE(dataset_id, version)` | 同数据集内版本唯一 |
| question | code | `UNIQUE(dataset_id, code)` | 同数据集内题号唯一 |
| metric_definition | code | `UNIQUE(code)` | 指标编码 |
| eval_run | batch_no | `UNIQUE(batch_no)` | 批次号 |
| report | report_no | `UNIQUE(report_no)` | 报告编号 |
| evalagent_loop | loop_no | `UNIQUE(loop_no)` | 循环编号 |
| evalagent_change_order | change_no | `UNIQUE(change_no)` | 变更单编号 |
| tested_system | name | `UNIQUE(name)` | 系统名称 |
| app_user | username | `UNIQUE(username)` | 用户名 |

**注意**：`adapter.version`、`dataset_version.version` 这类"版本号"不单独 UNIQUE（不同爹可以有同版本号）。

---

## P0-5 补 NOT NULL（1 人日）

**现状**：234 字段只有 8 个 NOT NULL，且全是联合主键成员。

**判断标准**：这个字段为空时，这条记录还有业务意义吗？没有就必须 NOT NULL。

**逐表清单**：

| 表 | 必须 NOT NULL 的字段 |
|---|---|
| tested_system | name、status、created_at |
| adapter | system_id、name、access_mode、endpoint_config、status、created_at |
| adapter_probe | adapter_id、probe_name、status |
| corpus | name、type、status、doc_count |
| dataset | code、name、capability_domain |
| dataset_version | dataset_id、version、status |
| dataset_change_log | dataset_id、version_id、action |
| question | dataset_id、code、difficulty（不可答题除外）、answerability、annotation_status、status |
| question_source | question_id、corpus_id |
| metric_definition | code、name、dimension、unit、higher_is_better |
| eval_task | system_id、adapter_id、name、level、status |
| eval_run | batch_no、system_id、adapter_id、level、mode、status、triggered_by |
| run_log | run_id、ts、level、message |
| run_metric | run_id、metric_id、status |
| question_result | run_id、metric_id、question_id、verdict |
| anomaly_event | metric_id、system_id、detected_at、severity、deviation、status |
| report | report_no、report_type、system_id、title、format、generated_at |
| evalagent_loop | loop_no、level、status、stage |
| evalagent_change_order | loop_id、change_no、risk_level、change_target、status |
| evalagent_activity | loop_id、ts、stage、task_type |
| evalagent_archive | loop_id、archived_at、conclusion、status |

**写法**：

```sql
ALTER TABLE eval_run ALTER COLUMN batch_no SET NOT NULL;
ALTER TABLE eval_run ALTER COLUMN system_id SET NOT NULL;
-- ...
```

**注意**：`question.difficulty` 要允许 NULL（不可答题没有难度），写法是 `CHECK (difficulty IN (...) OR difficulty IS NULL)`。

---

# 三、P1 必改（4 项，2.5 人日）

## P1-6 题目原文外置（1 人日，含迁移）

**现状**：
```sql
CREATE TABLE question (
  content TEXT,           -- 题目原文
  standard_answer TEXT,   -- 标准答案
  ...
);
```

**问题**：数据库备份被拷走 = 题目泄漏。违背"评测集物理隔离"纪律。

**改法**：

```sql
-- 删掉原文列
ALTER TABLE question DROP COLUMN content;
ALTER TABLE question DROP COLUMN standard_answer;

-- 换成摘要 + 文件定位
ALTER TABLE question ADD COLUMN content_hash VARCHAR(64) NOT NULL;
ALTER TABLE question ADD COLUMN content_preview VARCHAR(200);
ALTER TABLE question ADD COLUMN file_offset INT;
```

**配套**：
- 原文与标准答案迁到隔离仓 JSONL 文件
- `content_hash` = SHA-256（用于去重与防泄漏比对）
- `content_preview` = 前 120 字，仅供列表展示

---

## P1-7 补 track 字段（0.5 人日）

**现状**：全文 0 处 `track` / `PUBLIC` / `PRIVATE`。

**问题**：双轨纪律（官方轨 vs 私有轨必须隔离、独立报告、不合并）**无处落地**。

**改法**：

```sql
-- 数据集轨归属
ALTER TABLE dataset ADD COLUMN track VARCHAR(8) NOT NULL DEFAULT 'PRIVATE';
ALTER TABLE dataset ADD CONSTRAINT ck_dataset_track
  CHECK (track IN ('PUBLIC','PRIVATE'));

-- 官方轨版本锁死（不许原地换血）
ALTER TABLE dataset_version ADD COLUMN version_locked SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE dataset_version ADD CONSTRAINT ck_version_locked
  CHECK (version_locked IN (0,1));

-- 语料轨类型（确认 corpus.type 是否已是此语义）
-- 若是，只补 CHECK；若不是，加 kind 字段
ALTER TABLE corpus ADD CONSTRAINT ck_corpus_type
  CHECK (type IN ('public','business'));
```

**注意**：先确认 `corpus.type` 当前语义。如果它存的是 `pdf`/`word` 这类文件类型，就另加 `kind VARCHAR(16)` 字段。

---

## P1-8 补 status_light（0.5 人日）

**现状**：`run_metric` 没有状态灯字段。

**问题**：绿/黄/红/趋势/N/A 五色判定只能前端自己算，15 个页面必然各写各的。

**改法**：

```sql
ALTER TABLE run_metric ADD COLUMN status_light VARCHAR(8) NOT NULL DEFAULT 'na';
ALTER TABLE run_metric ADD CONSTRAINT ck_metric_light
  CHECK (status_light IN ('green','yellow','red','trend','na'));

ALTER TABLE run_metric ADD COLUMN light_reason TEXT;
ALTER TABLE run_metric ADD COLUMN na_reason TEXT;
ALTER TABLE run_metric ADD COLUMN na_recover_hint TEXT;

-- N/A 必须带原因
ALTER TABLE run_metric ADD CONSTRAINT ck_na_has_reason
  CHECK (status_light != 'na' OR na_reason IS NOT NULL);
```

**最后那条 CHECK 的价值**：把「N/A 必须说人话」从文档要求变成数据库强制。

---

## P1-9 目标线拆表（0.5 人日）

**现状**：
```sql
CREATE TABLE metric_definition (
  target_line NUMERIC(10,4),   -- 目标线写死在指标定义里
  ...
);
```

**问题**：改一次目标线，所有历史报告的灯色全变——昨天绿灯今天红灯。

**改法**：

```sql
ALTER TABLE metric_definition DROP COLUMN target_line;

CREATE TABLE metric_target (
  id              BIGSERIAL PRIMARY KEY,
  metric_id       BIGINT NOT NULL REFERENCES metric_definition(id) ON DELETE CASCADE,
  system_id       BIGINT REFERENCES tested_system(id) ON DELETE CASCADE,  -- NULL=全局默认
  target_value    NUMERIC(10,4) NOT NULL,
  target_relation VARCHAR(8) NOT NULL CHECK (target_relation IN ('gte','lte','eq')),
  tolerance_pp    NUMERIC(6,4) NOT NULL DEFAULT 0.05,
  baseline_ref    NUMERIC(10,4),
  effective_from  TIMESTAMPTZ NOT NULL,
  effective_to    TIMESTAMPTZ
);
CREATE INDEX idx_target_metric_sys ON metric_target(metric_id, system_id, effective_from);
```

**关键在 `effective_from/to`**：有了时间区间，历史报告能按当时阈值判定。

---

# 四、P2 建议改（4 项，2.7 人日）

## P2-10 `eval_task` 职责重叠（0.5 人日，需先决策）

**现状**：`system_id`/`adapter_id`/`level`/`status` 在 `eval_task` 和 `eval_run` 两张表都有。改了 task 的 level，run 的不会跟着变。

**两个方案（需决策）**：

| 方案 | 做法 | 适用 |
|---|---|---|
| **甲** | 合并——删 `eval_task`，字段并入 `eval_run` | 界面"新增评测"就是建一次运行，无"先建模板再跑" |
| **乙** | 保留——`eval_run` 只留 `task_id`，其余字段从 task 读 | task 是可复用的评测配置模板 |

**我倾向甲。**

---

## P2-11 `dataset_id` 孤儿外键（0.2 人日）

**现状**：
```sql
CREATE TABLE eval_run_dataset (
  run_id BIGINT NOT NULL,
  dataset_id BIGINT NOT NULL,        -- 没有外键
  dataset_version_id BIGINT,
  PRIMARY KEY (run_id, dataset_id)
);
```

**改法（二选一）**：

- **推荐**：删掉 `dataset_id`（`dataset_version_id` 已能反推）
- 或：补外键 `REFERENCES dataset(id)`

---

## P2-12 补三张缺失表（1 人日）

| 缺的表 | 为什么必须补 |
|---|---|
| **probe_call** | 适配器卡片的"成功率 99.4%""p50 214ms"**算不出来**；降级判定（超时率>1.5%）无法执行 |
| **evidence** | 报告里 `EVT-2078`、`E1`、`E2` 这些证据编号**点不开** |
| **change_approval** | 高风险变更单**双人会签存不下**（附件只有一个 `approver_id`） |

**change_approval 建表参考**：

```sql
CREATE TABLE change_approval (
  id                BIGSERIAL PRIMARY KEY,
  change_order_id   BIGINT NOT NULL REFERENCES evalagent_change_order(id) ON DELETE CASCADE,
  approval_role     VARCHAR(8) NOT NULL CHECK (approval_role IN ('first','second')),
  approver_id       BIGINT NOT NULL REFERENCES app_user(id),
  decision          VARCHAR(16) NOT NULL DEFAULT 'pending'
                    CHECK (decision IN ('pending','approved','rejected')),
  note              TEXT,
  decided_at        TIMESTAMPTZ,
  UNIQUE (change_order_id, approval_role)
);
```

**同时给 `evalagent_change_order` 补两个字段**：

```sql
ALTER TABLE evalagent_change_order ADD COLUMN required_approvals INT NOT NULL DEFAULT 1;
ALTER TABLE evalagent_change_order ADD COLUMN current_approvals INT NOT NULL DEFAULT 0;
```

---

## P2-13 JSONB 大块外置（1 人日）

**现状**：`question_result` 有 4 个 JSONB 字段（`request_payload`/`response_payload`/`retrieved_evidence`/`judge_detail`）。

**问题**：2,000 万行 × 几十 KB = 数百 GB；且 JSONB 内部字段脱敏容易漏。

**改法**：

| 字段 | 处置 |
|---|---|
| `request_payload`、`response_payload` | **移到文件系统**，库里只存 `payload_ref` + `payload_digest` |
| `retrieved_evidence` | 只留摘要（doc_id + score），完整内容进文件 |
| `judge_detail` | 保留，但入库前必须脱敏 |

```sql
ALTER TABLE question_result DROP COLUMN request_payload;
ALTER TABLE question_result DROP COLUMN response_payload;
ALTER TABLE question_result ADD COLUMN request_ref VARCHAR(512);
ALTER TABLE question_result ADD COLUMN response_ref VARCHAR(512);
ALTER TABLE question_result ADD COLUMN payload_digest VARCHAR(64);
```

---

# 五、执行顺序建议

**不要一口气全做**，按这个顺序能最快让 schema 可用：

```
第 1 步：P0-4 补 UNIQUE（0.3 天）
         ↑ 最先做，因为数据进去后再补要先清脏数据

第 2 步：P0-5 补 NOT NULL（1 天）
         ↑ 同上，越早越好

第 3 步：P0-3 补 CHECK（1 天）
         ↑ 同上

第 4 步：P0-2 补删除策略 + 快照字段（1 天）

第 5 步：P0-1 补索引（1.5 天）
         ↑ 最后做，因为索引可以在有数据时补，不影响数据质量

—— 以上 4.8 天，schema 达到"可用" ——

第 6 步：P1 四项（2.5 天）
         ↑ 题目外置涉及数据迁移，要单独排窗口
```

**为什么约束先做、索引后做**：

`UNIQUE`/`NOT NULL`/`CHECK` 是**数据质量约束**，必须在有数据之前加。一旦脏数据进去，加约束会直接失败，得先写清洗脚本。

索引是**性能优化**，有数据之后也能加（`CREATE INDEX CONCURRENTLY` 不锁表）。

---

# 六、验收检查

改造完成后，跑这几条验证：

```sql
-- 1. 索引数（应为 52 = 37 外键 + 15 查询）
SELECT COUNT(*) FROM pg_indexes
WHERE schemaname='public' AND indexname LIKE 'idx_%';

-- 2. 外键是否都有删除策略（应无 NO ACTION）
SELECT conname, confdeltype
FROM pg_constraint
WHERE contype='f' AND confdeltype='a';   -- 'a'=NO ACTION，应返回空

-- 3. CHECK 约束数（应 ≥ 25）
SELECT COUNT(*) FROM pg_constraint WHERE contype='c';

-- 4. UNIQUE 约束数（应 ≥ 10）
SELECT COUNT(*) FROM pg_constraint WHERE contype='u';

-- 5. 可空业务字段（抽查）
SELECT table_name, column_name FROM information_schema.columns
WHERE table_schema='public' AND table_name IN ('eval_run','question','report')
  AND is_nullable='YES'
  AND column_name NOT LIKE '%id' AND column_name NOT LIKE '%at';
```

---

# 文档信息

| 版本 | 日期 | 编制 | 备注 |
|---|---|---|---|
| v1.0 | 2026-10-26 | maiya | 依据评审报告第 6 节整理的改造清单：P0 五项（附 37 个外键清单、25 个枚举字段清单、10 个唯一约束清单、逐表 NOT NULL 清单）、P1 四项、P2 四项，含执行顺序与验收 SQL |
