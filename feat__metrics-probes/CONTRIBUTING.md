# 贡献指南

感谢参与 OpenKB-Eval。本文件说明本地开发、门禁要求与提交规范。

## 1. 开发环境

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pre-commit install
```

要求 Python **≥ 3.10**（`pyproject.toml` 的 `requires-python` 为准）。

## 2. 五门禁（合入前必须全绿）

```bash
ruff check --strict src tests     # 代码风格
ruff format --check src tests
mypy --strict src                  # 类型注解
pytest                             # 单测 + 覆盖率
lint-imports                       # 分层依赖契约
```

另需 `pip-licenses`（协议合规）与 `gitleaks`（密钥扫描）通过；CI 会统一执行。
**门禁红灯的代码不得计入里程碑交付。**

覆盖率门槛：整体 **≥ 80%**；`metrics/` 与 `probes/` 单独 **≥ 90%**——这两层是正确性根基。

## 3. 架构纪律（CI 可验证）

五层单向依赖：`cli → engine/report/evolve → metrics/datasets/core → probes → adapters`。

- `metrics/` **不得** import `adapters/`、`judge/`；
- `adapters/` **只能** import `probes/`；
- 分层约束由 `pyproject.toml` 的 `[tool.importlinter]` 契约强制，不要绕过。

## 4. 适配器贡献

官方适配器放 `src/openkb_eval/adapters/official/{name}/`，社区适配器先放 `adapters/community/{name}/`，冒烟测试通过后晋升官方。每个适配器包须包含：

- `capability.yaml`：探针支持矩阵、模式、参数组合；
- `smoke/`：对真实端点跑通最小正向用例；
- 入口调用 `register_adapter(name, modes)` 完成注册。

协议签名**只增不破**：新增字段一律 `Optional` + 默认值，禁止修改既有必填字段语义。

## 5. 提交规范（Conventional Commits + DCO）

```
<type>(<scope>): <一行简述>

[可选正文：动机与变更范围]

Signed-off-by: Your Name <you@example.com>
Refs: <任务单号>
```

常用 `type`：`feat` / `fix` / `docs` / `refactor` / `test` / `chore`。
提交必须带 `Signed-off-by`（`git commit -s`），表示同意 [DCO](https://developercertificate.org/)。

## 6. 变更管理

- 偏离基线文档（设计方案 / 探针协议 / 指标口径 / 验收阈值）必须先立变更单并获批；
- 架构、依赖引入、裁判选型等决策须补 `adr/` 记录；
- 文档以 `sit` 分支为权威源，代码分支上的 `docs/` 不做本地私改。

## 7. 许可

提交即表示你的贡献以 **Apache 2.0**（代码）或 **CC BY 4.0**（数据，仅限 `benchmarks/` 与官方金标准集）授权。
