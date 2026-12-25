# OpenKB-Eval 数据库 ER 图

> 依据 `table_design.docx`（25 张表 / 38 条关联）绘制。图形版见 `docs/database_er.svg`、`docs/database_er.png`；可编辑源见 `docs/database_er.drawio`（draw.io / diagrams.net 双击即开）；本文件是同一份结构的 Mermaid 源，只保留主键与外键，便于评审与版本管理。

## 关系读法

- `||--o{`：左端「一」，右端「多」，与图中「竖线＝一、鸦爪＝多」一致；
- `..` 表示文档指出但尚未建的关系（EvalAgent 诊断依据哪次运行）；
- 完整字段清单见图形版，本文件不重复列非键字段。

## 主键 / 外键关系

```mermaid
erDiagram
  app_user {
    bigserial id PK
  }
  tested_system {
    bigserial id PK
  }
  adapter {
    bigserial id PK
    bigint system_id FK
  }
  adapter_probe {
    bigserial id PK
    bigint adapter_id FK
  }
  corpus {
    bigserial id PK
  }
  dataset {
    bigserial id PK
  }
  dataset_version {
    bigserial id PK
    bigint dataset_id FK
    bigint parent_version_id FK
  }
  dataset_change_log {
    bigserial id PK
    bigint dataset_id FK
    bigint version_id FK
  }
  question {
    bigserial id PK
    bigint dataset_id FK
  }
  question_source {
    bigserial id PK
    bigint question_id FK
    bigint corpus_id FK
  }
  dataset_version_question {
    bigint dataset_version_id PK
    bigint question_id PK
  }
  metric_definition {
    bigserial id PK
  }
  eval_task {
    bigserial id PK
    bigint system_id FK
    bigint adapter_id FK
    bigint created_by FK
  }
  eval_run_dataset {
    bigint run_id PK
    bigint dataset_id PK
    bigint dataset_version_id FK
  }
  eval_run {
    bigserial id PK
    bigint task_id FK
    bigint system_id FK
    bigint adapter_id FK
  }
  run_log {
    bigserial id PK
    bigint run_id FK
  }
  run_metric {
    bigint run_id PK
    bigint metric_id PK
    bigint dataset_version_id FK
  }
  question_result {
    bigserial id PK
    bigint run_id FK
    bigint metric_id FK
    bigint question_id FK
    bigint dataset_version_id FK
  }
  anomaly_event {
    bigserial id PK
    bigint run_id FK
    bigint metric_id FK
    bigint system_id FK
  }
  report {
    bigserial id PK
    bigint system_id FK
  }
  report_run {
    bigint report_id PK
    bigint run_id PK
  }
  evalagent_loop {
    bigserial id PK
  }
  evalagent_change_order {
    bigserial id PK
    bigint loop_id FK
    bigint approver_id FK
  }
  evalagent_activity {
    bigserial id PK
    bigint loop_id FK
  }
  evalagent_archive {
    bigserial id PK
    bigint loop_id FK
  }
  app_user ||--o{ eval_task : "created_by"
  app_user ||--o{ evalagent_change_order : "approver_id"
  tested_system ||--o{ adapter : "system_id"
  tested_system ||--o{ eval_task : "system_id"
  tested_system ||--o{ eval_run : "system_id"
  tested_system ||--o{ report : "system_id"
  tested_system ||--o{ anomaly_event : "system_id"
  adapter ||--o{ adapter_probe : "adapter_id"
  adapter ||--o{ eval_task : "adapter_id"
  adapter ||--o{ eval_run : "adapter_id"
  corpus ||--o{ question_source : "corpus_id"
  dataset ||--o{ dataset_version : "dataset_id"
  dataset ||--o{ dataset_change_log : "dataset_id"
  dataset ||--o{ question : "dataset_id"
  dataset_version ||--o{ dataset_version_question : "dataset_version_id"
  dataset_version ||--o{ dataset_change_log : "version_id"
  dataset_version ||--o{ eval_run_dataset : "dataset_version_id"
  dataset_version ||--o{ run_metric : "dataset_version_id"
  dataset_version ||--o{ question_result : "dataset_version_id"
  dataset_version ||--o{ dataset_version : "parent_version_id"
  question ||--o{ dataset_version_question : "question_id"
  question ||--o{ question_source : "question_id"
  question ||--o{ question_result : "question_id"
  metric_definition ||--o{ run_metric : "metric_id"
  metric_definition ||--o{ question_result : "metric_id"
  metric_definition ||--o{ anomaly_event : "metric_id"
  eval_task ||--o{ eval_run : "task_id"
  eval_run ||--o{ eval_run_dataset : "run_id"
  eval_run ||--o{ run_log : "run_id"
  eval_run ||--o{ run_metric : "run_id"
  eval_run ||--o{ question_result : "run_id"
  eval_run ||--o{ report_run : "run_id"
  eval_run ||--o{ anomaly_event : "run_id"
  report ||--o{ report_run : "report_id"
  evalagent_loop ||--o{ evalagent_change_order : "loop_id"
  evalagent_loop ||--o{ evalagent_activity : "loop_id"
  evalagent_loop ||--o{ evalagent_archive : "loop_id"
  evalagent_loop }o..o{ eval_run : "待补充：诊断依据哪次运行"
```

## 表清单

| 模块 | 表 | 中文 | 字段数 | 键 |
|---|---|---|---|---|
| 接入管理 | `app_user` | 平台用户 | 6 | id(PK) |
| 接入管理 | `tested_system` | 被测系统 | 8 | id(PK) |
| 接入管理 | `adapter` | 适配器 | 14 | id(PK)、system_id(FK) |
| 接入管理 | `adapter_probe` | 适配器探针能力 | 8 | id(PK)、adapter_id(FK) |
| 数据集管理 | `corpus` | 语料仓 | 8 | id(PK) |
| 数据集管理 | `dataset` | 数据集 | 8 | id(PK) |
| 数据集管理 | `dataset_version` | 数据集版本 | 8 | id(PK)、dataset_id(FK)、parent_version_id(FK) |
| 数据集管理 | `dataset_change_log` | 数据集变更日志 | 7 | id(PK)、dataset_id(FK)、version_id(FK) |
| 数据集管理 | `question` | 测试题目 | 13 | id(PK)、dataset_id(FK) |
| 数据集管理 | `question_source` | 题目来源 | 6 | id(PK)、question_id(FK)、corpus_id(FK) |
| 数据集管理 | `dataset_version_question` | 版本题目关联 | 3 | dataset_version_id(PK,FK)、question_id(PK,FK) |
| 指标定义 | `metric_definition` | 指标定义 | 13 | id(PK) |
| 测评执行 | `eval_task` | 测评任务 | 10 | id(PK)、system_id(FK)、adapter_id(FK)、created_by(FK) |
| 测评执行 | `eval_run_dataset` | 运行数据集关联 | 3 | run_id(PK,FK)、dataset_id(PK,FK)、dataset_version_id(FK) |
| 测评执行 | `eval_run` | 测评运行 | 20 | id(PK)、task_id(FK)、system_id(FK)、adapter_id(FK) |
| 测评执行 | `run_log` | 运行日志 | 5 | id(PK)、run_id(FK) |
| 结果与分析 | `run_metric` | 运行指标 | 15 | run_id(PK,FK)、metric_id(PK,FK)、dataset_version_id(FK) |
| 结果与分析 | `question_result` | 逐题测评结果 | 15 | id(PK)、run_id(FK)、metric_id(FK)、question_id(FK)、dataset_version_id(FK) |
| 报告 | `anomaly_event` | 异常事件 | 12 | id(PK)、run_id(FK)、metric_id(FK)、system_id(FK) |
| 报告 | `report` | 测评报告 | 10 | id(PK)、system_id(FK) |
| 报告 | `report_run` | 报告运行关联 | 2 | report_id(PK,FK)、run_id(PK,FK) |
| EvalAgent | `evalagent_loop` | 诊断循环 | 13 | id(PK) |
| EvalAgent | `evalagent_change_order` | 变更单 | 15 | id(PK)、loop_id(FK)、approver_id(FK) |
| EvalAgent | `evalagent_activity` | 活动记录 | 6 | id(PK)、loop_id(FK) |
| EvalAgent | `evalagent_archive` | 进化档案 | 6 | id(PK)、loop_id(FK) |

## 结构缺口（文档已指出，图中以虚线或脚注标注）

1. `eval_run` 缺少运行快照：适配器配置、能力声明、被测系统版本、指标规则版本；
2. `metric_definition.formula` 可被覆盖，历史结果无法复现，建议加不可变版本；
3. `question_result` 内嵌请求/响应/证据，缺独立探针调用明细表（重试与清理记录无处安放）；
4. `dataset_version` 缺内容哈希与冻结时间，跨版本复现不严格；
5. `evalagent_loop` 未关联 `eval_run`，诊断循环无法回溯依据的测评批次。
