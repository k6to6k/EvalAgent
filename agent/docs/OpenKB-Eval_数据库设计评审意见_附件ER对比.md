# OpenKB-Eval 数据库设计评审意见（附件 ER 对比）

> 文档类型：设计评审意见｜版本：v1.0｜日期：2026-10-26｜评审人：maiya
> 评审对象：附件 `database_er.sql`（由 drawio2sql.py 从 draw.io ER 图生成，PostgreSQL 方言，25 表 / 234 字段 / 37 外键）
> 对比基准：《OpenKB-Eval_数据库设计说明书_SQLite》v1.0（25 表）
> 读者对象：架构负责人、后端开发、DBA

---

# 0. 结论摘要

**这份 ER 图的业务覆盖是完整的——25 张表把从接入到进化的全链路都画出来了，说明设计者对业务理解到位。但它目前是「图纸」而不是「可实施的 schema」：约束层几乎是空的。**

## 0.1 五项硬指标实测

| 检查项 | 实测值 | 应有值 | 判定 |
|---|---|---|---|
| `CREATE INDEX` | **0** | 30+ | 🔴 无任何索引 |
| `ON DELETE` 策略 | **0** | 全部外键 | 🔴 删除行为未定义 |
| `CHECK` 约束 | **0** | 每个枚举字段 | 🔴 枚举值不受控 |
| `UNIQUE` 约束 | **0** | 全部业务编号 | 🔴 业务编号可重复 |
| `NOT NULL` 字段 | **8 / 234** | 关键字段全部 | 🔴 96.6% 字段可空 |

**8 个 NOT NULL 全部是联合主键的组成部分，业务字段一个都没有。** 这意味着：`eval_run.batch_no`、`dataset.code`、`evalagent_change_order.change_no` 这些业务编号，**数据库层面允许为空、允许重复**。

## 0.2 一句话

**表画对了，但数据库不会替你守住任何规则。** 所有约束都得靠应用代码自觉，而代码是会漏的。

---

# 1. 做得好的地方（先说优点）

评审不是挑刺，先说清哪些地方是对的，避免改的时候把对的也改掉。

## 1.1 模块划分清晰，和界面分组一致

附件按 7 个模块组织，与产品界面的信息架构对得上：

| 附件模块 | 表 | 对应页面 |
|---|---|---|
| 接入管理 | app_user、tested_system、adapter、adapter_probe | 适配器管理页 |
| 数据集管理 | corpus、dataset、dataset_version、question、question_source 等 7 张 | 数据集管理页 |
| 指标定义 | metric_definition | 水位看板 / 指标详情 |
| 测评执行 | eval_task、eval_run、eval_run_dataset、run_log | 评测运行页 |
| 结果与分析 | run_metric、question_result | 指标详情页 |
| 报告 | anomaly_event、report、report_run | 报告中心 / 水位看板 |
| EvalAgent | evalagent_loop / change_order / activity / archive | 进化中心 |

**这个分层是对的**，开发按模块分工时边界清楚。

## 1.2 有几个设计比我的方案更细

**① 数据集版本独立成表（`dataset_version`）**

附件把 `dataset`（逻辑数据集）和 `dataset_version`（具体版本）分成两张表，比我的单表 `dataset(dataset_code, version)` 更规范。

我的做法靠 `UNIQUE(dataset_code, version)` + 部分索引 `is_current=1` 表达，附件用两张表 + `parent_version_id` 自引用表达版本链——**附件这种更接近标准做法，版本追溯更直观**。

**② `dataset_version_question` 中间表带 `membership_status`**

这个字段我没想到。它表达"这道题属于该版本，但状态可能是已加入/已退役"——比单纯的关联表信息更丰富。

**③ `question_source` 记录题目来源与权重**

把"题目来自哪个语料、权重多少"独立成表，比我在 `dataset_case` 上塞 `source_corpus_id` 更灵活（一道题可以关联多个语料源）。

**④ `app_user` 表已经在图上了**

我按"第二期再做"的划分没建用户表，附件直接画出来了。这不算错，只是范围判断不同——**但要提醒：图上画了不代表代码实现了，容易造成"以为有其实没有"的误解**。

## 1.3 外键拆成 ALTER 语句

```sql
-- 外键：拆成 ALTER，避免建表顺序依赖
ALTER TABLE adapter ADD CONSTRAINT fk_adapter_system_id
  FOREIGN KEY (system_id) REFERENCES tested_system (id);
```

**这个做法是对的**：建表时不写外键，最后统一 ALTER，避免表创建顺序问题。生成工具的这个选择很合理。

---

# 2. 严重问题（P0：不改会出生产事故）

## 2.1 P0-1：零索引 —— 数据一多就卡死

**实测：全文 0 个 `CREATE INDEX`。**

这不是"性能优化还没做"的问题，是**基本可用性**问题。按产品规模估算：

| 表 | 三年行数 | 无索引时的查询 |
|---|---|---|
| `question_result` | ~2,000 万 | 查一次失败用例 = **全表扫描 2,000 万行** |
| `run_log` | ~190 万 | 拉一次增量日志 = **全表扫描** |
| `run_metric` | ~14 万 | 水位看板每开一次 = **全表扫描** |

**最要命的是 `question_result`**：指标详情页每次都要查"本轮失败用例"，没有索引就是全表扫描。2,000 万行扫一遍，**单次查询几秒到几十秒**，页面直接超时。

**必须加的最小索引集**：

```sql
-- 最高优先级：指标详情页失败列表
CREATE INDEX idx_qr_run_metric_verdict
  ON question_result(run_id, metric_id, verdict);

-- 水位看板
CREATE INDEX idx_rm_run ON run_metric(run_id);

-- 日志增量拉取
CREATE INDEX idx_log_run_ts ON run_log(run_id, ts);

-- 所有外键（PostgreSQL 不会自动为外键建索引）
CREATE INDEX idx_adapter_system ON adapter(system_id);
CREATE INDEX idx_question_dataset ON question(dataset_id);
CREATE INDEX idx_eval_run_adapter ON eval_run(adapter_id);
-- ... 共 37 个外键，逐一补
```

> **特别注意**：**PostgreSQL 不会自动为外键列建索引**（MySQL 会）。附件有 37 个外键，就欠了 37 个索引。这不只是慢，`ON DELETE CASCADE` 执行时也会全表扫描子表。

## 2.2 P0-2：零 `ON DELETE` 策略 —— 删数据会报错或删错

**实测：37 个外键，0 个声明了删除行为。**

PostgreSQL 的默认行为是 **`NO ACTION`**，意思是：**只要子表还有引用，父表就删不掉**。

**实际后果**：

| 操作 | 结果 |
|---|---|
| 删一个适配器 | ❌ 报错（`eval_run`、`eval_task`、`adapter_probe` 都引用它） |
| 删一个数据集版本 | ❌ 报错（`question`、`eval_run_dataset` 都引用它） |
| 删一次评测运行 | ❌ 报错（`run_log`、`run_metric`、`question_result` 都引用它） |

**用户点了「删除」，界面报"删除失败"，但没人知道为什么。** 因为错误信息是外键冲突，业务层没翻译。

**更危险的是反向**：如果开发为了"修好删除功能"随手加了 `ON DELETE CASCADE`，删一个适配器会**连带删掉所有历史评测记录和报告**——历史分数直接消失。

**必须逐个声明**（下表是建议值）：

| 子表.外键 | 建议策略 | 理由 |
|---|---|---|
| `adapter.system_id` | `CASCADE` | 系统删了，其下适配器无意义 |
| `adapter_probe.adapter_id` | `CASCADE` | 同上 |
| `question.dataset_id` | `CASCADE` | 数据集版本删了，题目无意义 |
| **`eval_run.adapter_id`** | **`SET NULL`** | **删适配器不能毁掉历史批次** |
| **`eval_run_dataset.dataset_version_id`** | **`RESTRICT`** | **参与过评测的版本不许删** |
| `run_log.run_id` | `CASCADE` | 批次删了日志无意义 |
| `question_result.run_id` | `CASCADE` | 同上 |
| **`report.system_id`** | **`SET NULL`** | **报告是独立资产，要保留** |
| `report_run.run_id` | `CASCADE` | 关联删了无意义 |
| `evalagent_change_order.loop_id` | `SET NULL` | 审批痕迹要保留 |

**注意 `eval_run.adapter_id` 用 `SET NULL` 的连带问题**：

置空后，这条评测记录就不知道是哪个适配器跑的了。所以**必须加快照字段**：

```sql
ALTER TABLE eval_run ADD COLUMN adapter_name_snapshot VARCHAR(128);
```

这一条我在自己的设计里加了（`adapter_code_snapshot` + `adapter_name_snapshot`），附件里没有。

## 2.3 P0-3：零 CHECK 约束 —— 枚举值随便填

**实测：0 个 `CHECK`。**

所有 `VARCHAR(16)`、`VARCHAR(32)` 的状态字段，**填什么都行**：

```sql
status VARCHAR(16),          -- 可以填 'running'，也可以填 'runnning'、'RUNNING'、'随便'
access_mode VARCHAR(16),     -- 可以填 'whitebox'，也可以填 '白盒'、'WHITE'
risk_level VARCHAR(16),      -- 可以填 'high'，也可以填 'H'
```

**这不是理论风险**。实际情况会是：

- 前端传 `'WhiteBox'`，后端存进去，查询 `WHERE access_mode='whitebox'` **查不到**
- 两个开发者分别写 `'success'` 和 `'succeeded'`，数据分裂成两半
- 报表统计 `GROUP BY status`，出来七八个从没设计过的状态

**必须补的 CHECK**（每个枚举字段一个）：

```sql
ALTER TABLE adapter ADD CONSTRAINT ck_adapter_mode
  CHECK (access_mode IN ('blackbox','greybox','whitebox'));

ALTER TABLE eval_run ADD CONSTRAINT ck_eval_run_status
  CHECK (status IN ('queued','running','paused','completed','failed','partial'));

ALTER TABLE eval_run ADD CONSTRAINT ck_eval_run_level
  CHECK (level IN ('T0','T1','T2','T3'));

ALTER TABLE question ADD CONSTRAINT ck_question_answerability
  CHECK (answerability IN ('answerable','unanswerable_missing','unanswerable_expired'));

ALTER TABLE anomaly_event ADD CONSTRAINT ck_event_attribution
  CHECK (attribution_class IS NULL OR
         attribution_class IN ('data','retrieval','extraction','config'));

ALTER TABLE evalagent_change_order ADD CONSTRAINT ck_change_risk
  CHECK (risk_level IN ('high','medium','low'));
-- ... 共约 40 个枚举字段需要补
```

## 2.4 P0-4：零 UNIQUE 约束 —— 业务编号可以重复

**实测：0 个 UNIQUE。**

```sql
batch_no VARCHAR(64),        -- 两个批次可以叫同一个号
report_no VARCHAR(64),       -- 两份报告可以同名
code VARCHAR(64),            -- 两个指标可以同编码
change_no VARCHAR(64),       -- 两张变更单可以同号
```

**后果**：

- 用户查 `RUN-20260929-0142`，**返回两条不同的记录**，不知道该看哪个
- 报告按编号下载，**下到的是另一份**
- 数据迁移时重复导入，**造出重复编号**，事后无法分辨哪些是脏数据

**必须补**：

```sql
ALTER TABLE eval_run ADD CONSTRAINT uq_eval_run_batch_no UNIQUE (batch_no);
ALTER TABLE report ADD CONSTRAINT uq_report_no UNIQUE (report_no);
ALTER TABLE metric_definition ADD CONSTRAINT uq_metric_code UNIQUE (code);
ALTER TABLE evalagent_change_order ADD CONSTRAINT uq_change_no UNIQUE (change_no);
ALTER TABLE dataset ADD CONSTRAINT uq_dataset_code UNIQUE (code);
ALTER TABLE dataset_version ADD CONSTRAINT uq_dataset_version UNIQUE (dataset_id, version);
ALTER TABLE question ADD CONSTRAINT uq_question_code UNIQUE (dataset_id, code);
ALTER TABLE evalagent_loop ADD CONSTRAINT uq_loop_no UNIQUE (loop_no);
```

## 2.5 P0-5：96.6% 字段可空 —— 空值语义没人定义

**实测：234 个字段，只有 8 个 NOT NULL，且全是联合主键成员。**

看几个典型：

```sql
CREATE TABLE eval_run (
  id BIGSERIAL,
  task_id BIGINT,          -- 可以为空：这次评测属于哪个任务？
  system_id BIGINT,        -- 可以为空：哪个系统？
  adapter_id BIGINT,       -- 可以为空：哪个适配器？
  batch_no VARCHAR(64),    -- 可以为空：批次号都没有？
  status VARCHAR(16),      -- 可以为空：状态是啥？
  ...
);
```

**一条 `eval_run` 记录，系统、适配器、批次号、状态全都可以为空。** 这样的记录存在有什么意义？

**必须补的 NOT NULL**（每个表挑关键字段）：

```sql
ALTER TABLE eval_run ALTER COLUMN batch_no SET NOT NULL;
ALTER TABLE eval_run ALTER COLUMN system_id SET NOT NULL;
ALTER TABLE eval_run ALTER COLUMN adapter_id SET NOT NULL;
ALTER TABLE eval_run ALTER COLUMN status SET NOT NULL;
ALTER TABLE eval_run ALTER COLUMN level SET NOT NULL;
-- 每张表都过一遍
```

**判断标准**：这个字段为空时，这条记录还有业务意义吗？**没有就必须 NOT NULL。**

---

# 3. 业务建模问题（P1：影响功能正确性）

## 3.1 P1-1：题目原文直接入库 —— 泄漏面扩大

**附件原文**：

```sql
CREATE TABLE question (
  ...
  content TEXT,              -- ← 题目原文
  standard_answer TEXT,      -- ← 标准答案
  ...
);
```

**问题**：把题目原文和标准答案存进数据库。

**为什么这是问题**：

数据库文件会被备份、被拷贝、被开发拉到本地。**题目原文一入库，泄漏面就从"隔离仓"扩大到了"每一份数据库备份"**。

而这个项目的核心纪律之一是「评测集物理隔离防泄漏」——题目进了被测知识库，等于考前把答案发进考场。虽然数据库本身不等于被测库，但**备份管理远比文件隔离松散**。

**建议**：

```sql
-- 改为存摘要 + 预览
question_digest    VARCHAR(64) NOT NULL,   -- SHA-256
question_preview   VARCHAR(200),           -- 前 120 字，仅供列表展示
-- 原文与标准答案存在隔离仓 JSONL，通过 file_offset 定位
file_offset        INT,
```

**附带收益**：`question_digest` 还能用于去重和防泄漏检测（装载时拿哈希比被测索引）。

## 3.2 P1-2：缺轨（track）字段 —— 双轨纪律无处落地

**实测：全文 0 处 `track` / `PUBLIC` / `PRIVATE`。**

但产品有一条约定的纪律：**双轨语料体系**——官方轨（公开语料）与私有轨（被测系统语料）必须物理隔离、独立报告、不得合并总分。

**现状**：`dataset` 表只有 `capability_domain`，没有任何字段能区分这个数据集属于哪一轨。

**后果**：

- 无法实现「官方轨固定不动，不许原地换血」
- 无法实现「混有私有即私有」的整集归属判定
- 无法在查询层保证两轨不合并

**建议**：

```sql
ALTER TABLE dataset ADD COLUMN track VARCHAR(8) NOT NULL DEFAULT 'PRIVATE'
  CHECK (track IN ('PUBLIC','PRIVATE'));

-- 官方轨版本锁死
ALTER TABLE dataset_version ADD COLUMN version_locked SMALLINT NOT NULL DEFAULT 0
  CHECK (version_locked IN (0,1));

-- 语料轨类型
ALTER TABLE corpus ADD COLUMN kind VARCHAR(16) NOT NULL
  CHECK (kind IN ('public','business'));
```

**`corpus` 表的 `type` 字段**值得确认一下：附件里是 `type VARCHAR(16)`，如果它的语义就是 public/business，那只是命名不同，补个 CHECK 即可；如果语义是别的（如 pdf/word），那就确实缺了轨字段。

## 3.3 P1-3：缺状态灯（status_light）—— 无法表达"绿黄红"

**实测：`run_metric` 表里没有 `status_light`，也没有 `green`/`yellow`/`red` 相关字段。**

**附件的 `run_metric`**：

```sql
CREATE TABLE run_metric (
  run_id, metric_id,
  status VARCHAR(16),        -- 这是"计算状态"（pending/running/done），不是状态灯
  score NUMERIC(10,4),
  score_ci_lower, score_ci_upper,
  sample_count, failed_count,
  ...
);
```

**缺的是什么**：产品里每个指标都要显示**绿/黄/红/趋势/N/A** 五种灯。这个判定规则是：

- 绿 = 达标 **且** CI 下限 ≥ 目标 − 5pp
- 黄 = CI **覆盖**目标线
- 红 = CI 上限 < 目标 − 5pp
- 趋势 = 趋势项不出灯
- N/A = 测不了

**没有这个字段，前端只能自己算灯色**。而这套规则涉及目标线、容差、置信区间三者，前端算必然各写各的——**真出现两个页面同一指标不同颜色，用户对整个系统就失去信任了。**

**建议**：

```sql
ALTER TABLE run_metric ADD COLUMN status_light VARCHAR(8) NOT NULL DEFAULT 'na'
  CHECK (status_light IN ('green','yellow','red','trend','na'));
ALTER TABLE run_metric ADD COLUMN light_reason TEXT;
ALTER TABLE run_metric ADD COLUMN na_reason TEXT;
ALTER TABLE run_metric ADD COLUMN na_recover_hint TEXT;

-- N/A 必须带原因（把界面要求变成数据库约束）
ALTER TABLE run_metric ADD CONSTRAINT ck_na_has_reason
  CHECK (status_light != 'na' OR na_reason IS NOT NULL);
```

**最后那条 CHECK 的价值**：把「N/A 必须说人话」从文档要求变成数据库强制。想存一个没原因的 N/A，数据库直接拒绝。

## 3.4 P1-4：目标线写死在指标表 —— 无法按系统/时间区分

**附件**：

```sql
CREATE TABLE metric_definition (
  target_line NUMERIC(10,4),   -- 目标线写在指标定义里
  higher_is_better SMALLINT,
  ...
);
```

**问题**：目标线成了指标的**固定属性**。

**但实际情况是**：

- 不同被测系统的目标线可能不同（老系统 vs 新系统）
- 目标线会随时间调整（首版 vs 校准后）
- 历史报告要按**当时的**阈值判定

**后果**：改一次目标线，**所有历史报告的灯色都会跟着变**——昨天还是绿灯，今天变红灯，用户会以为系统出了问题。

**建议**：目标线独立成表：

```sql
CREATE TABLE metric_target (
  id, metric_id,
  system_id BIGINT,              -- NULL 表示全局默认
  target_value NUMERIC(10,4) NOT NULL,
  target_relation VARCHAR(8) NOT NULL CHECK (target_relation IN ('gte','lte','eq')),
  tolerance_pp NUMERIC(6,4) NOT NULL DEFAULT 0.05,
  baseline_ref NUMERIC(10,4),
  effective_from TIMESTAMPTZ NOT NULL,
  effective_to TIMESTAMPTZ        -- NULL 表示长期有效
);
```

**关键在 `effective_from/to`**：有了时间区间，历史报告能按当时阈值判定，不会因为今天改了阈值就让昨天的绿灯变红。

---

# 4. 结构性问题（P2：增加维护成本）

## 4.1 P2-1：`eval_task` 与 `eval_run` 职责重叠

**附件有两张表**：

```sql
CREATE TABLE eval_task (
  id, system_id, adapter_id,
  name VARCHAR(128),
  level VARCHAR(4),
  report_format VARCHAR(16),
  status VARCHAR(16),
  ...
);

CREATE TABLE eval_run (
  id, task_id,                  -- ← 引用 task
  system_id, adapter_id,        -- ← 又存了一遍
  batch_no, mode, level, status, -- ← 又存了一遍
  ...
);
```

**问题**：`system_id`、`adapter_id`、`level`、`status` 在两张表里都有。

**这带来了最经典的一致性问题**：改了 `eval_task.level`，`eval_run.level` 不会自动跟着变。于是同一次评测，任务表说 T1，运行表说 T2，**报表该信哪个？**

**两种收敛方式**：

| 方案 | 做法 | 适用 |
|---|---|---|
| **甲** | 合并成一张 `run` 表 | 如果 `eval_task` 没有"多次运行"的语义 |
| **乙** | `eval_run` 只保留 `task_id`，其余字段从 task 读 | 如果 task 是可复用的"评测配置模板" |

**我倾向甲**：从产品界面看，"新增评测"就是创建一次运行，没有"先建模板再运行"的动作。`eval_task` 可能是 ER 图阶段多画的。

**但如果 `eval_task` 确实有独立语义**（比如它承载"评测计划"，一个计划可以定时多次跑），那就是方案乙，且 `eval_run` 必须删掉重复字段。

## 4.2 P2-2：`eval_run_dataset.dataset_id` 没有外键

**附件原文**：

```sql
CREATE TABLE eval_run_dataset (
  run_id BIGINT NOT NULL,
  dataset_id BIGINT NOT NULL,          -- ← 这个字段
  dataset_version_id BIGINT,
  PRIMARY KEY (run_id, dataset_id)
);

-- 外键只有两个
ALTER TABLE eval_run_dataset ADD CONSTRAINT ... FOREIGN KEY (run_id) REFERENCES eval_run (id);
ALTER TABLE eval_run_dataset ADD CONSTRAINT ... FOREIGN KEY (dataset_version_id) REFERENCES dataset_version (id);
-- dataset_id 没有对应外键
```

**问题**：`dataset_id` 是个孤儿字段，可以填任意值。

**后果**：能插进一个 `dataset_id=99999` 的关联记录，而那个数据集根本不存在。

**建议**：要么补外键，要么删掉这个字段（`dataset_version_id` 已经能反推出 `dataset_id`）。

**更推荐删掉**：既然已经有了 `dataset_version_id`，`dataset_id` 就是冗余，冗余字段迟早会不一致。

## 4.3 P2-3：缺三张关键表

对比业务需求，附件缺这三张：

| 缺的表 | 为什么需要 | 不做的后果 |
|---|---|---|
| **探针调用明细**（`probe_call`） | 统计探针成功率、延迟分位、超时率 | 适配器卡片的"成功率 99.4%""p50 214ms"**算不出来**；降级判定（超时率 >1.5%）**无法执行** |
| **证据表**（`evidence`） | 报告里的证据链可点击展开 | 产品里 `EVT-2078`、`E1`、`E2` 这些证据编号**点不开**，只能看编号猜内容 |
| **会签记录表**（`change_approval`） | 高风险变更单的双人会签逐人追踪 | 只能在 `change_order` 上存一个 `approver_id`，**存不下两个人**，也查不了"谁还没签" |

**第 3 条最要命**：附件 `evalagent_change_order` 只有一个 `approver_id`：

```sql
approver_id BIGINT,
approved_at TIMESTAMPTZ,
```

而产品明确要求：**高风险变更单必须双人会签，且第一/第二审批人不能相同**。一个字段装不下两个人。

## 4.4 P2-4：`question_result` 用 JSONB 存了过多结构

**附件**：

```sql
CREATE TABLE question_result (
  id, run_id, metric_id, question_id, dataset_version_id,
  verdict VARCHAR(16),
  score, confidence, latency_ms, error_message,
  request_payload JSONB,        -- ← 完整请求
  response_payload JSONB,       -- ← 完整响应
  retrieved_evidence JSONB,     -- ← 检索到的证据
  judge_detail JSONB,           -- ← 判分详情
  ...
);
```

**问题**：四个 JSONB 字段，每个都可能存很大的内容。

**具体风险**：

1. **存储膨胀**：2,000 万行 × 每行几十 KB 的 JSON = **数百 GB**。SQLite 下这会直接让数据库文件过大难以备份
2. **脱敏困难**：`response_payload` 里的完整响应可能含手机号、身份证——**JSONB 内部的字段脱敏需要在应用层遍历，很容易漏**
3. **无法查询**：想按"某类失败原因"统计，得遍历所有 JSONB

**建议**：

| 字段 | 处置 |
|---|---|
| `request_payload` / `response_payload` | **移到文件系统**，库里只存 `payload_ref`（路径）+ `payload_digest`（哈希） |
| `retrieved_evidence` | 只保留摘要（前 N 条 doc_id + score），完整内容进文件 |
| `judge_detail` | 保留（通常不大），但**入库前必须脱敏** |

**这条和 3.1 是同一个原则**：**大块内容进文件，数据库只存索引与摘要。**

---

# 5. 逐表对照（附件的 25 表 vs 我的 25 表）

## 5.1 一一对应关系

| 附件表 | 我的表 | 差异说明 |
|---|---|---|
| `app_user` | （无） | 我按二期处理，附件已画出 |
| `tested_system` | `system` | 名称不同，字段基本对应 |
| `adapter` | `adapter` | 附件用 `endpoint_config JSONB`，我用 `endpoint TEXT` + `token_ref` |
| `adapter_probe` | `adapter_probe_health` | **附件是"当前状态"，我是"时序快照"** |
| `corpus` | `corpus` | 附件缺 `kind`（public/business）与 `commercial_ok` |
| `dataset` | `dataset` | **附件缺 `track`**；附件把版本拆出去了 |
| `dataset_version` | （合并进 `dataset`） | **附件这种拆分更规范，我认同** |
| `dataset_change_log` | `dataset_changelog` | 附件缺 `change_type`（patch/minor/major）与 `swap_ratio` |
| `question` | `dataset_case` | **附件存原文，我只存摘要** |
| `question_source` | （合并进 `dataset_case`） | **附件这种拆分更灵活** |
| `dataset_version_question` | （无） | **附件有 `membership_status`，我的设计缺失，值得补** |
| `metric_definition` | `metric_definition` | 附件缺 `layer`（M1/M2/M3）、`trigger_levels`、`is_trend_only` |
| （无） | `metric_target` | **附件把目标线写死在 metric_definition 里** |
| `eval_task` | （无） | **我认为是多余的一层**，见 4.1 |
| `eval_run` | `run` | 附件缺 `llm_call_count/limit`、`waiting_reason`、适配器快照 |
| `eval_run_dataset` | `run_dataset` | 附件缺 `case_total/case_done/status` |
| `run_log` | `run_log` | 附件缺 `seq`（增量拉取游标）与 `probe` 字段 |
| `run_metric` | `run_metric` | **附件缺 `status_light`**、缺 `caliber_json`（口径声明） |
| `question_result` | `case_result` | 附件用 4 个 JSONB 存大块内容，我只存摘要 |
| （无） | `probe_call` | **附件完全没有** |
| `anomaly_event` | `event` | 附件缺 `verification_run_id`（无复测不可关闭） |
| `report` | `report` | 附件缺 `exit_code`（R1 的 CI 契约）、`review_status`（R6 双审） |
| `report_run` | `report_evidence` | **用途不同**：附件关联"报告↔批次"，我关联"报告↔证据" |
| （无） | `evidence` | **附件完全没有** |
| `evalagent_loop` | `evolution_loop` | 附件有 `benefit_pp`/`conclusion`，我把它们拆到 archive |
| `evalagent_change_order` | `change_request` | **附件缺四要素的强制标记**、缺 `required_approvals` |
| `evalagent_activity` | （合并进 `run_log`） | **附件把 Agent 活动单独成表，粒度更细，可考虑保留** |
| `evalagent_archive` | `evolution_archive` | 基本对应 |
| （无） | `change_approval` | **附件完全没有**（会签无处存） |

## 5.2 差异归类统计

| 类别 | 数量 | 具体 |
|---|---|---|
| **附件更优，我建议采纳** | 3 | `dataset_version` 拆表、`question_source` 拆表、`dataset_version_question.membership_status`、`evalagent_activity` 独立表 |
| **附件缺失，必须补** | 8 | track、status_light、exit_code、verification_run_id、review_status、llm 配额三件套、口径声明、seq 游标 |
| **附件多余，建议删** | 2 | `eval_task`（职责重叠）、`eval_run_dataset.dataset_id`（冗余孤儿） |
| **附件整表缺失** | 3 | `probe_call`、`evidence`、`change_approval` |
| **设计取向不同（需决策）** | 2 | 题目原文是否入库、JSONB 大块内容是否外置 |

---

# 6. 修改优先级与工作量

## 6.1 P0 必改项（不做不能上线）

| # | 问题 | 修改动作 | 工作量 |
|---|---|---|---|
| 1 | 零索引 | 补 37 个外键索引 + 15 个查询索引 | **1.5 人日** |
| 2 | 零 ON DELETE | 逐个声明删除策略（37 个） | **1 人日** |
| 3 | 零 CHECK | 补约 40 个枚举 CHECK | **1 人日** |
| 4 | 零 UNIQUE | 补 8 个业务编号唯一约束 | **0.3 人日** |
| 5 | 96.6% 可空 | 逐表梳理关键字段补 NOT NULL | **1 人日** |

**P0 合计约 4.8 人日。**

## 6.2 P1 必改项（影响功能正确性）

| # | 问题 | 修改动作 | 工作量 |
|---|---|---|---|
| 6 | 题目原文入库 | 改为摘要 + 文件引用 | **1 人日**（含迁移） |
| 7 | 缺 track | 补 track 字段 + 轨匹配约束 | **0.5 人日** |
| 8 | 缺 status_light | 补 4 个字段 + 判定逻辑落库 | **0.5 人日** |
| 9 | 目标线写死 | 拆 `metric_target` 表 | **0.5 人日** |

**P1 合计约 2.5 人日。**

## 6.3 P2 建议改（降低维护成本）

| # | 问题 | 工作量 |
|---|---|---|
| 10 | `eval_task` 职责重叠 | 0.5 人日（需先决策合并/简化） |
| 11 | `dataset_id` 孤儿外键 | 0.2 人日 |
| 12 | 补三张缺失表 | 1 人日 |
| 13 | JSONB 大块外置 | 1 人日 |

**P2 合计约 2.7 人日。**

## 6.4 总计

| 优先级 | 工作量 |
|---|---|
| P0 | 4.8 人日 |
| P1 | 2.5 人日 |
| P2 | 2.7 人日 |
| **合计** | **约 10 人日** |

**如果只做 P0（能上线的最小集）：约 5 人日。**

---

# 7. 我的建议

## 7.1 立刻做（本周内）

**先补 P0 的 5 项。** 理由：

这 5 项都是**纯增量修改**，不改表结构、不动业务逻辑，风险最低但收益最大。而且越晚补成本越高——**数据进去了再补 UNIQUE/CHECK，要先清洗脏数据**。

## 7.2 上线前必做

P1 的 4 项。特别是 **3.1 题目原文外置** 和 **3.2 补 track**——这两个直接关系到产品的核心纪律（防泄漏、双轨隔离），**不能等**。

## 7.3 可以排期

P2 的三项。`eval_task` 的处理需要你先决策（合并还是简化），其余两项是优化。

## 7.4 需要你决策的两件事

| # | 决策点 | 选项 |
|---|---|---|
| **1** | `eval_task` 保留还是合并进 `eval_run` | 甲：合并（我倾向）／乙：保留但删 `eval_run` 的重复字段 |
| **2** | 题目原文与 JSONB 大块内容是否外置 | 甲：全部外置到文件（我倾向）／乙：保留在库但加密 / 丙：维持现状 |

---

# 8. 一句话总结

**这份 ER 图把"有哪些东西"画得很全，但没画"这些东西之间不能怎样"。**

表结构是骨骼，约束是免疫系统。**骨骼画对了能站起来，但没有免疫系统，任何一次脏数据写入都会让它长期带病运行**——而且往往是在数据量上来、业务跑起来之后才被发现，那时修复成本是现在的十倍。

**先补 P0 那 5 项，5 人日，能让这套 schema 从"图纸"变成"能用"。**

---

# 文档信息

| 版本 | 日期 | 评审人 | 备注 |
|---|---|---|---|
| v1.0 | 2026-10-26 | maiya | 初版：对附件 25 表 ER 图逐项评审，识别 P0 问题 5 项、P1 问题 4 项、P2 问题 4 项；与《数据库设计说明书_SQLite》v1.0 逐表对照 |
