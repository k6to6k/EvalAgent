# Changelog

本项目的所有显著变更记录于此。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/),
版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Fixed
- 探针证据摘要补齐可判别事实：`probe.retrieve` 增加 top-k 排名/doc_id/标题/分数与首末分数差；
  `probe.audit` 增加语料规模、嵌入指纹、变更条数与最近变更明细（含 before/after）；
  `probe.query` 增加 refusal、引用文档与 trace 是否存在；`probe.capability` 增加探针版本与参数。
  此前摘要只有「HTTP 取证完成」，归因阶段无法据此判断根因，只能收敛为证据不足。
- 指标证据摘要补齐点估计、有效样本、覆盖率与置信区间：此前只写「返回点估计」，
  归因看不到劣化幅度与样本充分性。
- 归因输入按权限下发 `authorized_targets` 清单，提案的 `target_component` 必须逐字取自
  已授权目标；此前 LLM 自由措辞导致进化阶段按「未获授权」拒收全部提案。

### Added
- 仓库总体目录骨架:src 布局、五层架构十个子包、benchmarks/tests/docs/public/adr
  (依据《Python开源工程规划》§2.1)
- EvalAgent 五阶段内核迁入 `src/openkb_eval/`:`core/`(模型/错误/注册表/持久化边界)、
  `evolve/`(主控/上下文/规则/校验/运行记录/五阶段/工具/Mock LLM)、`app.py` 只读预览
- `openkb_eval.testing`:`MockAdapter` / `FaultyAdapter`(正常 / 异常 / 契约违规三类替身)
- import-linter 架构合约:ADR-0001 三条铁律 + 五层单向依赖
- `fixtures/` 与 `config/rules/` 外置 Mock 场景与劣化规则示例

### Changed
- `pyproject.toml`:依赖按 extra 分组(pydantic/pyyaml 为运行时,其余按模块启用),
  `[dev]` 补 `pytest-cov` / `types-PyYAML` / `import-linter` / `flask`,版本单一来源改为 `version.VERSION`
- CI 与本地命令对齐:ruff check + format、mypy、pytest --cov、lint-imports
- `tests/conftest.py` 不再手工修改 `sys.path`,改由 pytest `pythonpath = ["src"]`
- README / CONTRIBUTING 按真实实现状态重写,未实装模块统一标注「规划占位」

## 里程碑规划(见工程规划 §10)

- [ ] 0.1.0(MVP): 四探针 + 核心指标 + CLI + R1/R2 报告
- [ ] 0.5.0(可用版): 12 数据集全量 + 全套指标 + 五类报告
- [ ] 1.0.0(稳定版): 协议 v1 冻结、conformance 完整、开源发布
