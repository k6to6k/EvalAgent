# S2 工作区强制规则（99852 起实际生效）

> 本文件位于工作区根目录，在每次任务启动时自动加载。详细版见 `customer-private/S2工作区持久工作说明.md`。

## 发送前必须核验（程序强制，非提醒）

1. **模型请求**：`OpenAICompatProvider.complete()` 内 `_quota_pre_send_guard()` 在 SDK 调用前强制检查全局暂停/授权账本/额度/互斥锁。无有效账本=零发送。
2. **非空目录**：`quota.py guard_nonempty_dir()` 禁止 rmtree 或覆盖已有运行目录。重启只读账本跳过已完成任务。
3. **打包门禁**：`delivery_integrity.py pre_package_gate()` 在写 ZIP 前检查源 chunk 正文非空/SHA 一致/span 可定位/答案字段非空/修订清单对应实际候选/null 条文。

## 禁止行为（违反即事故）

- ❌ 对非空运行目录 rmtree/清空/覆盖后重执行（99836 事故根因）
- ❌ 无授权账本发送模型请求（99850 起 Provider 构造自动加载，authorized=0 拒绝）
- ❌ 硬编码候选编号起始值（统一从 scan_qad3_allocated_ids 双根扫描分配）
- ❌ 以空字符串/null/"见 run 目录"替代实际源正文交付
- ❌ 以修订说明替代实际候选对象交付
- ❌ 把"测试全绿"或"gate PASS"等同于"ZIP 解压后内容完整"——交付检查须实际解压复验
- ❌ 输出截断后不核实际执行状态就重跑（head 截断≠进程未完成）
- ❌ 在全局暂停期间发起任何模型请求（恢复须用户明确指示并移除暂停文件）

## 完成的三个层级

| 层级 | 含义 | 证据 |
|---|---|---|
| 代码完成 | 修改已 commit/push | git log + 测试通过 |
| 真实入口验证 | 改动在实际发送/打包路径生效 | provider.complete() 或 package_with_gate() 走通 |
| 最终产物验证 | 实际 ZIP 解压后内容完整 | 独立解压 + pre_package_gate 0 违规 |

报告只写实际完成层级，列未完成项。

## 同类问题根因分类

遇到反馈先判断层级：
- **单题内容** → 修该题，不动公共入口
- **导出/打包** → 修 delivery_integrity.py 门禁，覆盖所有后续包
- **公共执行入口** → 修 provider.py / quota.py / pack_runner.py，覆盖所有题型
- **历史记录误读** → 更正记录，不修代码

## 事故→持续约束映射

| 事故 | 规则 | 执行位置 | 回归测试 |
|---|---|---|---|
| 99836 删档重跑 | guard_nonempty_dir | quota.py | test_s2_quota_99848.py |
| 99836 额度绕过 | QuotaLedger + _quota_pre_send_guard | provider.py + quota.py | test_s2_provider_closed_loop_99850.py |
| 编号撞号 | scan_qad3_allocated_ids 双根扫描 | qad3.py | test_s2_d5_allocator_scope_98973.py |
| 空正文交付 | check_source_chunks | delivery_integrity.py | test_s2_gate_source_99817.py |
| 摘要取中间对象 | check_canonical_recompute | delivery_integrity.py | test_s2_delivery_integrity_99158.py |
| 修订说明无候选 | check_revision_manifest | delivery_integrity.py | test_s2_gate_source_99817.py |
| 状态误报 | 实际 ZIP 解压复验 | S2工作区持久工作说明.md 规则2 | 人工（程序无法替代） |

## 工作区路径

- 语料（受控）：`customer-private/gen_run/v2_input_97777/` + `batch_input_96257/`
- 执行记录：`customer-private/B-*.json`（权威状态——任务开始读当前状态，不按旧报告推断）
- 代码仓：`ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2/`
- 交付包：`customer-private/*.zip`（每次交付后独立解压复验）
