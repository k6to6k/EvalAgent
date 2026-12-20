# 贡献指南

## 开发环境

- Python 3.11+（本机验证用 3.12）
- Windows / Linux 均可；Windows 上命令用 PowerShell，路径用 `\`

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

## 跑测试

**只用 `unittest`**，不引入 pytest（评测仓的约定：零额外测试依赖，CI 与本地一致）。

```powershell
python -m unittest discover -s tests -t . -v
```

测试会拉起本地 mock 服务与参考 SUT，占用 8121 / 8130 等端口；跑完会自动关闭。
失败时先看 `eval/logs/`，不要为了“绿”去放宽断言。

提交前另跑 `ruff check src tests`；CI 的 lint job 已设为阻断门禁（不再 `allow_failure`）。

## 代码约定

- 指标只输出**可复现**的值：拿不到的字段给 `None` + 原因，禁止填 0、均值或估计值。
- 不可达指标标 N/A，原因必须来自能力矩阵，不能写“暂不支持”这种含糊话。
- 新增指标要同时更新：`core/registry.py` 的目录、`docs/指标引擎.md`、至少一条测试。
- 新增评测集要带 `manifest.json`（sha256）与 `README.md`（许可、来源、口径）。
- 公共 API 变更要改 `CHANGELOG.md`，破坏性变更先开 issue。

## 提交

- 一个提交只做一件事；重构与行为变更分开。
- 信息格式：`<scope>: <what>`，例如 `metrics: 修正 nDCG 增益口径`。
- 不要把 `kb/`、`models/`、`data/`、令牌或运行日志提交进来。

## 新增适配器

参考 `src/openkb_eval/adapters/reference/openkb.py`，实现四类探针中你支持的部分；
不支持的探针抛 `NotSupported`，并让 `capability()` 如实返回能力集。
适配器放进 `src/openkb_eval/adapters/`，附一条 contract 测试。

## 报告问题

- 缺陷：附最小复现命令、退出码、`eval/` 下的报告片段（先脱敏）。
- 指标口径争议：引用 `docs/指标引擎.md` 的具体小节，并给出期望值与算法。
