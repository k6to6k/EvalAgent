# Changelog

本文件记录 OpenKB-Eval 的全部重要变更。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Added

- 2026-11-04：增加指标代码/页面别名目录、显式安全题库编号转换、统一本地计分入口及管理端结果转换；补齐抽取、攻击query和资产审计桥接。实现范围、限制和B-01～B-11待确认事项见 `docs/后端对接增量实现与待确认事项.md`。本次不发布新包版本。
- 按《OpenKB-Eval_Python 开源工程规划 v1.0》§2.1 搭建 Python 仓库骨架：
  - `src` 布局与五层架构十子包（`core` / `probes` / `adapters` / `datasets` / `metrics` / `engine` / `report` / `evolve` / `judge` / `cli`）；
  - 协议冻结签名落地：`probes/types.py` 契约类型、`ProbeAdapter` 抽象基类、`register_adapter` 注册装饰器、错误码 1xxx/2xxx/3xxx；
  - `testing/`（MockAdapter / FaultyAdapter 占位，随包发布）、`db/`（SQLite DDL 目录）；
  - 根级工程文件：`pyproject.toml`（PEP 621）、`LICENSE`（Apache 2.0）、`LICENSE-DATA.md`（CC BY 4.0）、`.env.example`、`.pre-commit-config.yaml`；
  - 测试三层目录（`unit` / `integration` / `conformance`，L1 15 条用例占位）；
  - `benchmarks/`、`adr/`（架构分层与 Web 端拆仓决策）、`docs/public/`、`.gitlab-ci.yml`（五门禁 + 三条增强门禁）。

### Notes

- 初始仓库为骨架；当前指标计分与探针校验已有业务实现，详见两批指标说明、探针实现记录及2026-11-04增量记录。执行器、真实适配器、裁判客户端等仍有占位，本变更记录不代表完整平台已交付。
- 覆盖率门禁在 M1 之前于 CI 中标记 `allow_failure`，M1 完成后转为硬门禁。

[Unreleased]: https://gitlab.metaglobal.cn/mai/openkb-eval/-/commits/feat/dateset_pipeline
