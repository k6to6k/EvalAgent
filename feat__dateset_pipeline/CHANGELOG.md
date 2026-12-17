# Changelog

本文件记录 OpenKB-Eval 的全部重要变更。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- 按《OpenKB-Eval_Python 开源工程规划 v1.0》§2.1 搭建 Python 仓库骨架：
  - `src` 布局与五层架构十子包（`core` / `probes` / `adapters` / `datasets` / `metrics` / `engine` / `report` / `evolve` / `judge` / `cli`）；
  - 协议冻结签名落地：`probes/types.py` 契约类型、`ProbeAdapter` 抽象基类、`register_adapter` 注册装饰器、错误码 1xxx/2xxx/3xxx；
  - `testing/`（MockAdapter / FaultyAdapter 占位，随包发布）、`db/`（SQLite DDL 目录）；
  - 根级工程文件：`pyproject.toml`（PEP 621）、`LICENSE`（Apache 2.0）、`LICENSE-DATA.md`（CC BY 4.0）、`.env.example`、`.pre-commit-config.yaml`；
  - 测试三层目录（`unit` / `integration` / `conformance`，L1 15 条用例占位）；
  - `benchmarks/`、`adr/`（架构分层与 Web 端拆仓决策）、`docs/public/`、`.gitlab-ci.yml`（五门禁 + 三条增强门禁）。

### Notes

- 本版本**全部为骨架占位**（docstring + TODO），不含业务实现；`docs/` 契约文档原样保留。
- 覆盖率门禁在 M1 之前于 CI 中标记 `allow_failure`，M1 完成后转为硬门禁。

[Unreleased]: https://gitlab.metaglobal.cn/mai/openkb-eval/-/commits/feat/dateset_pipeline
