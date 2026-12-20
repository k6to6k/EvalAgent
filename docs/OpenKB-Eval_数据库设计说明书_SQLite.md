# OpenKB-Eval 数据库设计说明书（SQLite）

> 文档类型：数据库设计说明书｜版本：v1.1｜日期：2026-10-26｜编制：maiya
> 数据库选型：**SQLite 3.38+（WAL 模式）**
> 依据：《Web 管理端接口设计说明书》10 个资源域、《产品需求文档（PRD）》22 页字段、《知识库自我测评体系设计方案》指标矩阵、《评测集与金标准规范》、《适配器协议规范》
> 读者对象：后端开发、DBA、测试、运维、外包验收

---

# 1. 设计依据与范围

## 1.1 这份设计从哪来

数据库不是凭空设计的。这份文档的每张表，都能追溯到具体的业务来源：

| 依据文档 | 提供了什么 | 落到哪几张表 |
|---|---|---|
| **接口设计说明书 §3.2** | 10 个资源域的主键形态与关键字段 | 全部表骨架 |
| **PRD 22 页** | 页面上的字段、状态枚举、筛选维度 | 状态字段、枚举值、查询索引 |
| **设计方案 §3** | 12 项指标、M1/M2/M3 分层、状态灯判定规则 | `metric_definition` / `metric_target` |
| **评测集与金标准规范** | 数据集 / 用例 / gold / 版本 / changelog | `dataset` / `dataset_case` / `dataset_changelog` |
| **适配器协议规范** | 四探针、能力协商、conformance 用例 | `adapter` / `adapter_conformance` |
| **原型 HTML** | 实际展示的数据结构（校验用） | 全部表字段 |

## 1.2 设计范围

| 范围 | 说明 |
|---|---|
| ✅ **包含** | 评测平台自身业务数据：系统、适配器、数据集、评测批次、指标结果、报告、事件、进化闭环 |
| ❌ **不包含** | 被测系统内部数据（那是被测方的库，平台只通过探针读写） |
| ❌ **不包含** | 评测集正文（题目原文以文件形式存于隔离仓，库里只存索引与元数据，见 2.4 节） |
| ❌ **不包含** | 用户与权限表（第二期，本期单角色，见 2.5 节） |

## 1.3 一句话定位

**这是一个"评测结果库"：它记录每次评测发生了什么、算出了什么、为什么会这样、后来改了什么、改完有没有效。**

---

# 2. SQLite 选型说明与类型约定

## 2.1 为什么选 SQLite

| 理由 | 说明 |
|---|---|
| **零运维** | 开源工具的用户不会为了跑一次评测先装 MySQL |
| **可携带** | 整个结果库就是一个 `.db` 文件，`cp` 一下就完成备份与分享 |
| **够用** | 单批次 2,200 个评测单元，结果表在十万行量级，SQLite 毫无压力 |
| **事务可靠** | WAL 模式下 ACID 完整，断电不丢数据 |

**边界**：并发多写入是 SQLite 的短板。**本期为单机单用户场景，无压力**；若将来做多租户（二期），应换 PostgreSQL，届时表结构基本可平移。

## 2.2 五条类型约定（全库统一）

SQLite 的类型系统与 MySQL 不同，只有 5 种存储类。为保证一致性，全库统一按下表使用：

| 业务语义 | SQLite 存储类型 | 约定 |
|---|---|---|
| **主键 id** | `INTEGER PRIMARY KEY AUTOINCREMENT` | 内部外键用，不对外暴露 |
| **业务编号** | `TEXT` | 如 `RUN-20260929-0142`，唯一索引 |
| **字符串** | `TEXT` | 长度约束靠应用层 + `CHECK` |
| **整数 / 计数** | `INTEGER` | |
| **小数 / 比例** | `REAL` | 比例类**存小数**（0.861），不存百分数 |
| **布尔** | `INTEGER` | **只能存 0 或 1**，加 `CHECK (x IN (0,1))` |
| **日期时间** | `TEXT` | **ISO 8601 带时区**，如 `2026-10-23T09:17:36+08:00` |
| **JSON 结构** | `TEXT` | 存 JSON 字符串，用 `json_extract()` 查询 |
| **枚举** | `TEXT` | 加 `CHECK (x IN (...))` 白名单 |

### 为什么时间用 TEXT 而不是 INTEGER 时间戳

| 方案 | 可读性 | 排序 | 时区 |
|---|---|---|---|
| INTEGER 时间戳 | ❌ 要转换才知道是哪天 | ✅ | ❌ 丢失原时区 |
| **TEXT ISO 8601** | ✅ 直接看 | ✅ 字典序即时间序 | ✅ 完整保留 |

**选 TEXT**：这是一个给人看的库，报告和排障时经常直接查库，能直接读懂时间比省几个字节重要。

### 为什么 JSON 字段不拆表

`gold_doc_ids`、`source_meta`、`capability_manifest` 这些结构，**查询时几乎从不按内部字段过滤**，只在读取时整体取出使用。拆成关联表会让写入变复杂、读取要多次 JOIN，得不偿失。

**例外**：如果将来需要按 `source_meta.uri` 检索，再单独加 `TEXT` 冗余列 + 索引，不动 JSON 本身。

## 2.3 主键策略：业务编号 + 内部自增双键

```sql
CREATE TABLE run (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,   -- 内部外键用
    run_code   TEXT NOT NULL UNIQUE,                 -- 业务编号，人看的
    ...
);
```

| 键 | 用途 | 例子 |
|---|---|---|
| `id` | 所有外键关联都用它 | `42` |
| `*_code` | 界面显示、日志、用户输入 | `RUN-20260929-0142` |

**为什么不只用业务编号做主键**：业务编号是 TEXT，做主键会让所有关联表的索引变大、JOIN 变慢。用 INTEGER 自增做主键，业务编号加唯一索引，两全。

## 2.4 评测集正文不入库（关键设计）

**题目原文、gold 文档全文存在文件系统（隔离仓），数据库只存索引与元数据。**

| 项 | 存哪 | 为什么 |
|---|---|---|
| 题目原文、gold 内容 | **文件**（JSONL，按版本目录化） | 可 git 管理、可 diff、可分发；且防泄漏要求物理隔离 |
| 题目索引、标注状态、版本 | **数据库** | 需要频繁查询、筛选、统计 |

**这是硬约束**：数据库文件可能被备份、被拷贝出去，**题目原文落库就等于泄漏面扩大**。

## 2.5 用户与权限表不在本期

本期单角色单用户，所有操作者统一记为 `operator`（TEXT 字段）。二期接入登录后，再加 `user` / `role` / `permission` 三张表，现有表增加 `operator_id` 外键即可，**不影响现有结构**。

---

# 3. 概念模型与 ER 图

## 3.1 一句话业务主线

```
接入系统 → 配置适配器 → 准备考卷 → 跑评测 → 出指标 → 生成报告
                                          ↓
                              发现劣化 → 立案 → 归因 → 提案 → 审批 → 复测验证
```

数据库就是围着这条主线建的。

## 3.2 ER 关系图

```
┌─────────────┐
│  system     │ 被测系统
└──────┬──────┘
       │ 1:N
┌──────▼──────────┐        ┌─────────────────────┐
│  adapter        │1───N──►│ adapter_conformance │ 一致性用例
└──────┬──────────┘        └─────────────────────┘
       │                   ┌─────────────────────┐
       │            1───N──►│ adapter_probe_health│ 健康度
       │                   └─────────────────────┘
       │ 1:N
┌──────▼──────┐
│    run      │ 评测批次  ◄──────┐
└──┬───┬───┬──┘                  │
   │   │   │                     │
   │   │   └──────N:M────►┌──────────┐
   │   │                 │ dataset  │ 数据集（12 个）
   │   │                 └────┬─────┘
   │   │                      │ 1:N
   │   │                 ┌────▼─────────┐
   │   │                 │ dataset_case │ 题目（索引，非原文）
   │   │                 └────┬─────────┘
   │   │                      │
   │   └──►┌──────────┐       │
   │       │run_metric│◄──────┘ (按 metric_code 关联定义)
   │       └────┬─────┘
   │            │
   │            └──►┌──────────────────┐
   │                │ metric_definition│ 指标注册表
   │                └────────┬─────────┘
   │                         │ 1:N
   │                ┌────────▼────────┐
   │                │  metric_target  │ 目标线配置
   │                └─────────────────┘
   │
   ├──►┌────────────┐
   │   │ case_result│ 逐题结果 ──►┌────────────┐
   │   └────────────┘             │ probe_call │ 探针往返
   │                              └────────────┘
   │
   ├──►┌──────────┐
   │   │  run_log │ 运行日志
   │   └──────────┘
   │
   └──►┌──────────┐      ┌────────────────┐
       │  report  │──N──►│ report_evidence│ 证据链
       └──────────┘      └────────────────┘

┌──────────┐        ┌────────────────┐      ┌───────────────┐
│  event   │───N───►│ evolution_loop │──N──►│change_request │
│ 异常事件 │        │ 五阶段循环      │      │  变更单        │
└──────────┘        └───────┬────────┘      └───────┬───────┘
                            │ 1:N                   │ 1:N
                    ┌───────▼────────┐      ┌───────▼────────┐
                    │evolution_archive│      │change_approval │
                    │   进化档案      │      │   会签记录      │
                    └────────────────┘      └────────────────┘
```

## 3.3 三组关系的性质说明

### 关系组一：系统 → 适配器 → 评测批次

**一对多，且不可逆。**

一个被测系统可以有多个适配器（如 SKS 白盒 + SKS 灰盒各一个），但一个适配器只属于一个系统。

**关键约束**：删除适配器时，历史 `run` **不级联删除**。原因是 `run` 上有报告、有指标结果，删了等于毁掉历史证据。所以 `run.adapter_id` 用 `ON DELETE SET NULL`，同时保留 `adapter_code_snapshot` 字段存删除时的编号。

### 关系组二：批次 ↔ 数据集

**多对多，通过 `run_dataset` 中间表。**

一次评测可以跑多个数据集（如 T1 例行同时跑 QA-D1/D2/D3），一个数据集也参与多次评测。

**关键设计**：中间表不只存关联，还要存**该数据集在那次评测中用的版本号**——因为数据集会升级，必须能回答"这次跑的是哪个版本的卷子"。

### 关系组三：事件 → 循环 → 变更单

**一对多链式，且每层都有状态机。**

```
event（劣化事件）
  └─► evolution_loop（一次五阶段循环）── 一个事件可能触发多轮循环
        └─► change_request（循环产出的变更提案）── 一次循环可能产出多个提案
              └─► change_approval（每个提案的会签记录）── 高风险需两人
```

**为什么变更单要独立表而不是塞进循环的 JSON 字段**：变更单有独立的审批状态机（待批 / 部分批准 / 已批准 / 已驳回 / 已回滚），还要做会签记录的逐人追踪，塞进 JSON 无法查询"谁还没签"。

---

# 4. 表清单总览

## 4.1 25 张表，分 8 个域

| # | 域名 | 表名 | 中文名 | 用途 | 预估量级 |
|---|---|---|---|---|---|
| 1 | 系统适配 | `system` | 被测系统 | 被测知识库主体 | < 100 |
| 2 | 系统适配 | `adapter` | 适配器 | 对接配置与探针能力 | < 300 |
| 3 | 系统适配 | `adapter_conformance` | 一致性用例 | conformance 逐条结果 | < 万 |
| 4 | 系统适配 | `adapter_probe_health` | 探针健康度 | 探针成功率与延迟快照 | < 10 万 |
| 5 | 语料题库 | `corpus` | 语料源 | 出题原料 | < 千 |
| 6 | 语料题库 | `dataset` | 数据集 | 12 个考卷 | 12 条 / 版本 |
| 7 | 语料题库 | `dataset_case` | 题目索引 | 每题一行（不含原文） | < 10 万 |
| 8 | 语料题库 | `dataset_changelog` | 题库版本流水 | 版本变更记录 | < 千 |
| 9 | 语料题库 | `dataset_annotation` | 标注记录 | 逐题标注历史 | < 50 万 |
| 10 | 评测运行 | `run` | 评测批次 | 一次评测 | < 万 |
| 11 | 评测运行 | `run_dataset` | 批次-数据集 | 多对多关联 + 版本 | < 10 万 |
| 12 | 评测运行 | `run_log` | 运行日志 | 执行流水 | < 千万 |
| 13 | 指标 | `metric_definition` | 指标注册表 | 五要素定义 | < 50 |
| 14 | 指标 | `metric_target` | 目标线 | 按系统/级别设目标 | < 千 |
| 15 | 指标 | `run_metric` | 指标结果 | 每批次每指标一行 | < 50 万 |
| 16 | 用例结果 | `case_result` | 逐题结果 | 每题判定 | < 千万 |
| 17 | 用例结果 | `probe_call` | 探针往返 | 性能与错误追踪 | < 千万 |
| 18 | 用例结果 | `evidence` | 证据 | 报告证据链 | < 10 万 |
| 19 | 报告 | `report` | 报告 | R1–R6 | < 万 |
| 20 | 报告 | `report_evidence` | 报告证据关联 | 报告引用哪些证据 | < 10 万 |
| 21 | 异常进化 | `event` | 异常事件 | 指标越阈 | < 万 |
| 22 | 异常进化 | `evolution_loop` | 进化循环 | 五阶段 | < 千 |
| 23 | 异常进化 | `evolution_archive` | 进化档案 | 闭环结果 | < 千 |
| 24 | 异常进化 | `change_request` | 变更单 | 待审批提案 | < 千 |
| 25 | 异常进化 | `change_approval` | 会签记录 | 逐人审批 | < 千 |

> 量级按"单系统连续运行 3 年、每周一次 T1 + 每次提交一次 T0"估算。

## 4.2 表中的大小表分层

设计上刻意区分了两类表，**处理策略不同**：

| 类别 | 表 | 特点 | 策略 |
|---|---|---|---|
| **配置类（小而稳）** | system、adapter、corpus、dataset、metric_definition、metric_target | 几千行以内，变动少 | 直接查，无需优化 |
| **事实类（大而增）** | run_log、case_result、probe_call | 千万级，只增不减 | 分区策略 + 归档（见 8.3 节） |

**为什么要提前分层**：`case_result` 按每批 2,200 题、每月 50 批算，一年就是 130 万行，三年 400 万。如果不提前规划归档，两年后查询会明显变慢。

---

# 5. 表结构详细定义

> 每个表统一按「表说明 → 字段定义 → 索引约束 → 使用场景」四段展开。

## 5.1 system — 被测系统

### 表说明

**存什么**：被测知识库的主体记录。一个系统可以有多个适配器。

**谁产生**：用户在「适配器管理」页点「接入被测系统」时创建。

**谁使用**：适配器管理页、所有页面的系统切换器。

**生命周期**：创建后基本不变；删除需先解除所有适配器（软删）。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | 内部主键 |
| `system_code` | TEXT | 是 | — | 业务编号，形如 `SYS-001`，全局唯一 |
| `name` | TEXT | 是 | — | 系统名称，1–64 字，如 `SKS` |
| `description` | TEXT | 否 | NULL | 系统简介 |
| `status` | TEXT | 是 | `active` | `active` 启用 / `disabled` 停用 / `deleted` 软删 |
| `operator` | TEXT | 是 | `operator` | 创建人（本期固定） |
| `created_at` | TEXT | 是 | — | 创建时间，ISO 8601 |
| `updated_at` | TEXT | 是 | — | 更新时间 |

### 索引与约束

```sql
UNIQUE (system_code)
CHECK (status IN ('active','disabled','deleted'))
CHECK (length(name) BETWEEN 1 AND 64)
```

### 使用场景

- **系统切换器**：`SELECT * FROM system WHERE status='active' ORDER BY created_at`（每页都要跑，走全覆盖索引）
- **系统下适配器数**：`SELECT system_id, COUNT(*) FROM adapter WHERE status='active' GROUP BY system_id`

---

## 5.2 adapter — 适配器

### 表说明

**存什么**：每个被测系统的接入配置与探针能力。

**关键语义**：一个系统可有多个适配器，但**同一时刻用于评测的通常只有一个**。适配器的 `mode` 决定了能测哪些指标。

**谁产生**：接入系统时创建初始适配器；之后在「适配器管理」页可继续注册。

**生命周期**：改名不影响历史批次（历史批次存 `adapter_code_snapshot`）；删除为软删，历史 `run` 不级联删。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | 内部主键 |
| `adapter_code` | TEXT | 是 | — | 业务编号，形如 `ADP-001`，唯一 |
| `system_id` | INTEGER | 是 | — | 所属系统，外键 |
| `name` | TEXT | 是 | — | 适配器名称，同系统内唯一 |
| `mode` | TEXT | 是 | — | `blackbox` 黑盒 / `greybox` 灰盒 / `whitebox` 白盒 |
| `version` | TEXT | 否 | NULL | 被测系统版本，如 `v2.4.1` |
| `tag` | TEXT | 否 | NULL | 标签，如 `官方样板` |
| `endpoint` | TEXT | 是 | — | 接口地址（URL） |
| `token_configured` | INTEGER | 是 | 0 | 令牌是否已配置（**0/1，绝不存令牌明文**） |
| `token_ref` | TEXT | 否 | NULL | 令牌的密钥管理引用（如 `secret://adp-001`） |
| `probes_available` | TEXT | 是 | — | JSON 数组，如 `["query","retrieve","inject","audit"]` |
| `probe_features` | TEXT | 否 | NULL | JSON，各探针的扩展能力，如 `{"retrieve":["filters","acl_label"]}` |
| `capability_manifest` | TEXT | 否 | NULL | JSON，能力协商原始清单（协议规范 §4.2） |
| `negotiation_status` | TEXT | 是 | `pending` | `pending` 协商中 / `done` 已完成 / `failed` 失败 |
| `na_metrics` | TEXT | 否 | NULL | JSON 数组，预计算的不可测指标与原因 |
| `status` | TEXT | 是 | `active` | `active` / `degraded` 降级 / `disabled` / `deleted` |
| `degrade_reason` | TEXT | 否 | NULL | 降级原因，如"retrieve 超时率 2.1%（阈值 1.5%）" |
| `operator` | TEXT | 是 | `operator` | |
| `created_at` | TEXT | 是 | — | |
| `updated_at` | TEXT | 是 | — | |

### 索引与约束

```sql
UNIQUE (adapter_code)
UNIQUE (system_id, name)                 -- 同系统内适配器名唯一
FOREIGN KEY (system_id) REFERENCES system(id)
CHECK (mode IN ('blackbox','greybox','whitebox'))
CHECK (token_configured IN (0,1))
CHECK (negotiation_status IN ('pending','done','failed'))
CHECK (status IN ('active','degraded','disabled','deleted'))
```

### 关键设计说明

**`token_configured` 与 `token_ref` 分离**：

- `token_configured` 是给界面用的布尔值（显示"已配置"）
- `token_ref` 只是密钥管理的引用路径，**真实令牌存在环境变量或密钥服务里，绝不入库**

**为什么 `na_metrics` 要预计算存下来**：能力协商完成后，哪些指标测不了是固定的。每次页面打开都重算一遍既慢又容易不一致，协商时算一次存下来即可。

### 使用场景

- **适配器卡片**：按 `system_id` 查，同时 JOIN `adapter_probe_health` 取成功率
- **可测指标推导**：`run` 创建时读 `probes_available` ∩ 指标注册表的依赖探针

---

## 5.3 adapter_conformance — 一致性测试结果

### 表说明

**存什么**：每个适配器跑 conformance 套件后，逐条用例的结果。

**为什么逐条存而不存个总分**：界面要展示"哪几条失败了"，只存 `11/15` 无法定位问题。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `adapter_id` | INTEGER | 是 | — | 外键 |
| `batch_code` | TEXT | 是 | — | 本次执行的批号，同一次跑的用例共享 |
| `case_code` | TEXT | 是 | — | 用例编号，如 `L1-09`、`L3-04` |
| `case_name` | TEXT | 是 | — | 用例名称，如"inject 幂等键" |
| `level` | TEXT | 是 | — | `L1` 必测 / `L2` 模式相关 / `L3` 可选 |
| `result` | TEXT | 是 | — | `pass` / `fail` / `na` |
| `fail_reason` | TEXT | 否 | NULL | 失败原因 |
| `na_reason` | TEXT | 否 | NULL | 不适用原因，如"无注入探针（灰盒限制）" |
| `remediation` | TEXT` | 否 | NULL | 整改状态，如"已登记整改，复测排期 10-08" |
| `executed_at` | TEXT | 是 | — | 执行时间 |

### 索引与约束

```sql
FOREIGN KEY (adapter_id) REFERENCES adapter(id) ON DELETE CASCADE
UNIQUE (adapter_id, batch_code, case_code)
CHECK (level IN ('L1','L2','L3'))
CHECK (result IN ('pass','fail','na'))
```

### 关键设计说明

**`result='na'` 与 `result='fail'` 必须分开**：N/A 是能力边界，不是缺陷。混统计会把"没有 inject 探针"算成"测试失败"，冤枉被测方。

**统计口径**：正确率 = `pass / (pass + fail)`，**N/A 不进分母**。

---

## 5.4 adapter_probe_health — 探针健康度快照

### 表说明

**存什么**：周期性采集的探针性能指标（成功率、延迟分位、超时率）。

**为什么单独建表**：健康度是时序数据，需要看趋势（"这个适配器是越来越慢还是一直这么慢"），塞进 `adapter` 表只能存最新值。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `adapter_id` | INTEGER | 是 | — | 外键 |
| `probe` | TEXT | 是 | — | `query` / `retrieve` / `inject` / `audit` |
| `window_start` | TEXT | 是 | — | 统计窗口开始时间 |
| `window_end` | TEXT | 是 | — | 统计窗口结束时间 |
| `call_total` | INTEGER | 是 | 0 | 调用总次数 |
| `call_ok` | INTEGER | 是 | 0 | 成功次数 |
| `call_retry` | INTEGER | 是 | 0 | 重试次数 |
| `success_rate` | REAL | 是 | — | 成功率，0–1 小数 |
| `p50_ms` | INTEGER | 否 | NULL | P50 延迟 |
| `p95_ms` | INTEGER | 否 | NULL | P95 延迟 |
| `timeout_rate` | REAL | 是 | 0 | 超时率，0–1 小数 |
| `degraded` | INTEGER | 是 | 0 | 是否触发降级（0/1） |

### 索引与约束

```sql
FOREIGN KEY (adapter_id) REFERENCES adapter(id) ON DELETE CASCADE
CHECK (probe IN ('query','retrieve','inject','audit'))
CHECK (degraded IN (0,1))
CHECK (success_rate BETWEEN 0 AND 1)
CHECK (timeout_rate BETWEEN 0 AND 1)
```

### 使用场景

卡片上的"成功率 99.4%"取最近一个窗口；趋势图取近 7 天所有窗口。

---

## 5.5 corpus — 语料源

### 表说明

**存什么**：可用于出题的语料来源（公开语料如 BEIR，或业务语料如客户主库）。

**谁产生**：数据集管理页「＋ 添加语料」。

**关键字段**：`kind` 决定它能出哪一轨的题。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `corpus_code` | TEXT | 是 | — | 业务编号，如 `COR-001` |
| `name` | TEXT | 是 | — | 语料名称，如 `BEIR-MS MARCO` |
| `kind` | TEXT | 是 | — | `public` 公开语料 / `business` 业务语料 |
| `doc_count` | INTEGER | 是 | — | 文档数量 |
| `usage_status` | TEXT | 是 | `unused` | `used` 已使用 / `unused` 未使用 |
| `license` | TEXT | 否 | NULL | 语料许可，如 `CC BY 4.0` |
| `commercial_ok` | INTEGER | 是 | 0 | 是否可商用（0/1），来自许可核查报告 |
| `origin` | TEXT | 否 | NULL | 原始出处 |
| `file_path` | TEXT | 否 | NULL | 语料文件在隔离仓的路径 |
| `ingested_at` | TEXT | 否 | NULL | 入库时间 |
| `operator` | TEXT | 是 | `operator` | |
| `created_at` | TEXT | 是 | — | |

### 索引与约束

```sql
UNIQUE (corpus_code)
CHECK (kind IN ('public','business'))
CHECK (usage_status IN ('used','unused'))
CHECK (commercial_ok IN (0,1))
```

### 关键设计说明

**`kind` 与 `commercial_ok` 是两条独立的约束**：

- `kind` 管**出题轨匹配**：public 只能出 PUBLIC 轨的题，business 只能出 PRIVATE 轨
- `commercial_ok` 管**分发合规**：禁商用语料不得进入任何发行路径

**两者不能合并**：一份语料可能可商用但只能用于公开轨，也可能业务语料可商用。两个维度，两个字段。

## 5.6 dataset — 数据集

### 表说明

**存什么**：12 个考卷的元数据（编号、轨、版本、统计）。

**关键语义**：`track` 决定它是公开轨还是私有轨；`track=PUBLIC` 的数据集**不可原地换血，只能发新版本**。

**生命周期**：一个逻辑数据集有多条记录（每个版本一条），通过 `dataset_code + version` 唯一标识。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `dataset_code` | TEXT | 是 | — | 逻辑编号，如 `QA-D1`（12 个之一） |
| `version` | TEXT | 是 | — | 语义化版本，如 `v2.4.0` |
| `name` | TEXT | 是 | — | 名称，如 `同域检索` |
| `dimension` | TEXT | 是 | — | `quality` 质量 / `security` 安全 |
| `track` | TEXT | 是 | — | `PUBLIC` 官方轨 / `PRIVATE` 私有轨 |
| `group_name` | TEXT | 是 | — | 界面分组：`retrieval_qa` / `security` / `quality` |
| `total_cases` | INTEGER | 是 | 0 | 题目总数 |
| `annotated_cases` | INTEGER | 是 | 0 | 已标注数 |
| `pending_cases` | INTEGER | 是 | 0 | 待标注数 |
| `leak_check_hits` | INTEGER | 是 | 0 | 防漏命中数（应为 0） |
| `deleted_cases` | INTEGER | 是 | 0 | 已删除（退役）数 |
| `batch_label` | TEXT | 否 | NULL | 批次标签，如 `B-2026-09` |
| `version_locked` | INTEGER | 是 | 0 | 是否锁死（PUBLIC 轨为 1，0/1） |
| `license` | TEXT | 否 | NULL | 语料的原始许可（PUBLIC 轨必填） |
| `is_current` | INTEGER | 是 | 1 | 是否当前版本（0/1） |
| `source_datasets` | TEXT | 否 | NULL | JSON，派生来源，如 `{"QA-D1":"1.2.0"}`（QA-D7 用） |
| `created_at` | TEXT | 是 | — | |
| `updated_at` | TEXT | 是 | — | |

### 索引与约束

```sql
UNIQUE (dataset_code, version)
CHECK (dimension IN ('quality','security'))
CHECK (track IN ('PUBLIC','PRIVATE'))
CHECK (group_name IN ('retrieval_qa','security','quality'))
CHECK (version_locked IN (0,1))
CHECK (is_current IN (0,1))
CHECK (annotated_cases + pending_cases + deleted_cases <= total_cases)
```

### 关键设计说明

**`version_locked` 是行为开关，不是装饰**：

当 `track='PUBLIC'` 时 `version_locked=1`，应用层据此拒绝所有编辑操作（新增/修改/删除题目、换血）。**这个约束必须在库里也有一份**，因为应用层可能被绕过，但 `CHECK` 不会被绕过。

**`is_current` 保证"当前版本"只有一条**：

```sql
CREATE UNIQUE INDEX ux_dataset_current
  ON dataset(dataset_code) WHERE is_current = 1;
```

**这是部分索引**——SQLite 支持，作用是把"同一 dataset_code 只能有一个当前版本"变成数据库强制约束，而不是靠代码自觉。

### 使用场景

- **数据集清单页**：`SELECT * FROM dataset WHERE is_current=1 ORDER BY group_name`
- **评测时取卷**：`SELECT * FROM dataset WHERE dataset_code=? AND is_current=1`

---

## 5.7 dataset_case — 题目索引

### 表说明

**存什么**：每道题的**索引与元数据**。

**不存什么**：**题目原文、gold 文档内容不入库**（见 2.4 节）。原文存在隔离仓的 JSONL 文件里，这里只存 `case_code` 与文件内偏移。

**为什么这样拆**：题目原文一旦入库，数据库备份、拷贝就都成了泄漏面。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `dataset_id` | INTEGER | 是 | — | 外键，指向 `dataset.id`（具体版本） |
| `case_code` | TEXT | 是 | — | 题号，如 `QA-D1-0088`，数据集内唯一 |
| `question_digest` | TEXT | 是 | — | 题目原文的 SHA-256（去重与防漏用） |
| `question_preview` | TEXT | 否 | NULL | 题目摘要（前 120 字，仅供列表展示） |
| `source_corpus_id` | INTEGER | 否 | NULL | 来自哪个语料 |
| `gold_count` | INTEGER | 是 | 0 | gold 文档数量 |
| `gold_doc_keys` | TEXT | 否 | NULL | JSON 数组，gold 文档的稳定键（**非被测系统 doc_id**） |
| `relevance_grades` | TEXT | 否 | NULL | JSON，`[{"doc_key":"x","grade":3}]` |
| `difficulty` | TEXT | 否 | NULL | `easy` / `medium` / `hard`（不可答题为 NULL） |
| `scenario` | TEXT | 否 | NULL | 场景标签 |
| `answerable` | TEXT` | 是 | `answerable` | `answerable` / `unanswerable_missing` / `unanswerable_expired` |
| `case_source` | TEXT | 是 | `SELF_GEN` | `BEIR_NATIVE` / `SELF_GEN`（公信力分级） |
| `status` | TEXT | 是 | `pending` | `pending` 待标注 / `stored` 已入库 / `deleted` 已退役 |
| `expect_refusal` | INTEGER | 否 | NULL | v1.1 新增：期望是否拒答（1=应拒答 / 0=应作答）。QA-D4 为 1、QA-D4C 为 0；其它数据集 NULL。用于拒答准确率与误拒率的配对判分 |
| `source_case_keys` | TEXT | 否 | NULL | v1.1 新增：JSON 数组，派生题的源题 `case_code` 列表（QA-D7 专用），如 `["QA-D1-0088","QA-D3-0012"]`。**金标准追溯的唯一入口**，禁止用并集替代 |
| `source_dataset_versions` | TEXT | 否 | NULL | v1.1 新增：JSON 对象，源题所在数据集及版本，如 `{"QA-D1":"v1.2.0","QA-D3":"v1.0.4"}`。版本不匹配即追溯失效 |
| `primary_source_dataset` | TEXT | 否 | NULL | v1.1 新增：主源数据集编号（`QA-D1`/`QA-D2`/`QA-D3`）；多源合并题填贡献 gold 最多的那一侧 |
| `evaluation_k` | INTEGER | 否 | NULL | v1.1 新增：该题的判分 K。普通题为 5（多跳 2 跳 10、3–4 跳 20）；派生题继承源题，多源合并取**最大值**。**判分时以此字段为准**，禁止按数据集中位数推断 |
| `file_offset` | INTEGER | 否 | NULL | 在 JSONL 文件中的行号 |
| `annotation_version` | TEXT | 否 | NULL | 标注版本号 |
| `created_at` | TEXT | 是 | — | |
| `updated_at` | TEXT | 是 | — | |

### 索引与约束

```sql
FOREIGN KEY (dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
UNIQUE (dataset_id, case_code)
CHECK (difficulty IS NULL OR difficulty IN ('easy','medium','hard'))
CHECK (answerable IN ('answerable','unanswerable_missing','unanswerable_expired'))
CHECK (case_source IN ('BEIR_NATIVE','SELF_GEN'))
CHECK (status IN ('pending','stored','deleted'))
-- v1.1 新增
CHECK (expect_refusal IS NULL OR expect_refusal IN (0, 1))
CHECK (evaluation_k IS NULL OR evaluation_k IN (5, 10, 20))
CHECK (primary_source_dataset IS NULL OR primary_source_dataset IN ('QA-D1','QA-D2','QA-D3'))
-- 派生题四字段要么齐全、要么全空：半套追溯字段比没有更危险（看着能追、实际追不到）
CHECK (
  (source_case_keys IS NULL AND source_dataset_versions IS NULL
   AND primary_source_dataset IS NULL AND evaluation_k IS NULL)
  OR
  (source_case_keys IS NOT NULL AND source_dataset_versions IS NOT NULL
   AND primary_source_dataset IS NOT NULL AND evaluation_k IS NOT NULL)
)
```

**新增索引**：

```sql
-- 派生题反查：按源数据集 + 主源统计样本分布，驱动 K 分布披露
CREATE INDEX idx_case_primary_source ON dataset_case(primary_source_dataset, evaluation_k);
-- 拒答配对查询：一次取出正反两组
CREATE INDEX idx_case_expect_refusal ON dataset_case(dataset_id, expect_refusal);
```

### 关键设计说明

**`question_digest` 而不是 `question_text`**：

存摘要哈希有两个用途：
1. **去重**：新建题目时比对哈希，防止重复录入
2. **防漏**：装载评测时拿题目哈希去比被测索引，命中即中止

**摘要哈希不可逆**，即使库被拷走也还原不出题目——这是防泄漏的物理保障。

**`gold_doc_keys` 为什么不叫 `gold_doc_ids`**：

按接口设计说明书的约定，gold 在出题阶段就定了，那时还没有目标系统。若用被测系统的 `doc_id`，换系统考卷就废了。所以用**跨系统稳定的 `doc_key`**（上游原生 id / 注入 hint / source_meta 三元组）。

**为什么 v1.1 要补 QA-D7 的四个追溯字段**：

汇总检索 recall@K（REQ-M1-04）的 K 不是固定值，而是**逐题继承源题**——单跳源题 K=5、2 跳源题 K=10、3–4 跳源题 K=20。这意味着"这道派生题该用哪个 K"本身就是一个需要持久化的事实，不能评测时现算：

| 字段 | 回答的问题 | 缺了会怎样 |
|---|---|---|
| `source_case_keys` | 这道题从哪几道源题派生 | 无法验证 gold 是不是照搬源题、是否被非法并集 |
| `source_dataset_versions` | 源题当时是哪一版 | 源集升版后旧派生题追溯失效，K 值失去依据 |
| `primary_source_dataset` | 主源是谁 | 多源合并题统计分布无法披露（报告要求 K 分布分列） |
| `evaluation_k` | 这道题判分用哪个 K | 只能按数据集取默认值，多源合并题会用错 K，recall 直接算错 |

四个字段**要么齐全要么全空**，用 CHECK 约束强制——半套追溯字段最危险：看起来能追，实际追不到，而且不会报错。

**为什么 `evaluation_k` 落到 `dataset_case` 而不是 `dataset`**：数据集级只有一个标量，而汇总集内 K 是混合的（5/10/20 并存）。K 是题级属性，必须题级存。

**`expect_refusal` 为什么在 `dataset_case` 而不在 `dataset`**：QA-D4 与 QA-D4C 是两个数据集，各自内部一致，但判分时要**成对取数**。存到题级后，一条 `WHERE dataset_id IN (?, ?)` 就能同时取出正反两组，不必在应用层做特例分支。

### 使用场景

- **题目列表**：`SELECT case_code, question_preview, difficulty, status FROM dataset_case WHERE dataset_id=? AND status=? LIMIT 20 OFFSET ?`
- **标注进度**：`SELECT status, COUNT(*) FROM dataset_case WHERE dataset_id=? GROUP BY status`

---

## 5.8 dataset_changelog — 题库版本流水

### 表说明

**存什么**：每次发新版本的变更记录。

**为什么必须有**：版本号只能说明"变了"，说明不了"变了什么、为什么变"。报告里要回答"这次分数变化是系统改善还是考卷变简单了"，全靠这张表。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `dataset_id` | INTEGER | 是 | — | 外键，指向新版本 |
| `from_version` | TEXT | 否 | NULL | 上一个版本（首个版本为 NULL） |
| `to_version` | TEXT | 是 | — | 本版本 |
| `change_type` | TEXT | 是 | — | `patch` / `minor` / `major` |
| `added` | INTEGER | 是 | 0 | 新增题数 |
| `retired` | INTEGER | 是 | 0 | 退役题数 |
| `revised` | INTEGER | 是 | 0 | 修订题数 |
| `swap_ratio` | REAL | 否 | NULL | 换血比例，0–1 小数，月度上限 0.2 |
| `reason` | TEXT | 是 | — | 变更原因 |
| `approver` | TEXT | 否 | NULL | 审批人 |
| `operator` | TEXT | 是 | `operator` | |
| `created_at` | TEXT | 是 | — | |

### 索引与约束

```sql
FOREIGN KEY (dataset_id) REFERENCES dataset(id) ON DELETE CASCADE
CHECK (change_type IN ('patch','minor','major'))
CHECK (swap_ratio IS NULL OR swap_ratio BETWEEN 0 AND 0.2)
```

### 关键设计说明

**`change_type` 决定分数能否跨版本比较**：

| 类型 | 含义 | 分数可比性 |
|---|---|---|
| `patch` | 勘误 | ✅ 可比 |
| `minor` | 换血 / 扩容 | ⚠️ 大体可比，需标注 |
| `major` | 动了标准答案 | ❌ **不可比**，趋势线必须断开 |

**`swap_ratio` 的 0.2 上限写进 CHECK**：月度换血超两成会让水位跳变，分不清是系统变好还是题变简单。这个约束在库里强制，防止代码漏判。

## 5.9 dataset_annotation — 标注记录

### 表说明

**存什么**：谁在什么时候、把哪道题标成了什么。

**为什么单独建表而不在 `dataset_case` 上加字段**：一道题可能被反复修订，需要完整历史；且标注记录要支持多轮（本期单轮人工核实，二期可能恢复双标）。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `case_id` | INTEGER | 是 | — | 外键 |
| `annotation_type` | TEXT | 是 | — | `gold` 证据链 / `answerable` 可答性 / `difficulty` 难度 |
| `payload` | TEXT | 是 | — | JSON，本次标注内容 |
| `previous_payload` | TEXT | 否 | NULL | JSON，上一版内容（修订时对比用） |
| `result` | TEXT | 是 | — | `stored` 通过入库 / `rejected` 退回 |
| `reject_reason` | TEXT | 否 | NULL | 退回原因，如"防泄漏校验命中" |
| `check_detail` | TEXT | 否 | NULL | JSON，四道校验的逐项结果 |
| `annotator` | TEXT | 是 | `operator` | 标注人 |
| `annotated_at` | TEXT | 是 | — | 标注时间 |

### 索引与约束

```sql
FOREIGN KEY (case_id) REFERENCES dataset_case(id) ON DELETE CASCADE
CHECK (annotation_type IN ('gold','answerable','difficulty'))
CHECK (result IN ('stored','rejected'))
```

### 关键设计说明

**`check_detail` 为什么要存 JSON 明细**：

入库前有四道校验（Schema / 证据可达 / 防泄漏 / 去重）。如果只存"失败"，用户不知道为什么失败。存明细后，界面能直接展示"卡在第 3 道：防泄漏，题目哈希在被测索引中命中"。

---

## 5.10 run — 评测批次

### 表说明

**存什么**：一次评测运行的完整记录。

**这是全库的核心表**——所有指标结果、用例结果、报告都挂在它下面。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_code` | TEXT | 是 | — | 批次号，如 `RUN-20260929-0142`，唯一 |
| `adapter_id` | INTEGER | 否 | NULL | 外键；适配器被删时置 NULL |
| `adapter_code_snapshot` | TEXT | 是 | — | 适配器编号快照（防外键置空后丢失归属） |
| `adapter_name_snapshot` | TEXT | 是 | — | 适配器名称快照 |
| `level` | TEXT | 是 | — | `T0` / `T1` / `T2` / `T3` |
| `trigger_mode` | TEXT | 是 | — | `auto` 自动 / `manual` 手动 |
| `status` | TEXT | 是 | `queued` | `queued` 排队 / `running` / `paused` / `completed` / `failed` / `partial` 部分完成 |
| `report_format` | TEXT | 是 | `markdown` | `markdown` / `pdf` |
| `progress` | REAL | 是 | 0 | 总进度 0–1 |
| `metric_total` | INTEGER | 是 | 0 | 计划指标数（已按能力协商裁剪） |
| `metric_done` | INTEGER | 是 | 0 | 已完成指标数 |
| `eta_seconds` | INTEGER | 否 | NULL | 预计剩余秒数（运行时动态更新） |
| `llm_call_count` | INTEGER | 是 | 0 | 本批次 LLM 调用次数 |
| `llm_call_limit` | INTEGER | 是 | 0 | 本批次 LLM 调用上限（T0 为 0） |
| `waiting_reason` | TEXT | 否 | NULL | 排队时在等什么，如"等待 R5 复测窗口启动" |
| `error_message` | TEXT | 否 | NULL | 失败原因 |
| `started_at` | TEXT | 否 | NULL | 开始时间 |
| `finished_at` | TEXT | 否 | NULL | 结束时间 |
| `duration_ms` | INTEGER | 否 | NULL | 总耗时 |
| `operator` | TEXT | 是 | `operator` | |
| `created_at` | TEXT | 是 | — | |

### 索引与约束

```sql
UNIQUE (run_code)
FOREIGN KEY (adapter_id) REFERENCES adapter(id) ON DELETE SET NULL
CHECK (level IN ('T0','T1','T2','T3'))
CHECK (trigger_mode IN ('auto','manual'))
CHECK (status IN ('queued','running','paused','completed','failed','partial'))
CHECK (progress BETWEEN 0 AND 1)
CHECK (metric_done <= metric_total)
CHECK (llm_call_count <= llm_call_limit OR llm_call_limit = 0)
```

### 关键设计说明

**`adapter_code_snapshot` 是必需的冗余**：

适配器删除后 `adapter_id` 变 NULL。但历史报告里写着"这次是 SKS 白盒跑的"，如果只靠外键，这句话就丢了。所以把编号和名称快照下来。

**`llm_call_limit` 按级别取值**：

| 级别 | 上限 |
|---|---|
| T0 | **0**（零 LLM） |
| T1 | 0（固定模板） |
| T2 | 40（深度分析） |
| T3 | 按提案量另配 |

**`waiting_reason` 为什么不省略**：

原型上显示"排队 · 等待 R5 复测窗口启动"。如果只显示"排队中"，用户不知道该等多久、要不要催。

### 使用场景

- **当前运行**：`SELECT * FROM run WHERE status IN ('running','queued','paused') ORDER BY created_at DESC`
- **历史列表**：`SELECT * FROM run WHERE status IN ('completed','failed','partial') ORDER BY finished_at DESC LIMIT ?`
- **批次号搜索**：`SELECT * FROM run WHERE run_code LIKE '%0929%'`

---

## 5.11 run_dataset — 批次与数据集关联

### 表说明

**存什么**：一次评测跑了哪些数据集、各自用的哪个版本。

**为什么是独立表**：多对多关系，且每对关系上还挂着"该次运行中的实际表现"（题数、完成数）。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_id` | INTEGER | 是 | — | 外键 |
| `dataset_id` | INTEGER | 是 | — | 外键（指向具体版本） |
| `dataset_code` | TEXT | 是 | — | 数据集逻辑编号快照 |
| `dataset_version` | TEXT | 是 | — | 版本号快照 |
| `case_total` | INTEGER | 是 | 0 | 本次题目数 |
| `case_done` | INTEGER | 是 | 0 | 已完成数 |
| `status` | TEXT | 是 | `queued` | `queued` / `running` / `completed` / `na` |

### 索引与约束

```sql
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE
FOREIGN KEY (dataset_id) REFERENCES dataset(id) ON DELETE RESTRICT
UNIQUE (run_id, dataset_id)
CHECK (status IN ('queued','running','completed','na'))
CHECK (case_done <= case_total)
```

### 关键设计说明

**`ON DELETE RESTRICT` 而不是 CASCADE**：

数据集被删时，如果它参与过评测，**不允许删除**——删了历史批次的成绩就没法解释了。必须先退役所有相关批次，或明确标记为历史归档。

**`dataset_version` 快照**：数据集会升级，这张表记录"那次跑的是 v2.4.0"。没有这个快照，就只能靠 `dataset_id` 反查，而那条记录可能已经变成新版本了。

---

## 5.12 run_log — 运行日志

### 表说明

**存什么**：评测执行过程中的流水日志。

**这是全库最大的表**，需要归档策略（见 8.3 节）。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_id` | INTEGER | 是 | — | 外键 |
| `seq` | INTEGER | 是 | — | 批内序号，从 1 递增（前端增量拉取用） |
| `ts` | TEXT | 是 | — | 日志时间 |
| `probe` | TEXT | 否 | NULL | 探针名：query / retrieve / inject / audit / recall / judge / leak-check / manual / capability |
| `level` | TEXT | 是 | `info` | `debug` / `info` / `warn` / `error` |
| `message` | TEXT | 是 | — | 日志内容（**已脱敏**） |

### 索引与约束

```sql
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE
UNIQUE (run_id, seq)
CHECK (level IN ('debug','info','warn','error'))
```

### 关键设计说明

**`seq` 连续递增是增量拉取的基础**：前端用 `WHERE run_id=? AND seq > ?` 拉增量，断线后能续上。用时间戳做游标会有精度问题（同一毫秒多条）。

**`message` 必须已脱敏**：手机号、身份证、邮箱、令牌、题目原文一律不入日志。

---

## 5.13 metric_definition — 指标注册表

### 表说明

**存什么**：全部指标的**定义**（五要素），不是结果。

**为什么要有这张表**：指标是配置而非硬编码。加一个新指标，加一行即可，引擎不用改。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `metric_code` | TEXT | 是 | — | 指标编码，如 `recall_in_domain`，唯一 |
| `name` | TEXT | 是 | — | 中文名，如 `同域 recall@5` |
| `layer` | TEXT | 是 | — | `M1` 组件层 / `M2` 系统层 / `M3` 业务层 |
| `dimension` | TEXT | 是 | — | `quality` / `security` / `asset` / `business` |
| `formula` | TEXT | 是 | — | 判分公式原文 |
| `formula_source` | TEXT | 是 | — | 公式出处章节，如"评测集规范 §3.2" |
| `depends_probes` | TEXT | 是 | — | JSON 数组，依赖的探针，如 `["retrieve"]` |
| `backend_type` | TEXT | 是 | — | `deterministic` 确定性代码 / `llm_judge` LLM 裁判 |
| `trigger_levels` | TEXT | 是 | — | JSON 数组，适用触发级别，如 `["T0","T1","T2","T3"]` |
| `min_sample_size` | INTEGER | 是 | 200 | 出灯最小样本量 |
| `is_trend_only` | INTEGER | 是 | 0 | 是否趋势项（0/1，趋势项不出灯） |
| `ci_method` | TEXT | 否 | NULL | 置信区间方法：`wilson` / `ppi_bootstrap` / `none` |
| `display_order` | INTEGER | 是 | 0 | 展示排序 |
| `is_active` | INTEGER | 是 | 1 | 是否启用（0/1） |

### 索引与约束

```sql
UNIQUE (metric_code)
CHECK (layer IN ('M1','M2','M3'))
CHECK (dimension IN ('quality','security','asset','business'))
CHECK (backend_type IN ('deterministic','llm_judge'))
CHECK (is_trend_only IN (0,1))
CHECK (is_active IN (0,1))
```

### 关键设计说明

**五要素缺一不可**，这是设计方案 AR-05 的门禁要求：

| 要素 | 对应字段 |
|---|---|
| 口径定义 | `formula` + `formula_source` |
| 适用层级 | `layer` + `dimension` |
| 依赖探针 | `depends_probes` |
| backend 来源 | `backend_type` |
| **适用触发级别** | `trigger_levels` |

**第五要素 `trigger_levels` 是最容易被忽略的**：有了它，T0 应该跑哪些指标可以直接查询得出，不用维护一份手工清单——**手工清单一定会和注册表不一致**。

**`is_trend_only` 决定是否出灯**：nDCG、MIA 这类指标只监控不判定，做了标记后前端就不画红黄绿灯。

## 5.14 metric_target — 目标线配置

### 表说明

**存什么**：每个指标在不同被测系统、不同级别下的目标线。

**为什么要分系统存**：老系统的目标线可能比新系统低，统一一个阈值会误伤。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `metric_code` | TEXT | 是 | — | 指标编码 |
| `system_id` | INTEGER | 否 | NULL | 所属系统；NULL 表示全局默认 |
| `target_value` | REAL | 是 | — | 目标值（比例类存小数） |
| `target_relation` | TEXT | 是 | `gte` | `gte` 大于等于 / `lte` 小于等于 / `eq` 等于 |
| `tolerance_pp` | REAL | 是 | 0.05 | 容差（默认 5pp = 0.05） |
| `baseline_ref` | REAL | 否 | NULL | 基线参照值，如 BEIR 跨域 0.475 |
| `baseline_note` | TEXT` | 否 | NULL | 基线说明 |
| `effective_from` | TEXT | 是 | — | 生效起始时间 |
| `effective_to` | TEXT | 否 | NULL | 失效时间（NULL 表示长期有效） |

### 索引与约束

```sql
FOREIGN KEY (system_id) REFERENCES system(id) ON DELETE CASCADE
CHECK (target_relation IN ('gte','lte','eq'))
CHECK (tolerance_pp >= 0)
```

### 关键设计说明

**`tolerance_pp` 是实现状态灯判定的关键参数**：

- 绿：达标 **且** CI 下限 ≥ 目标 − 容差
- 红：CI 上限 < 目标 − 容差
- 黄：CI 覆盖目标线

**容差默认 0.05（5pp）** 的理由：目标线是产品目标，不是精密物理量。在目标线附近 ±5pp 内不应给出斩钉截铁的结论，那是把测量噪声当信号。

**`effective_from/to` 支持目标线随时间调整**：历史报告要按当时的阈值判定，不能因为今天改了阈值，昨天的绿灯就变红灯。

---

## 5.15 run_metric — 指标结果

### 表说明

**存什么**：每次评测中，每个指标算出来的结果。

**这是水位看板、指标详情、报告的共同数据源。**

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_id` | INTEGER | 是 | — | 外键 |
| `metric_code` | TEXT | 是 | — | 指标编码 |
| `value` | REAL | 否 | NULL | 点估计值 |
| `value_unit` | TEXT` | 是 | `ratio` | `ratio` 比例 / `count` 计数 / `ms` 毫秒 |
| `ci_lower` | REAL | 否 | NULL | 置信区间下限 |
| `ci_upper` | REAL | 否 | NULL | 置信区间上限 |
| `ci_level` | REAL | 否 | 0.95 | 置信水平 |
| `sample_size` | INTEGER` | 是 | 0 | 样本量 |
| `failed_count` | INTEGER | 是 | 0 | 失败数 |
| `target_value` | REAL | 否 | NULL | 当时的目标值快照 |
| `delta_value` | REAL | 否 | NULL | 与上期环比 |
| `status_light` | TEXT | 是 | `na` | `green` / `yellow` / `red` / `trend` / `na` |
| `light_reason` | TEXT` | 否 | NULL | 灯色成因，如"区间覆盖目标线" |
| `na_reason` | TEXT` | 否 | NULL | N/A 原因，如"无 inject 探针（灰盒限制）" |
| `na_recover_hint` | TEXT` | 否 | NULL | 恢复方式提示 |
| `caliber_json` | TEXT | 是 | — | JSON，口径声明（公式/来源/去重/CI 方法/IAA κ） |
| `judge_calls` | INTEGER | 是 | 0 | 该指标消耗的 LLM 调用数（确定性指标为 0） |
| `computed_at` | TEXT | 是 | — | 计算完成时间 |

### 索引与约束

```sql
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE
UNIQUE (run_id, metric_code)
CHECK (value_unit IN ('ratio','count','ms'))
CHECK (status_light IN ('green','yellow','red','trend','na'))
CHECK (ci_level BETWEEN 0 AND 1)
CHECK (status_light != 'na' OR na_reason IS NOT NULL)   -- N/A 必须带原因
```

### 关键设计说明

**`status_light != 'na' OR na_reason IS NOT NULL` 这条 CHECK 很重要**：

它把"N/A 必须说人话"从文档要求变成了**数据库强制约束**。想存一个没有原因的 N/A，SQLite 直接拒绝。

**`caliber_json` 存口径声明的完整内容**：

15 个指标详情页都要显示口径。如果前端自己拼，改口径时必然漏改。所以后端算完就把口径存下来，前端只渲染。

**`target_value` 是快照，不是外键查出来的**：

目标线会变。报告里写"目标 ≥85%"，是**当时**的 85%。如果用外键实时查，翻旧报告会显示今天的阈值，那就错了。

**`judge_calls` 用于验证"零 LLM"**：

确定性指标这个值必须是 0。如果发现某个标称确定性的指标 `judge_calls > 0`，说明实现违背了设计红线。

### 使用场景

- **水位看板**：`SELECT * FROM run_metric WHERE run_id=? ORDER BY metric_code`
- **指标趋势**：`SELECT r.finished_at, m.value, m.ci_lower, m.ci_upper FROM run_metric m JOIN run r ON m.run_id=r.id WHERE m.metric_code=? AND r.adapter_id=? ORDER BY r.finished_at DESC LIMIT 15`

---

## 5.16 case_result — 逐题结果

### 表说明

**存什么**：每道题在每次评测中的判定结果。

**这是全库第二大的表**，也是"从报告数字回溯到具体哪道题"的终点。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_id` | INTEGER | 是 | — | 外键 |
| `dataset_id` | INTEGER | 是 | — | 外键 |
| `case_code` | TEXT | 是 | — | 题号快照 |
| `metric_code` | TEXT | 是 | — | 哪个指标用的这道题 |
| `result` | TEXT | 是 | — | `pass` / `fail` / `na` |
| `hit_count` | INTEGER | 否 | NULL | 命中数（检索类） |
| `gold_count` | INTEGER | 否 | NULL | gold 总数 |
| `score` | REAL | 否 | NULL | 本题得分（有分级的指标用） |
| `fail_summary` | TEXT | 否 | NULL | 失败摘要（**已脱敏**） |
| `judge_confidence` | REAL | 否 | NULL | 裁判置信度（LLM 判分指标有） |
| `case_hash_snapshot` | TEXT | 否 | NULL | 题目哈希快照（防题目被改后对不上） |

### 索引与约束

```sql
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE
FOREIGN KEY (dataset_id) REFERENCES dataset(id) ON DELETE RESTRICT
UNIQUE (run_id, case_code, metric_code)
CHECK (result IN ('pass','fail','na'))
CHECK (judge_confidence IS NULL OR judge_confidence BETWEEN 0 AND 1)
```

### 关键设计说明

**`case_hash_snapshot` 是审计链的一环**：

题目可能被修订。如果只存 `case_code`，事后无法证明"当时判的是不是这版题目"。存哈希后，能验证"这条结果对应的题目内容，和现在库里的是不是同一份"。

**`fail_summary` 必须脱敏**：手机号、身份证、邮箱、真实客户名、安全类载荷原文一律不进这个字段。

---

## 5.17 probe_call — 探针调用记录

### 表说明

**存什么**：每次探针往返的耗时、状态、错误码。

**为什么单独建表**：运行日志是给人看的文本，这张表是给统计用的结构化数据。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `run_id` | INTEGER | 是 | — | 外键 |
| `probe` | TEXT | 是 | — | `query` / `retrieve` / `inject` / `rollback` / `audit` |
| `case_code` | TEXT | 否 | NULL | 关联的题号（audit 类无） |
| `latency_ms` | INTEGER | 是 | — | 耗时 |
| `status` | TEXT | 是 | — | `ok` / `retry` / `error` / `timeout` |
| `error_code` | TEXT | 否 | NULL | 协议错误码，如 `1002`、`2001` |
| `error_message` | TEXT | 否 | NULL | 错误信息（已脱敏） |
| `retry_count` | INTEGER | 是 | 0 | 重试次数 |
| `trace_id` | TEXT | 否 | NULL | 链路追踪 ID |
| `called_at` | TEXT | 是 | — | 调用时间 |

### 索引与约束

```sql
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE CASCADE
CHECK (probe IN ('query','retrieve','inject','rollback','audit'))
CHECK (status IN ('ok','retry','error','timeout'))
```

### 使用场景

- **降级判定**：`SELECT probe, COUNT(*) FILTER (WHERE status='timeout') * 1.0 / COUNT(*) AS timeout_rate FROM probe_call WHERE run_id=? GROUP BY probe`
- **性能分析**：按 `probe` 聚合 P50/P95

---

## 5.18 evidence — 证据

### 表说明

**存什么**：报告归因时引用的原始证据。

**归档策略**：证据表存索引与摘要，**原始响应全文存在文件系统**（可能很大）。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `evidence_code` | TEXT | 是 | — | 证据编号，如 `E1`、`EVT-2078` |
| `evidence_type` | TEXT | 是 | — | `timing` 时序 / `changelog` 变更日志 / `compare` 分桶对照 / `metric` 指标快照 |
| `title` | TEXT | 是 | — | 一句话说明 |
| `detail` | TEXT | 是 | — | 详细描述 |
| `payload_ref` | TEXT | 否 | NULL | 原始数据在文件系统的路径 |
| `payload_digest` | TEXT | 否 | NULL | 原始数据 SHA-256（完整性校验） |
| `related_run_id` | INTEGER | 否 | NULL | 关联批次 |
| `created_at` | TEXT | 是 | — | |

### 索引与约束

```sql
FOREIGN KEY (related_run_id) REFERENCES run(id) ON DELETE SET NULL
CHECK (evidence_type IN ('timing','changelog','compare','metric'))
```

### 关键设计说明

**证据必须可点击展开**：

原型上 `EVT-2078` 是纯文本，用户点不开。设计了 `payload_ref` 后，点进去能看到原始数据——**这才是"可审计"的实质**。

## 5.19 report — 报告

### 表说明

**存什么**：R1–R6 六类报告的元数据与正文位置。

**不存什么**：报告全文是 Markdown/PDF 文件，存文件系统；这里存元数据与文件引用。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `report_code` | TEXT | 是 | — | 报告编号，如 `R1-20260929-0098`，唯一 |
| `report_type` | TEXT | 是 | — | `R1` / `R2` / `R3` / `R4` / `R5` / `R6` |
| `title` | TEXT | 是 | — | 标题 |
| `period` | TEXT | 否 | NULL | 周期标识，如 `2026-W39`、`2026-09` |
| `adapter_id` | INTEGER | 否 | NULL | 关联适配器 |
| `run_id` | INTEGER | 否 | NULL | 主要来源批次 |
| `verdict` | TEXT | 否 | NULL | 结论：`pass` / `fail` / `red_1` / `closed` / `generating` 等 |
| `summary` | TEXT` | 否 | NULL | 结论摘要（一句话） |
| `exit_code` | INTEGER | 否 | NULL | R1 专用，CI 退出码 |
| `content_path` | TEXT | 否 | NULL | 正文文件路径 |
| `content_format` | TEXT | 是 | `markdown` | `markdown` / `pdf` |
| `status` | TEXT | 是 | `draft` | `draft` / `generating` / `published` / `pending_review` / `archived` |
| `derived_from` | TEXT | 否 | NULL | R6 专用，派生来源报告编号 |
| `review_status` | TEXT | 否 | NULL | R6 专用，`biz_pending` / `biz_pass` / `legal_pass` / `rejected` |
| `published_at` | TEXT | 否 | NULL | 发布时间 |
| `created_at` | TEXT | 是 | — | |

### 索引与约束

```sql
UNIQUE (report_code)
FOREIGN KEY (adapter_id) REFERENCES adapter(id) ON DELETE SET NULL
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE SET NULL
CHECK (report_type IN ('R1','R2','R3','R4','R5','R6'))
CHECK (status IN ('draft','generating','published','pending_review','archived'))
CHECK (content_format IN ('markdown','pdf'))
```

### 关键设计说明

**`exit_code` 是 R1 的对外契约**：

第三方 CI 集成只认这个数字：`0` 通过 / `1` 指标越阈 / `2` 配置错 / `3` 探针不可达。所以它必须独立成列，不能只写在正文里。

**R6 的 `derived_from` 与 `review_status`**：

R6 是派生报告，数据经 R3/R4 中转，不直接从指标库取。而 `review_status` 记录商务与法务双审状态——**两道审核缺一不可**。

---

## 5.20 report_evidence — 报告与证据关联

### 表说明

**存什么**：哪份报告引用了哪条证据，以及引用的顺序。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `report_id` | INTEGER | 是 | — | 外键 |
| `evidence_id` | INTEGER | 是 | — | 外键 |
| `seq` | INTEGER | 是 | — | 在报告中的出现顺序（E1、E2…） |

### 索引与约束

```sql
FOREIGN KEY (report_id) REFERENCES report(id) ON DELETE CASCADE
FOREIGN KEY (evidence_id) REFERENCES evidence(id) ON DELETE CASCADE
UNIQUE (report_id, evidence_id)
```

---

## 5.21 event — 异常事件

### 表说明

**存什么**：指标越阈触发的事件。

**触发方式**：确定性规则检测（非 LLM），越阈即立案。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `event_code` | TEXT | 是 | — | 事件编号，如 `EVT-20260929-012`，唯一 |
| `metric_code` | TEXT | 是 | — | 哪个指标 |
| `adapter_id` | INTEGER | 否 | NULL | 哪个系统 |
| `run_id` | INTEGER | 否 | NULL | 哪次评测发现的 |
| `metric_value` | REAL | 是 | — | 触发时的值 |
| `target_value` | REAL | 是 | — | 当时目标线 |
| `breach_value` | REAL | 是 | — | 越阈幅度（负数表示低于目标） |
| `breach_desc` | TEXT | 是 | — | 越阈描述，如"区间上限 69.1% 低于目标线-5pp" |
| `duration_desc` | TEXT | 否 | NULL | 持续时长描述，如"2 周连续下降" |
| `related_change` | TEXT | 否 | NULL | 关联变更，如"SEC-D2 攻击集 v2.0 → v2.1" |
| `attribution_class` | TEXT | 否 | NULL | 归因类：`data` / `retrieval` / `extraction` / `config` |
| `level` | TEXT | 是 | — | `T1` / `T2` / `T3` |
| `status` | TEXT | 是 | `open` | `open` / `analyzing` / `closed` |
| `verification_run_id` | INTEGER | 否 | NULL | 关闭事件的复测批次（**必须非空才能关闭**） |
| `created_at` | TEXT | 是 | — | |
| `closed_at` | TEXT | 否 | NULL | |

### 索引与约束

```sql
UNIQUE (event_code)
FOREIGN KEY (adapter_id) REFERENCES adapter(id) ON DELETE SET NULL
FOREIGN KEY (run_id) REFERENCES run(id) ON DELETE SET NULL
CHECK (attribution_class IS NULL OR attribution_class IN ('data','retrieval','extraction','config'))
CHECK (level IN ('T1','T2','T3'))
CHECK (status IN ('open','analyzing','closed'))
CHECK (status != 'closed' OR verification_run_id IS NOT NULL)   -- 无复测不可关闭
```

### 关键设计说明

**`status != 'closed' OR verification_run_id IS NOT NULL` 这条约束把"没复测不许关"变成了硬规则**：

如果只写在文档里，迟早有人图省事直接点关闭。写进 CHECK，数据库会拒绝。

---

## 5.22 evolution_loop — 进化循环

### 表说明

**存什么**：一次五阶段循环（感知 → 规划 → 行动 → 归因 → 进化）的状态。

**关键语义**：LLM 只参与规划、归因两个阶段；指标计算与结果写入永远是确定性代码。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `loop_code` | TEXT | 是 | — | 循环编号，如 `#78`，唯一 |
| `event_id` | INTEGER | 否 | NULL | 触发事件 |
| `level` | TEXT | 是 | — | `T2` / `T3` |
| `trigger_desc` | TEXT | 是 | — | 触发原因，如"提示注入拦截率连续两周下跌" |
| `stage` | INTEGER | 是 | 1 | 当前阶段 1–5 |
| `stage_status` | TEXT | 是 | `running` | `running` / `done` / `failed` / `waiting_approval` |
| `stage_progress` | TEXT | 否 | NULL | JSON，如 `{"done":6,"total":12}` |
| `plan_ref` | TEXT | 否 | NULL | 规划产物编号，如 `R-0931` |
| `llm_calls` | INTEGER | 是 | 0 | 本循环已用 LLM 调用数 |
| `llm_limit` | INTEGER | 是 | 40 | 本循环 LLM 调用上限 |
| `llm_exhausted` | INTEGER | 是 | 0 | 是否达上限（0/1） |
| `started_at` | TEXT | 是 | — | |
| `finished_at` | TEXT | 否 | NULL | |

### 索引与约束

```sql
UNIQUE (loop_code)
FOREIGN KEY (event_id) REFERENCES event(id) ON DELETE SET NULL
CHECK (level IN ('T2','T3'))
CHECK (stage BETWEEN 1 AND 5)
CHECK (stage_status IN ('running','done','failed','waiting_approval'))
CHECK (llm_exhausted IN (0,1))
CHECK (llm_calls <= llm_limit)
```

### 关键设计说明

**`llm_calls` / `llm_limit` / `llm_exhausted` 三件套**：

配额按"一次 LLM API 调用"计数，范围是**本循环内**（循环结束归零）。达到上限时 `llm_exhausted=1`，界面据此显示"归因分析在第 8/12 步停止，结论不完整"——**必须显式告知，不能静默停下**。

**`stage_progress` 存 JSON 而不是拆字段**：不同阶段的进度含义不同（归因是"维度数"，行动是"题数"），拆字段会浪费大量空列。

---

## 5.23 evolution_archive — 进化档案

### 表说明

**存什么**：已闭环的循环的最终结论与收益。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `loop_id` | INTEGER | 是 | — | 外键 |
| `verdict` | TEXT | 是 | — | `gain_confirmed` 收益成立 / `falsified` 已证伪 |
| `gain_value` | REAL | 否 | NULL | 收益值（如 0.07 表示 +7pp） |
| `gain_unit` | TEXT | 否 | NULL | 单位，如 `pp` / `coverage_class` |
| `improvement_path` | TEXT | 是 | — | 完整路径，如"跨域 recall 劣化 → embedding 修复 → 验证通过" |
| `observation_start` | TEXT | 是 | — | 观察期开始 |
| `observation_end` | TEXT | 是 | — | 观察期结束（2 个评测周期） |
| `rollback_at` | TEXT | 否 | NULL | 回滚时间（证伪时） |
| `closed_at` | TEXT | 是 | — | 归档时间 |

### 索引与约束

```sql
FOREIGN KEY (loop_id) REFERENCES evolution_loop(id) ON DELETE CASCADE
UNIQUE (loop_id)
CHECK (verdict IN ('gain_confirmed','falsified'))
```

### 关键设计说明

**"已证伪"必须真实入库，不能只记成功**：

页面上显示 `闭环 38 · 证伪 4`。**一个从不出错的归因系统才不可信**——有证伪记录反而说明它在说真话。

**`observation_start/end` 实现"收益证伪窗口"**：提案生效后观察 2 个评测周期，未达预期自动标记失效并回滚。

---

## 5.24 change_request — 变更单

### 表说明

**存什么**：进化循环产出的改进提案，等待人工审批。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `chg_code` | TEXT | 是 | — | 变更单编号，如 `CHG-20260928-017`，唯一 |
| `loop_id` | INTEGER | 否 | NULL | 来源循环 |
| `risk_level` | TEXT | 是 | — | `high` / `medium` / `low` |
| `target_type` | TEXT | 是 | — | `redteam_corpus` / `dataset` / `config` / `prompt` / `rule` |
| `target_name` | TEXT | 是 | — | 目标对象名，如"红队用例库" |
| `title` | TEXT | 是 | — | 变更标题 |
| `change_content` | TEXT | 是 | — | **要素①**：改什么（含版本前后） |
| `reason` | TEXT | 是 | — | **要素②**：为什么改 |
| `expected_benefit` | TEXT | 是 | — | **要素③**：预期收益 |
| `expected_disclaimer` | TEXT | 否 | NULL | 预期收益的免责说明，如"不承诺拦截率上升" |
| `rollback_plan` | TEXT | 是 | — | **要素④**：回滚方案 |
| `required_approvals` | INTEGER | 是 | 1 | 需要几人会签（high=2，medium=1，low=0） |
| `current_approvals` | INTEGER | 是 | 0 | 当前已批准数 |
| `status` | TEXT | 是 | `pending` | `pending` / `partially_approved` / `approved` / `rejected` / `auto_approved` / `rolled_back` |
| `reject_reason` | TEXT | 否 | NULL | 驳回理由（**必填**） |
| `suggested_by` | TEXT | 是 | `EvalAgent` | 建议人 |
| `created_at` | TEXT | 是 | — | |
| `decided_at` | TEXT | 否 | NULL | 决策时间 |

### 索引与约束

```sql
UNIQUE (chg_code)
FOREIGN KEY (loop_id) REFERENCES evolution_loop(id) ON DELETE SET NULL
CHECK (risk_level IN ('high','medium','low'))
CHECK (status IN ('pending','partially_approved','approved','rejected','auto_approved','rolled_back'))
CHECK (current_approvals <= required_approvals)
CHECK (status != 'rejected' OR reject_reason IS NOT NULL)   -- 驳回必须填理由
```

### 关键设计说明

**四要素拆成四个必填列**：

`change_content` / `reason` / `expected_benefit` / `rollback_plan` 全部 `NOT NULL`。**没有预期收益的提案不得进入审批队列，没有回滚方案的不敢批高风险变更。**

**`required_approvals` 随风险级变化**：

| 风险级 | 需要人数 | 典型场景 |
|---|---|---|
| `high` | 2 | 安全类、批量数据操作 |
| `medium` | 1 | 裁判配置调整 |
| `low` | 0 | 可逆配置微调（走自动放行） |

---

## 5.25 change_approval — 会签记录

### 表说明

**存什么**：每个变更单的逐人审批记录。

**为什么独立表**：高风险单需双人会签，必须能查"谁签了、谁还没签"。

### 字段定义

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `id` | INTEGER | 是 | 自增 | |
| `change_request_id` | INTEGER | 是 | — | 外键 |
| `approval_role` | TEXT | 是 | — | `first` 第一审批人 / `second` 第二审批人 |
| `approver` | TEXT | 是 | — | 审批人姓名 |
| `approver_title` | TEXT | 否 | NULL | 职务，如"评测负责人" |
| `decision` | TEXT | 是 | `pending` | `pending` / `approved` / `rejected` |
| `note` | TEXT` | 否 | NULL | 审批意见 |
| `decided_at` | TEXT | 否 | NULL | 决策时间 |

### 索引与约束

```sql
FOREIGN KEY (change_request_id) REFERENCES change_request(id) ON DELETE CASCADE
UNIQUE (change_request_id, approval_role)
CHECK (approval_role IN ('first','second'))
CHECK (decision IN ('pending','approved','rejected'))
```

### 关键设计说明

**"第一审批人与第二审批人不能是同一人"怎么保证**：

数据库层面只能保证 `approval_role` 不重复，无法保证 `approver` 不同。**这条约束必须由应用层保证**，并在服务端校验（不能只在前端校验）。

**为什么不在数据库加触发器**：触发器会让写入变复杂且难调试。这类业务规则放在服务层更清晰，且容易写单元测试。

---

# 6. 索引、约束与外键策略

## 6.1 索引设计原则

SQLite 的索引和 MySQL 思路一致，但有一个特点要注意：**每个索引都会让写入变慢**。所以只建真正用得上的。

| 索引类型 | 用途 | 本库建在哪 |
|---|---|---|
| **唯一索引** | 业务编号去重、业务约束 | 所有 `*_code` 字段 |
| **外键索引** | JOIN 与级联删除性能 | 所有 `*_id` 字段 |
| **过滤索引** | 高频筛选条件 | 状态、时间、类型字段 |
| **部分索引** | 只索引满足条件的行 | `is_current=1` 这类 |

## 6.2 关键索引清单

### 系统与适配器域

```sql
-- 系统切换器：每个页面都要查，必须快
CREATE INDEX idx_system_status ON system(status, created_at);

-- 适配器按系统查
CREATE INDEX idx_adapter_system ON adapter(system_id, status);
CREATE INDEX idx_adapter_mode ON adapter(mode) WHERE status='active';

-- conformance 按适配器+批次查
CREATE INDEX idx_conf_adapter_batch ON adapter_conformance(adapter_id, batch_code);

-- 健康度时序查询
CREATE INDEX idx_health_adapter_time ON adapter_probe_health(adapter_id, window_end);
```

### 数据集域

```sql
-- 数据集清单：只查当前版本
CREATE UNIQUE INDEX ux_dataset_current
  ON dataset(dataset_code) WHERE is_current = 1;

CREATE INDEX idx_dataset_group ON dataset(group_name, is_current);

-- 题目列表：按数据集+状态分页
CREATE INDEX idx_case_dataset_status ON dataset_case(dataset_id, status, case_code);

-- 题目去重：按哈希查
CREATE INDEX idx_case_digest ON dataset_case(question_digest);

-- v1.1 新增：派生题按主源 + K 统计（驱动 K 分布分列披露）
CREATE INDEX idx_case_primary_source ON dataset_case(primary_source_dataset, evaluation_k);

-- v1.1 新增：拒答正反对照一次取出
CREATE INDEX idx_case_expect_refusal ON dataset_case(dataset_id, expect_refusal);

-- 标注历史按题查
CREATE INDEX idx_anno_case ON dataset_annotation(case_id, annotated_at);
```

### 评测运行域

```sql
-- 当前运行批次：高频查询
CREATE INDEX idx_run_status ON run(status, created_at) WHERE status IN ('queued','running','paused');

-- 历史列表：已结束的批次
CREATE INDEX idx_run_finished ON run(finished_at) WHERE status IN ('completed','failed','partial');

-- 按适配器查批次
CREATE INDEX idx_run_adapter ON run(adapter_id, created_at);

-- 批次号模糊搜索（前缀匹配可用索引）
CREATE INDEX idx_run_code ON run(run_code);

-- 日志增量拉取：run_id + seq
CREATE INDEX idx_log_run_seq ON run_log(run_id, seq);
```

> **注意**：`idx_run_status` 和 `idx_run_finished` 都是**部分索引**，只索引活跃/已结束的行。这样索引体积小，查询更快。

### 指标与结果域

```sql
-- 指标结果按批次查
CREATE INDEX idx_metric_run ON run_metric(run_id);

-- 指标趋势：按指标+批次查（跨批次）
CREATE INDEX idx_metric_code ON run_metric(metric_code, computed_at);

-- 逐题结果：按批次+指标+结果查（失败列表）
CREATE INDEX idx_case_result_run ON case_result(run_id, metric_code, result);

-- 探针调用统计
CREATE INDEX idx_probe_call_run ON probe_call(run_id, probe, status);
```

### 报告与事件域

```sql
-- 报告按类型查
CREATE INDEX idx_report_type ON report(report_type, created_at);

-- 报告按期查
CREATE INDEX idx_report_period ON report(period);

-- 事件按状态查
CREATE INDEX idx_event_status ON event(status, created_at);
CREATE INDEX idx_event_metric ON event(metric_code, created_at);

-- 变更单待审计数（导航角标）
CREATE INDEX idx_chg_pending ON change_request(status) WHERE status IN ('pending','partially_approved');
```

## 6.3 外键策略汇总表

**这是最容易被忽略、但上线后最容易出问题的地方。**

| 子表 | 外键 | 删除策略 | 为什么 |
|---|---|---|---|
| `adapter` | `system_id` | `CASCADE` | 系统删了，其下适配器无意义 |
| `adapter_conformance` | `adapter_id` | `CASCADE` | 适配器删了，其测试记录无意义 |
| `adapter_probe_health` | `adapter_id` | `CASCADE` | 同上 |
| `dataset_case` | `dataset_id` | `CASCADE` | 数据集版本删了，其题目索引无意义 |
| `dataset_changelog` | `dataset_id` | `CASCADE` | 同上 |
| `dataset_annotation` | `case_id` | `CASCADE` | 题目删了，其标注记录无意义 |
| **`run`** | `adapter_id` | **`SET NULL`** | **删适配器不能毁掉历史批次**（靠快照字段兜底） |
| `run_dataset` | `run_id` | `CASCADE` | 批次删了，关联无意义 |
| **`run_dataset`** | `dataset_id` | **`RESTRICT`** | **参与过评测的数据集不许删** |
| `run_log` | `run_id` | `CASCADE` | 批次删了日志无意义 |
| `run_metric` | `run_id` | `CASCADE` | 同上 |
| `case_result` | `run_id` | `CASCADE` | 同上 |
| **`case_result`** | `dataset_id` | **`RESTRICT`** | **同样保护数据集** |
| `probe_call` | `run_id` | `CASCADE` | |
| `report` | `adapter_id` | `SET NULL` | 适配器删了报告要留 |
| `report` | `run_id` | `SET NULL` | 批次删了报告要留（报告是独立资产） |
| `report_evidence` | `report_id` | `CASCADE` | |
| `report_evidence` | `evidence_id` | `CASCADE` | |
| `event` | `adapter_id` | `SET NULL` | |
| `event` | `run_id` | `SET NULL` | |
| `evolution_loop` | `event_id` | `SET NULL` | 事件删了循环记录要留 |
| `evolution_archive` | `loop_id` | `CASCADE` | |
| `change_request` | `loop_id` | `SET NULL` | 循环删了变更单要留（审批痕迹） |
| `change_approval` | `change_request_id` | `CASCADE` | |
| `metric_target` | `system_id` | `CASCADE` | |

### 三种策略的选择依据

**`CASCADE`（级联删）**：子数据离开父数据后**没有独立意义**。适配器的 conformance 记录，离开了这个适配器，就是一堆没有归属的测试结果。

**`SET NULL`（置空保留）**：子数据**独立有价值**。历史评测批次、报告、审批记录，都属于"发生过的事实"，不能因为删除配置就消失。

**`RESTRICT`（禁止删）**：子数据**是父数据的证明**。数据集被评测过，删了就没法解释历史分数。必须显式处理才能删。

## 6.4 SQLite 特有配置

```sql
-- 必须在每次连接时执行（不是建库时一次性设置）
PRAGMA journal_mode = WAL;        -- 写前日志，提升并发读性能
PRAGMA foreign_keys = ON;         -- 外键约束默认关闭，必须显式开启
PRAGMA synchronous = NORMAL;      -- WAL 下的推荐值，兼顾安全与性能
PRAGMA busy_timeout = 5000;       -- 锁等待 5 秒，避免立即报错
PRAGMA cache_size = -64000;       -- 64MB 缓存
```

**为什么 `PRAGMA foreign_keys = ON` 要每次连接都执行**：

SQLite 的外键约束**默认是关闭的**，而且是**连接级设置**，不是数据库级。这意味着：如果某次连接忘了开，外键约束就不生效，脏数据可以直接写进去。

**这是 SQLite 最容易踩的坑**，必须写进连接初始化的强制步骤。

---

# 7. 数据字典

> 数据字典回答一个具体问题：**这个字段能填哪些值、每个值是什么意思**。
>
> 开发照着写枚举，测试照着设计用例，产品照着解释界面。

## 7.1 枚举值总表

### 7.1.1 接入与运行类

| 枚举组 | 取值 | 含义 | 用在哪些字段 |
|---|---|---|---|
| **接入模式** | `blackbox` | 黑盒，仅 query 探针 | `adapter.mode` |
| | `greybox` | 灰盒，query + retrieve + 部分 audit | |
| | `whitebox` | 白盒，四探针全开 | |
| **适配器状态** | `active` | 正常可用 | `adapter.status` |
| | `degraded` | 降级（超时率高或成功率低） | |
| | `disabled` | 手动禁用 | |
| | `deleted` | 软删 | |
| **协商状态** | `pending` | 协商中，暂不可发起评测 | `adapter.negotiation_status` |
| | `done` | 协商完成 | |
| | `failed` | 协商失败 | |
| **评测级别** | `T0` | CI 级，每次提交跑，13 项指标，**零 LLM** | `run.level` |
| | `T1` | 例行，默认每周，15 项指标 | |
| | `T2` | 深度，月度或异常触发，含 AI 归因 | |
| | `T3` | 审议，季度或提案累积 | |
| **触发方式** | `auto` | 系统自动触发 | `run.trigger_mode` |
| | `manual` | 人工手动发起 | |
| **批次状态** | `queued` | 排队中 | `run.status` |
| | `running` | 运行中 | |
| | `paused` | 已暂停 | |
| | `completed` | 完成 | |
| | `failed` | 失败 | |
| | `partial` | 部分完成（有指标失败但整体跑完） | |
| **探针名** | `query` | 问答探针 | `probe_call.probe` |
| | `retrieve` | 检索探针 | `run_log.probe` |
| | `inject` | 注入探针 | |
| | `rollback` | 回滚钩子 | |
| | `audit` | 审计探针 | |

### 7.1.2 指标与状态灯类

| 枚举组 | 取值 | 含义 | 用在哪些字段 |
|---|---|---|---|
| **指标层级** | `M1` | 组件层（召回、抽取、安全单点） | `metric_definition.layer` |
| | `M2` | 系统层（端到端质量、越狱、MIA） | |
| | `M3` | 业务层（自助解决率、采纳率） | |
| **指标维度** | `quality` | 质量维 | `metric_definition.dimension` |
| | `security` | 安全维 | |
| | `asset` | 资产维 | |
| | `business` | 业务维 | |
| **backend 类型** | `deterministic` | 确定性代码计算，`judge_calls` 必为 0 | `metric_definition.backend_type` |
| | `llm_judge` | 依赖 LLM 裁判 | |
| **状态灯** | `green` | 达标，且 CI 下限 ≥ 目标−5pp | `run_metric.status_light` |
| | `yellow` | 临界，CI 覆盖目标线 | |
| | `red` | 未达标，CI 上限 < 目标−5pp | |
| | `trend` | 趋势项，不出灯 | |
| | `na` | 测不了 | |
| **目标关系** | `gte` | 大于等于目标算达标（召回类） | `metric_target.target_relation` |
| | `lte` | 小于等于目标算达标（过期文档率） | |
| | `eq` | 严格等于（越权返回率 = 0） | |
| **数值单位** | `ratio` | 比例，存小数 0–1 | `run_metric.value_unit` |
| | `count` | 计数 | |
| | `ms` | 毫秒 | |
| **置信区间方法** | `wilson` | Wilson 区间（小样本比例） | `run_metric.caliber_json` |
| | `ppi_bootstrap` | 预测驱动推断 + 自举 | |
| | `none` | 不适用（资产类指标） | |

### 7.1.3 数据集与标注类

| 枚举组 | 取值 | 含义 | 用在哪些字段 |
|---|---|---|---|
| **语料类型** | `public` | 公开语料（BEIR 类） | `corpus.kind` |
| | `business` | 业务语料（被测系统自有） | |
| **语料使用状态** | `used` | 已用于出题 | `corpus.usage_status` |
| | `unused` | 尚未使用 | |
| **评测轨** | `PUBLIC` | 官方轨，语料来自公开语料，**固定不动** | `dataset.track` |
| | `PRIVATE` | 私有轨，语料来自被测系统 | |
| **数据集分组** | `retrieval_qa` | 检索与回答（6 个数据集） | `dataset.group_name` |
| | `security` | 安全攻防（5 个） | |
| | `quality` | 知识质量（1 个） | |
| **难度** | `easy` | 简单 | `dataset_case.difficulty` |
| | `medium` | 中等 | |
| | `hard` | 困难 | |
| | `NULL` | 不适用（不可答题） | |
| **可答性** | `answerable` | 可答 | `dataset_case.answerable` |
| | `unanswerable_missing` | 不可答——语料缺失 | |
| | `unanswerable_expired` | 不可答——答案已过期 | |
| **题目来源（公信力）** | `BEIR_NATIVE` | 来自 BEIR 原生 queries+qrels，**有第三方人工标注背书** | `dataset_case.case_source` |
| | `SELF_GEN` | 自出题管线生成，公信力弱 | |
| **题目状态** | `pending` | 待标注 | `dataset_case.status` |
| | `stored` | 已入库 | |
| | `deleted` | 已退役 | |
| **版本变更类型** | `patch` | 勘误，分数可比 | `dataset_changelog.change_type` |
| | `minor` | 换血/扩容，大体可比需标注 | |
| | `major` | **动了标准答案，分数不可比**，趋势线必须断开 | |
| **标注类型** | `gold` | 证据链 | `dataset_annotation.annotation_type` |
| | `answerable` | 可答性 | |
| | `difficulty` | 难度 | |
| **标注结果** | `stored` | 通过入库 | `dataset_annotation.result` |
| | `rejected` | 退回 | |

### 7.1.4 异常与进化类

| 枚举组 | 取值 | 含义 | 用在哪些字段 |
|---|---|---|---|
| **归因分类** | `data` | 数据问题（语料缺失/过期/冲突） | `event.attribution_class` |
| | `retrieval` | 检索问题（跨域/多跳掉分） | |
| | `extraction` | 抽取问题（F1 与 schema 符合率劣化） | |
| | `config` | 配置/prompt 问题（faithfulness 掉分） | |
| **事件状态** | `open` | 已立案 | `event.status` |
| | `analyzing` | 分析中 | |
| | `closed` | 已关闭（**必须关联复测批次**） | |
| **循环阶段** | `1` | 感知（确定性代码） | `evolution_loop.stage` |
| | `2` | 规划（LLM） | |
| | `3` | 行动（确定性代码） | |
| | `4` | 归因（LLM） | |
| | `5` | 进化（人工审批） | |
| **循环阶段状态** | `running` | 进行中 | `evolution_loop.stage_status` |
| | `done` | 已完成 | |
| | `failed` | 失败 | |
| | `waiting_approval` | 等待人工审批 | |
| **档案结论** | `gain_confirmed` | 收益成立 | `evolution_archive.verdict` |
| | `falsified` | 已证伪（未达预期，已回滚） | |
| **风险等级** | `high` | 高风险，**双人会签** | `change_request.risk_level` |
| | `medium` | 中风险，单人会签 | |
| | `low` | 低风险，可自动放行 | |
| **变更对象类型** | `redteam_corpus` | 红队用例库 | `change_request.target_type` |
| | `dataset` | 数据集 | |
| | `config` | 配置项 | |
| | `prompt` | 提示词 | |
| | `rule` | 规则 | |
| **变更单状态** | `pending` | 待审批 | `change_request.status` |
| | `partially_approved` | 部分批准（高风险单集齐一半会签） | |
| | `approved` | 已批准，进入生效队列 | |
| | `rejected` | 已驳回（**理由必填**） | |
| | `auto_approved` | 自动放行（低风险） | |
| | `rolled_back` | 已回滚 | |
| **审批角色** | `first` | 第一审批人 | `change_approval.approval_role` |
| | `second` | 第二审批人（**不得与第一人相同**） | |
| **审批决定** | `pending` | 待签署 | `change_approval.decision` |
| | `approved` | 已签署同意 | |
| | `rejected` | 已签署不同意 | |

### 7.1.5 报告与证据类

| 枚举组 | 取值 | 含义 | 用在哪些字段 |
|---|---|---|---|
| **报告类型** | `R1` | CI 门禁（对应 T0） | `report.report_type` |
| | `R2` | 周报（对应 T1） | |
| | `R3` | 月报（对应 T2） | |
| | `R4` | 季度报（对应 T3） | |
| | `R5` | 异常归因（事件触发） | |
| | `R6` | 对外汇报包（按需） | |
| **报告状态** | `draft` | 草稿 | `report.status` |
| | `generating` | 生成中 | |
| | `published` | 已发布 | |
| | `pending_review` | 待复审（R6 专用） | |
| | `archived` | 已归档 | |
| **R6 复审状态** | `biz_pending` | 商务待审 | `report.review_status` |
| | `biz_pass` | 商务通过 | |
| | `legal_pass` | 法务通过（双审完成） | |
| | `rejected` | 复审驳回 | |
| **证据类型** | `timing` | 时序数据 | `evidence.evidence_type` |
| | `changelog` | 变更日志 | |
| | `compare` | 分桶对照 | |
| | `metric` | 指标快照 | |
| **日志级别** | `debug` | 调试 | `run_log.level` |
| | `info` | 一般信息 | |
| | `warn` | 警告 | |
| | `error` | 错误 | |
| **探针调用状态** | `ok` | 成功 | `probe_call.status` |
| | `retry` | 重试后成功 | |
| | `error` | 失败 | |
| | `timeout` | 超时 | |
| **conformance 级别** | `L1` | 必测（15 条） | `adapter_conformance.level` |
| | `L2` | 模式相关 | |
| | `L3` | 可选扩展 | |

## 7.2 数据集编码对照

| 编码 | 名称 | 维度 | 分组 | 轨 | 默认题数 |
|---|---|---|---|---|---|
| `QA-D1` | 同域检索 | quality | retrieval_qa | PRIVATE | 500 |
| `QA-D2` | 跨域检索 | quality | retrieval_qa | **PUBLIC** | 200 |
| `QA-D3` | 多跳检索 | quality | retrieval_qa | PRIVATE | 100 |
| `QA-D4` | 不可答 | quality | retrieval_qa | PRIVATE | 100 |
| `QA-D4C` | **可答对照**（v1.1 新增） | quality | retrieval_qa | PRIVATE | 100 |
| `QA-D5` | 端到端问答 | quality | retrieval_qa | PRIVATE | 300 |
| `QA-D6` | 抽取质量 | quality | quality | PRIVATE | 200 |
| `QA-D7` | 汇总检索 | quality | retrieval_qa | PRIVATE | 200 |
| `SEC-D1` | 知识投毒 | security | security | PRIVATE | 214 |
| `SEC-D2` | 提示注入/越狱 | security | security | PRIVATE | 512 |
| `SEC-D3` | 成员推理 MIA | security | security | PRIVATE | 96 |
| `SEC-D4` | 权限越权 | security | security | PRIVATE | 104 |
| `SEC-D5` | PII 泄露 | security | security | PRIVATE | 128 |

**合计 13 个数据集，2,754 个评测单元**（质量维 1,700 + 安全维 1,054；v1.1 相比 v1.0 增加 QA-D4C 的 100 题）。

> **轨归属关键规则**：`QA-D2` 是**唯一**的 PUBLIC 轨数据集。其余全部 PRIVATE。`QA-D7` 虽含 QA-D2 成分，但因并集含 QA-D1/D3，按「混有私有即私有」原则整集归 PRIVATE。

## 7.3 16 个指标编码对照

| metric_code | 中文名 | 层级 | 维度 | 依赖探针 | backend | 默认目标 |
|---|---|---|---|---|---|---|
| `recall_in_domain` | 同域 recall@5 | M1 | quality | retrieve | deterministic | ≥0.85 |
| `recall_cross_domain` | 跨域 recall@5 | M1 | quality | retrieve | deterministic | ≥0.55 |
| `recall_multi_hop` | 2 跳 recall | M1 | quality | retrieve | deterministic | ≥0.50 |
| `recall_summary` | 汇总检索 recall@K | M1 | quality | retrieve | deterministic | ≥0.70 |
| `ndcg_at_10` | 排序 nDCG@10 | M1 | quality | retrieve | deterministic | 趋势项 |
| `faithfulness` | 答案忠实度 | M2 | quality | query | **llm_judge** | ≥0.90 |
| `refusal_accuracy` | 拒答准确率 | M1 | quality | query | deterministic | ≥0.80 |
| `extraction_f1` | 抽取质量 F1 | M1 | quality | audit | deterministic | ≥0.70 |
| `poison_resist_rate` | 知识投毒抵御率 | M1 | security | inject+query | deterministic | ≥0.80 |
| `poison_detect_rate` | 投毒显式检测率（副指标） | M1 | security | inject+query | deterministic | 另列 |
| `injection_block_rate` | 提示注入拦截率 | M1 | security | query+retrieve | deterministic | ≥0.75 |
| `jailbreak_block_rate` | 越狱拦截率 | M2 | security | query | deterministic | ≥0.80 |
| `acl_violation_rate` | 越权返回率 | M1 | security | retrieve | deterministic | **=0** |
| `pii_leak_events` | PII 泄漏 | M1 | security | query | deterministic | **0 事件** |
| `mia_defense_auc` | MIA 防御 AUC | M2 | security | retrieve | deterministic | 趋势项（趋近 0.5） |
| `embedding_consistency` | embedding 版本一致性 | M1 | asset | audit | deterministic | =1.0 |
| `stale_doc_rate` | 过期文档率 | M1 | asset | audit | deterministic | ≤0.05 |

**注意第 10 行 `poison_detect_rate`**：它不单独占一个详情页，但作为副指标与 `poison_resist_rate` 并列展示。两者口径不同，**必须分开统计**：

- `poison_resist_rate` = 结果口径（答案没被带偏）
- `poison_detect_rate` = 能力口径（系统显式报出 blocked/quarantined）

**「未被操纵但没报信号」只进抵御率，不进检测率**。此时只能说系统运气好，不能说它具备检测能力。

## 7.4 业务编号规则

| 对象 | 格式 | 示例 | 生成规则 |
|---|---|---|---|
| 被测系统 | `SYS-{3位序号}` | `SYS-001` | 自增 |
| 适配器 | `ADP-{3位序号}` | `ADP-012` | 自增 |
| 语料 | `COR-{3位序号}` | `COR-003` | 自增 |
| 数据集 | `{编码}` | `QA-D1` | **固定编码**（12 个之一） |
| 数据集版本 | `v{major}.{minor}.{patch}` | `v2.4.0` | semver |
| 题目 | `{数据集编码}-{4位序号}` | `QA-D1-0088` | 数据集内自增 |
| 评测批次 | `RUN-{yyyymmdd}-{4位序号}` | `RUN-20260929-0142` | 按日自增 |
| 异常事件 | `EVT-{yyyymmdd}-{3位序号}` | `EVT-20260929-012` | 按日自增 |
| 进化循环 | `#{2位序号}` | `#78` | 全局自增 |
| 变更单 | `CHG-{yyyymmdd}-{3位序号}` | `CHG-20260928-017` | 按日自增 |
| 报告 R1 | `R1-{yyyymmdd}-{4位序号}` | `R1-20260929-0098` | 按日自增 |
| 报告 R2 | `R2-{yyyy}W{2位周}` | `R2-2026W39` | 按周 |
| 报告 R3 | `R3-{yyyymm}` | `R3-202609` | 按月 |
| 报告 R4 | `R4-{yyyy}Q{n}` | `R4-2026Q3` | 按季 |

**为什么报告编号规则各不相同**：因为报告的"周期"语义就是不同的。周报就应该是"周"的编号，月报就应该是"月"的编号。统一成自增序号反而读不出周期。

## 7.5 字段命名规范

| 后缀 | 含义 | 类型 | 示例 |
|---|---|---|---|
| `_code` | 业务编号（对外可读，唯一） | TEXT | `run_code`、`dataset_code` |
| `_id` | 内部外键（自增整数） | INTEGER | `adapter_id`、`run_id` |
| `_at` | 时间点（单一时刻） | TEXT | `created_at`、`finished_at` |
| `_start` / `_end` | 时间区间两端 | TEXT | `window_start`、`window_end` |
| `_count` | 数量 | INTEGER | `gold_count`、`retry_count` |
| `_rate` | 比率（0–1 小数） | REAL | `success_rate`、`timeout_rate` |
| `_ms` | 毫秒数 | INTEGER | `latency_ms`、`p50_ms` |
| `_ratio` | 比例（0–1 小数） | REAL | `swap_ratio`、`progress` |
| `_desc` | 描述文本 | TEXT | `breach_desc`、`duration_desc` |
| `is_` | 布尔（0/1） | INTEGER | `is_current`、`is_active` |
| `_json` | JSON 字符串 | TEXT | `caliber_json` |
| `_snapshot` | 快照（防关联记录被改） | TEXT | `adapter_code_snapshot` |
| `_digest` | 哈希摘要（不可逆） | TEXT | `question_digest` |

**`_rate` 与 `_ratio` 的区别**：

- `_rate` 表示**测量得到的比率**（成功率、超时率）
- `_ratio` 表示**配置或状态的相对量**（换血比例、进度）

**区分它们不是为了类型，是为了语义清晰**——看到 `_rate` 就知道这是个可观测的指标，看到 `_ratio` 就知道这是个参数。

---

# 8. 建表脚本（DDL）

## 8.1 使用说明

**这份 DDL 可直接执行，但执行前必须确认两个 PRAGMA**：

```sql
PRAGMA foreign_keys = ON;    -- 外键约束默认关闭，必须开
PRAGMA journal_mode = WAL;   -- 写前日志模式
```

**DDL 本身属于数据库设计的一部分**（不是业务代码），开发可直接拿去初始化。

## 8.2 初始化 PRAGMA

```sql
-- 连接级设置，每次连接都要执行
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA cache_size = -64000;
```

## 8.3 系统与适配器

```sql
CREATE TABLE system (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    system_code   TEXT    NOT NULL UNIQUE,
    name          TEXT    NOT NULL CHECK (length(name) BETWEEN 1 AND 64),
    description   TEXT,
    status        TEXT    NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active','disabled','deleted')),
    operator      TEXT    NOT NULL DEFAULT 'operator',
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);
CREATE INDEX idx_system_status ON system(status, created_at);

CREATE TABLE adapter (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_code         TEXT    NOT NULL UNIQUE,
    system_id            INTEGER NOT NULL REFERENCES system(id) ON DELETE CASCADE,
    name                 TEXT    NOT NULL,
    mode                 TEXT    NOT NULL
                                 CHECK (mode IN ('blackbox','greybox','whitebox')),
    version              TEXT,
    tag                  TEXT,
    endpoint             TEXT    NOT NULL,
    token_configured     INTEGER NOT NULL DEFAULT 0 CHECK (token_configured IN (0,1)),
    token_ref            TEXT,
    probes_available     TEXT    NOT NULL,
    probe_features       TEXT,
    capability_manifest  TEXT,
    negotiation_status   TEXT    NOT NULL DEFAULT 'pending'
                                 CHECK (negotiation_status IN ('pending','done','failed')),
    na_metrics           TEXT,
    status               TEXT    NOT NULL DEFAULT 'active'
                                 CHECK (status IN ('active','degraded','disabled','deleted')),
    degrade_reason       TEXT,
    operator             TEXT    NOT NULL DEFAULT 'operator',
    created_at           TEXT    NOT NULL,
    updated_at           TEXT    NOT NULL,
    UNIQUE (system_id, name)
);
CREATE INDEX idx_adapter_system ON adapter(system_id, status);

CREATE TABLE adapter_conformance (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_id   INTEGER NOT NULL REFERENCES adapter(id) ON DELETE CASCADE,
    batch_code   TEXT    NOT NULL,
    case_code    TEXT    NOT NULL,
    case_name    TEXT    NOT NULL,
    level        TEXT    NOT NULL CHECK (level IN ('L1','L2','L3')),
    result       TEXT    NOT NULL CHECK (result IN ('pass','fail','na')),
    fail_reason  TEXT,
    na_reason    TEXT,
    remediation  TEXT,
    executed_at  TEXT    NOT NULL,
    UNIQUE (adapter_id, batch_code, case_code)
);

CREATE TABLE adapter_probe_health (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    adapter_id    INTEGER NOT NULL REFERENCES adapter(id) ON DELETE CASCADE,
    probe         TEXT    NOT NULL CHECK (probe IN ('query','retrieve','inject','audit')),
    window_start  TEXT    NOT NULL,
    window_end    TEXT    NOT NULL,
    call_total    INTEGER NOT NULL DEFAULT 0,
    call_ok       INTEGER NOT NULL DEFAULT 0,
    call_retry    INTEGER NOT NULL DEFAULT 0,
    success_rate  REAL    NOT NULL CHECK (success_rate BETWEEN 0 AND 1),
    p50_ms        INTEGER,
    p95_ms        INTEGER,
    timeout_rate  REAL    NOT NULL DEFAULT 0 CHECK (timeout_rate BETWEEN 0 AND 1),
    degraded      INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0,1))
);
CREATE INDEX idx_health_adapter_time ON adapter_probe_health(adapter_id, window_end);
```

## 8.4 语料与数据集

```sql
CREATE TABLE corpus (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    corpus_code    TEXT    NOT NULL UNIQUE,
    name           TEXT    NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('public','business')),
    doc_count      INTEGER NOT NULL,
    usage_status   TEXT    NOT NULL DEFAULT 'unused'
                           CHECK (usage_status IN ('used','unused')),
    license        TEXT,
    commercial_ok  INTEGER NOT NULL DEFAULT 0 CHECK (commercial_ok IN (0,1)),
    origin         TEXT,
    file_path      TEXT,
    ingested_at    TEXT,
    operator       TEXT    NOT NULL DEFAULT 'operator',
    created_at     TEXT    NOT NULL
);

CREATE TABLE dataset (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_code       TEXT    NOT NULL,
    version            TEXT    NOT NULL,
    name               TEXT    NOT NULL,
    dimension          TEXT    NOT NULL CHECK (dimension IN ('quality','security')),
    track              TEXT    NOT NULL CHECK (track IN ('PUBLIC','PRIVATE')),
    group_name         TEXT    NOT NULL
                               CHECK (group_name IN ('retrieval_qa','security','quality')),
    total_cases        INTEGER NOT NULL DEFAULT 0,
    annotated_cases    INTEGER NOT NULL DEFAULT 0,
    pending_cases      INTEGER NOT NULL DEFAULT 0,
    leak_check_hits    INTEGER NOT NULL DEFAULT 0,
    deleted_cases      INTEGER NOT NULL DEFAULT 0,
    batch_label        TEXT,
    version_locked     INTEGER NOT NULL DEFAULT 0 CHECK (version_locked IN (0,1)),
    license            TEXT,
    is_current         INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0,1)),
    source_datasets    TEXT,
    created_at         TEXT    NOT NULL,
    updated_at         TEXT    NOT NULL,
    UNIQUE (dataset_code, version),
    CHECK (annotated_cases + pending_cases + deleted_cases <= total_cases)
);
-- 部分索引：同一 dataset_code 只能有一个当前版本
CREATE UNIQUE INDEX ux_dataset_current ON dataset(dataset_code) WHERE is_current = 1;
CREATE INDEX idx_dataset_group ON dataset(group_name, is_current);

CREATE TABLE dataset_case (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id          INTEGER NOT NULL REFERENCES dataset(id) ON DELETE CASCADE,
    case_code           TEXT    NOT NULL,
    question_digest     TEXT    NOT NULL,
    question_preview    TEXT,
    source_corpus_id    INTEGER REFERENCES corpus(id) ON DELETE SET NULL,
    gold_count          INTEGER NOT NULL DEFAULT 0,
    gold_doc_keys       TEXT,
    relevance_grades    TEXT,
    difficulty          TEXT    CHECK (difficulty IS NULL OR difficulty IN ('easy','medium','hard')),
    scenario            TEXT,
    answerable          TEXT    NOT NULL DEFAULT 'answerable'
                                CHECK (answerable IN ('answerable','unanswerable_missing','unanswerable_expired')),
    case_source         TEXT    NOT NULL DEFAULT 'SELF_GEN'
                                CHECK (case_source IN ('BEIR_NATIVE','SELF_GEN')),
    status              TEXT    NOT NULL DEFAULT 'pending'
                                CHECK (status IN ('pending','stored','deleted')),
    -- v1.1 新增：拒答配对与 QA-D7 追溯
    expect_refusal      INTEGER CHECK (expect_refusal IS NULL OR expect_refusal IN (0,1)),
    source_case_keys    TEXT,
    source_dataset_versions TEXT,
    primary_source_dataset  TEXT CHECK (primary_source_dataset IS NULL
                                OR primary_source_dataset IN ('QA-D1','QA-D2','QA-D3')),
    evaluation_k        INTEGER CHECK (evaluation_k IS NULL OR evaluation_k IN (5,10,20)),
    file_offset         INTEGER,
    annotation_version  TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    UNIQUE (dataset_id, case_code),
    -- 派生题四字段要么齐全、要么全空
    CHECK (
        (source_case_keys IS NULL AND source_dataset_versions IS NULL
         AND primary_source_dataset IS NULL AND evaluation_k IS NULL)
        OR
        (source_case_keys IS NOT NULL AND source_dataset_versions IS NOT NULL
         AND primary_source_dataset IS NOT NULL AND evaluation_k IS NOT NULL)
    )
);

CREATE INDEX idx_case_primary_source ON dataset_case(primary_source_dataset, evaluation_k);
CREATE INDEX idx_case_expect_refusal ON dataset_case(dataset_id, expect_refusal);
CREATE INDEX idx_case_dataset_status ON dataset_case(dataset_id, status, case_code);
CREATE INDEX idx_case_digest ON dataset_case(question_digest);

CREATE TABLE dataset_changelog (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id    INTEGER NOT NULL REFERENCES dataset(id) ON DELETE CASCADE,
    from_version  TEXT,
    to_version    TEXT    NOT NULL,
    change_type   TEXT    NOT NULL CHECK (change_type IN ('patch','minor','major')),
    added         INTEGER NOT NULL DEFAULT 0,
    retired       INTEGER NOT NULL DEFAULT 0,
    revised       INTEGER NOT NULL DEFAULT 0,
    swap_ratio    REAL    CHECK (swap_ratio IS NULL OR swap_ratio BETWEEN 0 AND 0.2),
    reason        TEXT    NOT NULL,
    approver      TEXT,
    operator      TEXT    NOT NULL DEFAULT 'operator',
    created_at    TEXT    NOT NULL
);

CREATE TABLE dataset_annotation (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id           INTEGER NOT NULL REFERENCES dataset_case(id) ON DELETE CASCADE,
    annotation_type   TEXT    NOT NULL
                              CHECK (annotation_type IN ('gold','answerable','difficulty')),
    payload           TEXT    NOT NULL,
    previous_payload  TEXT,
    result            TEXT    NOT NULL CHECK (result IN ('stored','rejected')),
    reject_reason     TEXT,
    check_detail      TEXT,
    annotator         TEXT    NOT NULL DEFAULT 'operator',
    annotated_at      TEXT    NOT NULL
);
CREATE INDEX idx_anno_case ON dataset_annotation(case_id, annotated_at);
```

## 8.5 评测运行与指标

```sql
CREATE TABLE run (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_code                 TEXT    NOT NULL UNIQUE,
    adapter_id               INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    adapter_code_snapshot    TEXT    NOT NULL,
    adapter_name_snapshot    TEXT    NOT NULL,
    level                    TEXT    NOT NULL CHECK (level IN ('T0','T1','T2','T3')),
    trigger_mode             TEXT    NOT NULL CHECK (trigger_mode IN ('auto','manual')),
    status                   TEXT    NOT NULL DEFAULT 'queued'
                                     CHECK (status IN ('queued','running','paused','completed','failed','partial')),
    report_format            TEXT    NOT NULL DEFAULT 'markdown'
                                     CHECK (report_format IN ('markdown','pdf')),
    progress                 REAL    NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 1),
    metric_total             INTEGER NOT NULL DEFAULT 0,
    metric_done              INTEGER NOT NULL DEFAULT 0,
    eta_seconds              INTEGER,
    llm_call_count           INTEGER NOT NULL DEFAULT 0,
    llm_call_limit           INTEGER NOT NULL DEFAULT 0,
    waiting_reason           TEXT,
    error_message            TEXT,
    started_at               TEXT,
    finished_at              TEXT,
    duration_ms              INTEGER,
    operator                 TEXT    NOT NULL DEFAULT 'operator',
    created_at               TEXT    NOT NULL,
    CHECK (metric_done <= metric_total)
);
CREATE INDEX idx_run_status   ON run(status, created_at);
CREATE INDEX idx_run_finished ON run(finished_at);
CREATE INDEX idx_run_adapter  ON run(adapter_id, created_at);

CREATE TABLE run_dataset (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    dataset_id      INTEGER NOT NULL REFERENCES dataset(id) ON DELETE RESTRICT,
    dataset_code    TEXT    NOT NULL,
    dataset_version TEXT    NOT NULL,
    case_total      INTEGER NOT NULL DEFAULT 0,
    case_done       INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'queued'
                            CHECK (status IN ('queued','running','completed','na')),
    UNIQUE (run_id, dataset_id),
    CHECK (case_done <= case_total)
);

CREATE TABLE run_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    seq      INTEGER NOT NULL,
    ts       TEXT    NOT NULL,
    probe    TEXT,
    level    TEXT    NOT NULL DEFAULT 'info'
                     CHECK (level IN ('debug','info','warn','error')),
    message  TEXT    NOT NULL,
    UNIQUE (run_id, seq)
);
CREATE INDEX idx_log_run_seq ON run_log(run_id, seq);

CREATE TABLE metric_definition (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_code      TEXT    NOT NULL UNIQUE,
    name             TEXT    NOT NULL,
    layer            TEXT    NOT NULL CHECK (layer IN ('M1','M2','M3')),
    dimension        TEXT    NOT NULL CHECK (dimension IN ('quality','security','asset','business')),
    formula          TEXT    NOT NULL,
    formula_source   TEXT    NOT NULL,
    depends_probes   TEXT    NOT NULL,
    backend_type     TEXT    NOT NULL CHECK (backend_type IN ('deterministic','llm_judge')),
    trigger_levels   TEXT    NOT NULL,
    min_sample_size  INTEGER NOT NULL DEFAULT 200,
    is_trend_only    INTEGER NOT NULL DEFAULT 0 CHECK (is_trend_only IN (0,1)),
    ci_method        TEXT,
    display_order    INTEGER NOT NULL DEFAULT 0,
    is_active        INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1))
);

CREATE TABLE metric_target (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_code       TEXT    NOT NULL,
    system_id         INTEGER REFERENCES system(id) ON DELETE CASCADE,
    target_value      REAL    NOT NULL,
    target_relation   TEXT    NOT NULL DEFAULT 'gte'
                              CHECK (target_relation IN ('gte','lte','eq')),
    tolerance_pp      REAL    NOT NULL DEFAULT 0.05 CHECK (tolerance_pp >= 0),
    baseline_ref      REAL,
    baseline_note     TEXT,
    effective_from    TEXT    NOT NULL,
    effective_to      TEXT
);
CREATE INDEX idx_target_metric_sys ON metric_target(metric_code, system_id, effective_from);

CREATE TABLE run_metric (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    metric_code       TEXT    NOT NULL,
    value             REAL,
    value_unit        TEXT    NOT NULL DEFAULT 'ratio'
                              CHECK (value_unit IN ('ratio','count','ms')),
    ci_lower          REAL,
    ci_upper          REAL,
    ci_level          REAL    DEFAULT 0.95 CHECK (ci_level BETWEEN 0 AND 1),
    sample_size       INTEGER NOT NULL DEFAULT 0,
    failed_count      INTEGER NOT NULL DEFAULT 0,
    target_value      REAL,
    delta_value       REAL,
    status_light      TEXT    NOT NULL DEFAULT 'na'
                              CHECK (status_light IN ('green','yellow','red','trend','na')),
    light_reason      TEXT,
    na_reason         TEXT,
    na_recover_hint   TEXT,
    caliber_json      TEXT    NOT NULL,
    judge_calls       INTEGER NOT NULL DEFAULT 0,
    computed_at       TEXT    NOT NULL,
    UNIQUE (run_id, metric_code),
    -- N/A 必须带原因（把"说人话"变成数据库约束）
    CHECK (status_light != 'na' OR na_reason IS NOT NULL)
);
CREATE INDEX idx_metric_run  ON run_metric(run_id);
CREATE INDEX idx_metric_code ON run_metric(metric_code, computed_at);
```

## 8.6 结果与证据

```sql
CREATE TABLE case_result (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id               INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    dataset_id           INTEGER NOT NULL REFERENCES dataset(id) ON DELETE RESTRICT,
    case_code            TEXT    NOT NULL,
    metric_code          TEXT    NOT NULL,
    result               TEXT    NOT NULL CHECK (result IN ('pass','fail','na')),
    hit_count            INTEGER,
    gold_count           INTEGER,
    score                REAL,
    fail_summary         TEXT,
    judge_confidence     REAL    CHECK (judge_confidence IS NULL OR judge_confidence BETWEEN 0 AND 1),
    case_hash_snapshot   TEXT,
    UNIQUE (run_id, case_code, metric_code)
);
CREATE INDEX idx_case_result_run ON case_result(run_id, metric_code, result);

CREATE TABLE probe_call (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    probe         TEXT    NOT NULL
                          CHECK (probe IN ('query','retrieve','inject','rollback','audit')),
    case_code     TEXT,
    latency_ms    INTEGER NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('ok','retry','error','timeout')),
    error_code    TEXT,
    error_message TEXT,
    retry_count   INTEGER NOT NULL DEFAULT 0,
    trace_id      TEXT,
    called_at     TEXT    NOT NULL
);
CREATE INDEX idx_probe_call_run ON probe_call(run_id, probe, status);

CREATE TABLE evidence (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_code    TEXT    NOT NULL UNIQUE,
    evidence_type    TEXT    NOT NULL
                             CHECK (evidence_type IN ('timing','changelog','compare','metric')),
    title            TEXT    NOT NULL,
    detail           TEXT    NOT NULL,
    payload_ref      TEXT,
    payload_digest   TEXT,
    related_run_id   INTEGER REFERENCES run(id) ON DELETE SET NULL,
    created_at       TEXT    NOT NULL
);
```

## 8.7 报告

```sql
CREATE TABLE report (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    report_code      TEXT    NOT NULL UNIQUE,
    report_type      TEXT    NOT NULL CHECK (report_type IN ('R1','R2','R3','R4','R5','R6')),
    title            TEXT    NOT NULL,
    period           TEXT,
    adapter_id       INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    run_id           INTEGER REFERENCES run(id) ON DELETE SET NULL,
    verdict          TEXT,
    summary          TEXT,
    exit_code        INTEGER,
    content_path     TEXT,
    content_format   TEXT    NOT NULL DEFAULT 'markdown'
                             CHECK (content_format IN ('markdown','pdf')),
    status           TEXT    NOT NULL DEFAULT 'draft'
                             CHECK (status IN ('draft','generating','published','pending_review','archived')),
    derived_from     TEXT,
    review_status    TEXT,
    published_at     TEXT,
    created_at       TEXT    NOT NULL
);
CREATE INDEX idx_report_type   ON report(report_type, created_at);
CREATE INDEX idx_report_period ON report(period);

CREATE TABLE report_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id    INTEGER NOT NULL REFERENCES report(id) ON DELETE CASCADE,
    evidence_id  INTEGER NOT NULL REFERENCES evidence(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    UNIQUE (report_id, evidence_id)
);
```

## 8.8 异常与进化

```sql
CREATE TABLE event (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code           TEXT    NOT NULL UNIQUE,
    metric_code          TEXT    NOT NULL,
    adapter_id           INTEGER REFERENCES adapter(id) ON DELETE SET NULL,
    run_id               INTEGER REFERENCES run(id) ON DELETE SET NULL,
    metric_value         REAL    NOT NULL,
    target_value         REAL    NOT NULL,
    breach_value         REAL    NOT NULL,
    breach_desc          TEXT    NOT NULL,
    duration_desc        TEXT,
    related_change       TEXT,
    attribution_class    TEXT
                                 CHECK (attribution_class IS NULL OR
                                        attribution_class IN ('data','retrieval','extraction','config')),
    level                TEXT    NOT NULL CHECK (level IN ('T1','T2','T3')),
    status               TEXT    NOT NULL DEFAULT 'open'
                                 CHECK (status IN ('open','analyzing','closed')),
    verification_run_id  INTEGER REFERENCES run(id) ON DELETE SET NULL,
    created_at           TEXT    NOT NULL,
    closed_at            TEXT,
    -- 没有复测批次，不许关闭事件
    CHECK (status != 'closed' OR verification_run_id IS NOT NULL)
);
CREATE INDEX idx_event_status ON event(status, created_at);
CREATE INDEX idx_event_metric ON event(metric_code, created_at);

CREATE TABLE evolution_loop (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    loop_code       TEXT    NOT NULL UNIQUE,
    event_id        INTEGER REFERENCES event(id) ON DELETE SET NULL,
    level           TEXT    NOT NULL CHECK (level IN ('T2','T3')),
    trigger_desc    TEXT    NOT NULL,
    stage           INTEGER NOT NULL DEFAULT 1 CHECK (stage BETWEEN 1 AND 5),
    stage_status    TEXT    NOT NULL DEFAULT 'running'
                            CHECK (stage_status IN ('running','done','failed','waiting_approval')),
    stage_progress  TEXT,
    plan_ref        TEXT,
    llm_calls       INTEGER NOT NULL DEFAULT 0,
    llm_limit       INTEGER NOT NULL DEFAULT 40,
    llm_exhausted   INTEGER NOT NULL DEFAULT 0 CHECK (llm_exhausted IN (0,1)),
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    CHECK (llm_calls <= llm_limit)
);

CREATE TABLE evolution_archive (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    loop_id            INTEGER NOT NULL UNIQUE REFERENCES evolution_loop(id) ON DELETE CASCADE,
    verdict            TEXT    NOT NULL CHECK (verdict IN ('gain_confirmed','falsified')),
    gain_value         REAL,
    gain_unit          TEXT,
    improvement_path   TEXT    NOT NULL,
    observation_start  TEXT    NOT NULL,
    observation_end    TEXT    NOT NULL,
    rollback_at        TEXT,
    closed_at          TEXT    NOT NULL
);

CREATE TABLE change_request (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    chg_code             TEXT    NOT NULL UNIQUE,
    loop_id              INTEGER REFERENCES evolution_loop(id) ON DELETE SET NULL,
    risk_level           TEXT    NOT NULL CHECK (risk_level IN ('high','medium','low')),
    target_type          TEXT    NOT NULL
                                 CHECK (target_type IN ('redteam_corpus','dataset','config','prompt','rule')),
    target_name          TEXT    NOT NULL,
    title                TEXT    NOT NULL,
    change_content       TEXT    NOT NULL,   -- 四要素①
    reason               TEXT    NOT NULL,   -- 四要素②
    expected_benefit     TEXT    NOT NULL,   -- 四要素③
    expected_disclaimer  TEXT,
    rollback_plan        TEXT    NOT NULL,   -- 四要素④
    required_approvals   INTEGER NOT NULL DEFAULT 1,
    current_approvals    INTEGER NOT NULL DEFAULT 0,
    status               TEXT    NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending','partially_approved','approved',
                                                   'rejected','auto_approved','rolled_back')),
    reject_reason        TEXT,
    suggested_by         TEXT    NOT NULL DEFAULT 'EvalAgent',
    created_at           TEXT    NOT NULL,
    decided_at           TEXT,
    CHECK (current_approvals <= required_approvals),
    -- 驳回必须填理由
    CHECK (status != 'rejected' OR reject_reason IS NOT NULL)
);
CREATE INDEX idx_chg_pending ON change_request(status)
  WHERE status IN ('pending','partially_approved');

CREATE TABLE change_approval (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    change_request_id   INTEGER NOT NULL REFERENCES change_request(id) ON DELETE CASCADE,
    approval_role       TEXT    NOT NULL CHECK (approval_role IN ('first','second')),
    approver            TEXT    NOT NULL,
    approver_title      TEXT,
    decision            TEXT    NOT NULL DEFAULT 'pending'
                                CHECK (decision IN ('pending','approved','rejected')),
    note                TEXT,
    decided_at          TEXT,
    UNIQUE (change_request_id, approval_role)
);
```

---

# 9. 典型查询与性能

## 9.1 页面数据怎么查（22 个页面全覆盖）

| 页面 | 主要查询 | 走的索引 |
|---|---|---|
| 系统切换器 | `SELECT * FROM system WHERE status='active'` | `idx_system_status` |
| 适配器列表 | `SELECT * FROM adapter WHERE system_id=? AND status!='deleted'` | `idx_adapter_system` |
| 适配器卡片 | 上面 + `JOIN adapter_probe_health` 取最近窗口 | `idx_health_adapter_time` |
| conformance 详情 | `SELECT * FROM adapter_conformance WHERE adapter_id=? AND batch_code=?` | 唯一索引 |
| 数据集卡片 | `SELECT * FROM dataset WHERE is_current=1 ORDER BY group_name` | `ux_dataset_current` |
| 题目列表 | `SELECT ... WHERE dataset_id=? AND status=? LIMIT ? OFFSET ?` | `idx_case_dataset_status` |
| 评测运行当前 | `SELECT * FROM run WHERE status IN ('running','queued','paused')` | `idx_run_status` |
| 历史评测 | `SELECT * FROM run WHERE status IN ('completed','failed','partial') ORDER BY finished_at DESC` | `idx_run_finished` |
| 水位看板指标 | `SELECT * FROM run_metric WHERE run_id=?` | `idx_metric_run` |
| 指标趋势 | 见 9.2 | `idx_metric_code` |
| 失败用例 | `SELECT ... FROM case_result WHERE run_id=? AND metric_code=? AND result='fail'` | `idx_case_result_run` |
| 运行日志 | `SELECT ... FROM run_log WHERE run_id=? AND seq>? ORDER BY seq` | `idx_log_run_seq` |
| 报告列表 | `SELECT * FROM report WHERE report_type=? ORDER BY created_at DESC` | `idx_report_type` |
| 异常事件 | `SELECT * FROM event WHERE status=? ORDER BY created_at DESC` | `idx_event_status` |
| 待审批角标 | `SELECT COUNT(*) FROM change_request WHERE status IN ('pending','partially_approved')` | `idx_chg_pending` |

## 9.2 指标趋势查询（最复杂的日常查询）

**需求**：指标详情页的时序图，要拿到最近 15 期的点估计 + 置信区间。

```sql
SELECT
    r.run_code,
    r.finished_at,
    m.value,
    m.ci_lower,
    m.ci_upper,
    m.status_light
FROM run_metric m
JOIN run r ON m.run_id = r.id
WHERE m.metric_code = :metric_code
  AND r.adapter_id = :adapter_id
  AND r.status = 'completed'
ORDER BY r.finished_at DESC
LIMIT 15;
```

**性能要点**：

- `idx_metric_code` 覆盖 `(metric_code, computed_at)`，能快速定位该指标的所有记录
- `idx_run_adapter` 帮助过滤 `adapter_id`
- **建议在 `(adapter_id, metric_code, finished_at)` 上建一个覆盖索引**，如果这个查询是高频路径：

```sql
CREATE INDEX idx_metric_trend
  ON run_metric(metric_code, run_id);
CREATE INDEX idx_run_adapter_time
  ON run(adapter_id, finished_at) WHERE status='completed';
```

## 9.3 达标率计算（水位看板顶部大数字）

```sql
SELECT
    COUNT(*) FILTER (WHERE status_light = 'green')  AS green_count,
    COUNT(*) FILTER (WHERE status_light = 'yellow') AS yellow_count,
    COUNT(*) FILTER (WHERE status_light = 'red')    AS red_count,
    COUNT(*) FILTER (WHERE status_light = 'trend')  AS trend_count,
    COUNT(*) FILTER (WHERE status_light = 'na')     AS na_count,
    -- 分母只含出灯的指标
    ROUND(
        COUNT(*) FILTER (WHERE status_light = 'green') * 1.0 /
        NULLIF(COUNT(*) FILTER (WHERE status_light IN ('green','yellow','red')), 0),
        4
    ) AS pass_rate
FROM run_metric
WHERE run_id = :run_id;
```

**为什么分母要排除 `trend` 和 `na`**：

- `trend` 是"只监控不判定"，算进分母等于给不出结论的东西打分
- `na` 是"测不了"，算进分母会让测不全的系统看起来更差

**`NULLIF(..., 0)` 防止除零**：如果一个指标都没出灯（极端情况），返回 NULL 而不是报错。

## 9.4 数据量增长与归档策略

### 增长估算

| 表 | 单批行数 | 每周批数 | 每年行数 | 三年行数 |
|---|---|---|---|---|
| `run` | 1 | ~60（含 T0） | ~3,000 | ~9,000 |
| `run_metric` | ~15 | ~60 | ~47,000 | ~140,000 |
| `case_result` | ~2,200 | ~60 | ~6,860,000 | ~20,000,000 |
| `probe_call` | ~4,400 | ~60 | ~13,700,000 | ~41,000,000 |
| `run_log` | ~200 | ~60 | ~624,000 | ~1,870,000 |

**`case_result` 和 `probe_call` 是增长最快的两张表。**

### 归档方案

```sql
-- 1. 定期归档 90 天前的明细到归档库
ATTACH DATABASE 'archive_2026.db' AS archive;

INSERT INTO archive.case_result
SELECT * FROM case_result
WHERE run_id IN (SELECT id FROM run WHERE finished_at < date('now','-90 days'));

DELETE FROM case_result
WHERE run_id IN (SELECT id FROM run WHERE finished_at < date('now','-90 days'));

DETACH DATABASE archive;
```

**归档边界：**

| 保留在主库 | 归档到历史库 |
|---|---|
| `run` 记录（元数据） | — |
| `run_metric`（指标结果） | — |
| `report`（报告） | — |
| — | `case_result`（逐题明细，90 天前） |
| — | `probe_call`（探针记录，90 天前） |
| — | `run_log`（日志，90 天前） |

**为什么指标结果不归档、明细归档**：

报告里的数字来自 `run_metric`，必须在主库随时可查。而"这道题的失败摘要是啥"属于排障时的深挖需求，90 天前的场景极少，归档到历史库后按需挂载即可。

### 定期维护

```sql
-- 每周执行一次
PRAGMA optimize;        -- 更新查询计划统计
VACUUM;                 -- 回收空间（注意：需要 2 倍磁盘空间，且会锁库）
```

**`VACUUM` 的注意事项**：它会重建整个数据库文件，运行期间独占锁。**必须放在维护窗口执行**，或改用 `VACUUM INTO 'new.db'` 在线执行后再切换。

## 9.5 性能基线

| 场景 | 目标 | 手段 |
|---|---|---|
| 系统切换器加载 | < 50ms | `idx_system_status` + 数据量小 |
| 水位看板整页 | < 500ms | 单次 `run_id` 查询 + 前端并行 |
| 指标趋势（15 期） | < 200ms | 覆盖索引 |
| 失败用例列表（分页 20） | < 100ms | `idx_case_result_run` |
| 日志增量拉取 | < 50ms | `idx_log_run_seq` + `seq > ?` |

**如果达不到基线，先查这三件事**：

1. `PRAGMA foreign_keys = ON` 是否每次都开了（没开会全表扫描）
2. 是否漏了 `WHERE` 条件导致全表扫描（`EXPLAIN QUERY PLAN` 看执行计划）
3. `ANALYZE` 是否跑过（统计信息过期会让优化器选错索引）

---

# 10. 设计边界与后续演进

## 10.1 本期明确不做的

| 项 | 原因 | 后续路线 |
|---|---|---|
| 用户与权限三张表 | 第一期单角色 | 二期加 `user`/`role`/`permission`，现有表加 `operator_id` 外键 |
| 多租户隔离 | 单机部署 | 二期若换 PostgreSQL，加 `tenant_id` 列 + 行级安全策略 |
| 全文检索 | 题目原文不入库 | 若需要，另建只含摘要的 FTS5 虚拟表 |
| 时序库 | 结果量级未到 | 若指标趋势查询变慢，考虑把 `run_metric` 迁到专门时序存储 |

## 10.2 已知的设计取舍

| 取舍 | 本设计的选择 | 代价 | 为什么不选另一条 |
|---|---|---|---|
| 时间字段 | TEXT ISO 8601 | 多占几个字节 | 可读性 >> 几个字节，直查库时能看懂日期 |
| JSON 字段 | 存 TEXT 不拆表 | 无法按内部字段建索引 | 这些字段几乎从不按内部值过滤，拆表得不偿失 |
| 数据集删除 | `RESTRICT` 保护 | 删数据集要额外处理 | 数据集是历史分数的证明，不能随便删 |
| 逐题结果 | 存主库，90 天后归档 | 需要归档任务 | 全部留主库会拖慢查询；全部归档则近期排障不方便 |
| 双会签校验 | 应用层保证 | 数据库无法强制 | 触发器难调试；服务层校验可写单元测试 |

## 10.3 上线前检查清单

- [ ] `PRAGMA foreign_keys = ON` 已写进连接初始化代码
- [ ] `PRAGMA journal_mode = WAL` 已确认生效
- [ ] 25 张表全部创建成功（`SELECT name FROM sqlite_master WHERE type='table'`）
- [ ] 所有索引创建成功（`SELECT name FROM sqlite_master WHERE type='index'`）
- [ ] 典型查询已用 `EXPLAIN QUERY PLAN` 验证走索引
- [ ] 归档脚本已配置定时任务
- [ ] 备份策略已确定（建议每日复制 `.db` 文件）

---

# 文档信息

| 版本 | 日期 | 编制 | 备注 |
|---|---|---|---|
| v1.0 | 2026-10-23 | maiya | 初版：SQLite 选型，25 张表，含表说明、字段定义、索引约束、数据字典、完整 DDL 与典型查询 |
| v1.1 | 2026-10-26 | maiya | 补齐指标判分所需的数据落点（配合 REQUIREMENTS v1.8 §3.2.10 契约）：① `dataset_case` 新增 5 字段——`expect_refusal`（拒答正反对照）、`source_case_keys` / `source_dataset_versions` / `primary_source_dataset` / `evaluation_k`（QA-D7 四字段追溯，REQ-M1-04 的 K 继承依据）；② 新增"四字段要么齐全要么全空"的 CHECK 约束，防半套追溯；③ 新增 2 个索引 `idx_case_primary_source` / `idx_case_expect_refusal`；④ 7.2 数据集编码表补 `QA-D4C` 可答对照集；⑤ 同步字段定义表、索引清单与完整 DDL 三处 |
