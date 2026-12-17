# 贡献指南

感谢关注 OpenKB-Eval!最欢迎的三类贡献:

## 1. 贡献适配器(价值最高)

1. 阅读适配器协议规范(在 sit 分支 `docs/` 契约文档中):四探针(query/retrieve/inject/audit)签名已冻结,只增不破
2. 参考实现目录 `src/openkb_eval/adapters/reference/` 目前只有占位,**尚未提供可抄代码**(M2)
3. 用 `openkb_eval.testing` 的 `MockAdapter` / `FaultyAdapter` 自测工具失败与契约违规路径
4. 适配器一致性测试入口 `tests/conformance/`,用例清单随《适配器协议规范》定稿后补全(M2)

## 2. 贡献指标

- 指标注册必须五要素齐全:口径定义/适用层级/依赖探针/backend 来源/适用触发级别
- 核心指标必须是确定性判分;LLM 参与的指标归入 `judge/` 并在报告标注
- `metrics/` 必须保持确定性(同输入两次结果逐位相等),且**不得 import `adapters/` 与 `judge/`**(CI 由 import-linter 强制)
- 每个指标附 3–5 个手工算过的微型样例(单测对拍)
- 当前 `metrics/` 为规划阶段(M3),尚无已实现指标

## 3. 贡献语料

- 先过许可核查(禁商用不收),再登记 `benchmarks/manifest.json`

## 4. 贡献 Agent 能力(EvalAgent)

- 先读 `src/openkb_eval/evolve/README.md`(模块开发文档:源码导航 / 执行流程 / 接口与测试入口)
- 五阶段源码在 `src/openkb_eval/evolve/stages/`;工具契约在 `src/openkb_eval/core/registry.py` 与 `core/tool_result.py`
- 修改后必须保持:失败不伪造成功、提案停在待审批、Mock 运行带 `[MOCK-RUN]` 标记

## 开发流程

```bash
pip install -e ".[dev]"          # 运行时 + 开发依赖（单一来源：pyproject.toml）
pre-commit install               # 本地钩子：ruff / mypy
pytest                           # 测试 + 覆盖率（addopts 已含 --cov，门槛见 pyproject）
ruff check src tests app.py boot.py && ruff format --check src tests app.py boot.py
mypy src                         # 与 CI 一致；本地全量可用 mypy（含 tests）
lint-imports                     # 架构契约（ADR-0001 三条铁律 + 五层单向依赖）
python -m openkb_eval.evolve.demo  # 跑一次五阶段 Mock 闭环（退出码 0=通过）
```

CI(`.gitlab-ci.yml`)执行的是同构命令,本地通过即 CI 通过;红灯的 PR 不合入。
提交信息用 Conventional Commits。

## 当前状态速查

| 模块 | 状态 |
|---|---|
| `evolve/`(EvalAgent 五阶段) | ✅ 真实实现(LLM 与工具为 Mock) |
| `core/`(模型/错误/注册表/持久化边界) | ✅ 真实实现 |
| `testing/`(MockAdapter / FaultyAdapter) | ✅ 已实现(测试替身) |
| `probes/ adapters/ datasets/ metrics/ engine/ report/ judge/ cli/` | ⛔ 规划中,仅占位 |
| `app.py`(只读预览) | ✅ 可运行,仅展示 Mock 运行 |
