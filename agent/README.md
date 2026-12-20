# OpenKB-Eval

**开源的知识库质量评测工具:给它一个被测知识库的适配器,它输出一组可解释、可复现、可审计的指标数字。**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Data: CC-BY-4.0](https://img.shields.io/badge/Data-CC--BY_4.0-lightgrey.svg)](LICENSE-DATA.md)

## 三条产品主张

| 主张 | 含义 |
|---|---|
| **黑盒优先** | 不关心被测系统用什么向量库/重排模型,适配器抹平一切差异 |
| **确定性判分** | 核心指标由确定性代码计算,LLM 不参与分数计算 |
| **诚实的不完整** | 探针缺失时标 N/A 并说明原因,不隐藏、不伪造、不计入分母 |

## 当前状态(重要)

> **仓库处于 0.2.0 骨架期**:只有 **EvalAgent 五阶段闭环**为真实实现(LLM 与工具为 Mock,
> 产出的所有数字都是模拟数据),其余分层包为规划占位。不存在真实 Probe / Metric / Dataset 接入,
> 也不写正式评测结果。运行记录 `AgentRunLog` 带 `MockBoundary`,预览页强制显示 `[MOCK-RUN]`。
> 进化闭环（裁判重校准 / 阈值 / 红队库三类变更对象的实施、撤销、复测与归档）已接通真实执行端。

| 分层 | 目录 | 状态 |
|---|---|---|
| 应用层(EvalAgent) | `src/openkb_eval/evolve/` | ✅ 真实实现(LLM/工具 Mock) |
| 领域层(模型/注册表) | `src/openkb_eval/core/` | ✅ 真实实现 |
| 领域层(指标/数据集) | `src/openkb_eval/metrics/`、`datasets/` | ⛔ 规划占位 |
| 契约层 / 适配层 | `src/openkb_eval/probes/`、`adapters/` | ⛔ 规划占位 |
| 应用层(编排/报告/裁判) | `src/openkb_eval/engine/`、`report/`、`judge/` | ⛔ 规划占位 |
| CLI | `src/openkb_eval/cli/` | ⛔ 入口预留,子命令未实现 |
| 测试替身 | `src/openkb_eval/testing/` | ✅ `MockAdapter` / `FaultyAdapter` |

## 60 秒开始

```bash
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"                         # 单一依赖来源:pyproject.toml
pytest                                          # 测试 + 覆盖率
python -m openkb_eval.evolve.demo               # 五阶段 Mock 闭环,退出码 0=通过
```

预览服务(只读展示,非 Web 管理端):

```bash
python app.py                                   # 监听 $FLASK_PORT,默认 8000
# 未安装 flask 时: pip install -r requirements.txt（仅供预览/快速试跑,不是项目依赖来源）
```

> `openkb-eval` 命令入口(`cli.main:app`)已预留,需 `pip install -e ".[cli]"`;
> 子命令尚未实现,实际可用性以 `src/openkb_eval/cli/commands/` 为准。

Demo 正常输出(节选):

```
[MOCK-RUN] 这是一次模拟运行，不调用真实模型，也不写入正式评测结果。
[MOCK-RUN] run_id=RUN-MOCK-0001 terminal_state=COMPLETED
阶段：
  - PERCEIVING   executor=DETERMINISTIC status=INCIDENT
  - PLANNING     executor=LLM           status=PLAN_OK
  - ACTING       executor=DETERMINISTIC status=ACTION_OK
  - ATTRIBUTING  executor=LLM           status=ATTRIBUTED
  - EVOLVING     executor=HITL          status=QUEUED
```

## 仓库结构

```
src/openkb_eval/   核心包:core / probes / adapters / datasets / metrics / engine / report / evolve / judge / cli / testing
benchmarks/        公共基准集(CC-BY-4.0,与代码许可物理分离)
tests/             unit / integration / conformance 三层测试(+ unit/evolve、unit/testing)
config/rules/      劣化规则示例(外置 YAML,代码中无阈值)
fixtures/          Mock 场景(指标序列 + 工具返回 + LLM 预置输出)
docs/              契约文档(git 为权威源);docs/public/ 为开源用户文档
adr/               架构决策记录
app.py / boot.py   只读预览服务及其启动引导
```

## 分层依赖(铁律,CI 由 import-linter 强制)

```
cli → engine/report/evolve/judge → metrics/datasets/core → probes → adapters
```

- `metrics/` 禁止 import `adapters/` 与 `judge/`(确定性判分保证)
- `adapters/` 只认 `probes/` 契约;`engine/` 是唯一装配点
- 合约定义见 `pyproject.toml` 的 `[tool.importlinter]`;本地运行 `lint-imports` 即可验证

## 文档与设计依据说明

- 架构与目录依据:《Python 开源工程规划》§2.1(目录)/ §3.1(分层)/ §4(依赖)——该文档位于 **sit 分支** `docs/`,
  当前代码工作区不含 `docs/`;EvalAgent 业务口径依据《EvalAgent 设计方案 v3.0》。
- **待补充**:原骨架提交引用的《项目目录结构设计说明》在仓库任何分支均不存在,
  相关引用已改指向上述上位文档;如需保留该文档,请补入后再恢复引用。
- 待确认事项(judge/ 与 evolve/llm 的职责边界、faithfulness 归属)在本次融合报告中登记。

## 许可

代码 Apache 2.0;数据 CC-BY-4.0;第三方语料遵循原始许可(见 `benchmarks/manifest.json`)。
