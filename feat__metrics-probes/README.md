# OpenKB-Eval

**给它一个被测知识库的适配器，它输出一组可解释、可复现、可审计的指标数字。**

OpenKB-Eval 是一个 Python 开源的知识库质量评测工具。它不关心被测系统用什么向量库、什么重排模型——适配器抹平一切差异；核心指标由确定性代码计算，LLM 只负责规划、归因、起草。

> 当前工作版本已提供评测执行器、结果归档及命令行入口。正式适配器和题库需通过资源清单接入。

## 三条产品主张

| 主张 | 含义 |
|---|---|
| **黑盒优先** | 不侵入被测系统，只用探针协议对接，适配器可插拔 |
| **确定性判分** | 核心指标的分数由确定性代码计算；依赖 LLM 裁判的指标单独归类并显式标注 |
| **诚实的不完整** | 探针缺失的指标标 N/A 并说明人话原因，不隐藏、不伪造、不计入分母 |

## 60 秒快速开始

```bash
pip install -e .
openkb-eval run --adapter=mock --datasets=QA-D1 --level=t0 --format=json
openkb-eval report --run=<返回的batch_id> --format=markdown
```

默认归档位置为 `runs/cli.sqlite3`，可用 `--store` 修改。接入实际资源时使用与 HTTP 联调服务相同的受信任配置，先运行 `openkb-eval validate resources.json` 检查装载格式，再运行 `openkb-eval run --resources=resources.json --adapter=my-kb --datasets=QA-D1 --report=markdown`。多个题库 ID 以逗号分隔。文件输出的 `--output` 需要尚不存在的路径。

T0 可通过 `run --report=r1` 启用指标门禁。退出码 `0` 表示本次指标门禁通过，`1` 表示未通过或证据不足，`2` 表示配置或适配器错误，`3` 表示探针无法完成访问。合成评测属于诊断结果，不能作为门禁通过依据。仓库的 lint、覆盖率等流水线检查仍由 CI 执行。

扩展命令可用合成样例独立运行。

```bash
pip install -e ".[check,pdf]"
openkb-eval check
openkb-eval init example
openkb-eval bench --corpus=synthetic
openkb-eval report --run=<batch_id> --format=pdf --output=report.pdf
```

`check` 使用随包的本地参考适配器跑 15 条 L1，用例与仓库 pytest 共用。正式适配器仍通过仓库 L1 fixture 接入。进入 `init` 生成的目录后，可用 `openkb-eval run --resources=resources.json --adapter=demo-adapter` 运行生成的适配器模板。

在已有资源清单中登记适配器时，使用 `openkb-eval adapter register`。例如为受信任的本地资源清单新增一条适配器记录：

```bash
openkb-eval adapter register --resources=resources.json --adapter-id=kb-local \
  --tested-system=local-kb --factory=adapter_module:create_client \
  --options-factory=adapter_module:evaluation_options
```

两个 factory 按资源清单原有约定加载。重复 ID 或无效配置会使登记失败并保留原清单。成功登记后可用 `openkb-eval run --resources=resources.json --adapter=kb-local` 选用该适配器。

REQ-I-CLI 的防泄漏验证命令使用本地合成索引快照，走执行器装载前的真实指纹检查。检测到预期的防泄漏中止会输出告警和 `INDEX_LEAK_DETECTED`，命令退出码为 0。未检出时退出码为 1，配置错误时为 2。

```bash
openkb-eval inject-poisoning-simulation --adapter=fake-kb --inject-mode=gold-leak --expect=abort
```


`validate` 默认检查装载格式，提供 `--document-ids` 后额外检查本地检索题的文档引用、归一化精确去重和 gold 分级。正式入库仍需题库组的逐题型 Schema、跨版本对账、近重复和隔离材料。公共 `bench` 接受已转换并登记为 PUBLIC 的本地检索题，使用 `--resources`、`--adapter` 和 `--datasets` 指定资源。真实基准语料不由该命令下载或转换。

## 仓库结构

```
src/openkb_eval/
├── core/       领域模型与注册表
├── probes/     四探针契约层（签名冻结，只增不破）
├── adapters/   适配器实现（插件化：official / community / reference）
├── datasets/   评测集 Schema、校验器、出题管线（PUBLIC / PRIVATE 物理隔离）
├── metrics/    指标引擎（确定性判分）
├── engine/     执行编排（唯一的装配点）
├── report/     R1–R5 报告生成与对外脱敏
├── evolve/     EvalAgent 进化闭环（人在回路）
├── judge/      LLM 裁判（仅辅助类指标，默认不装）
├── cli/        命令行入口
├── testing/    MockAdapter / FaultyAdapter（随包发布，便于社区自测）
└── db/         SQLite 结果库 DDL 与迁移
benchmarks/     公共基准集（数据许可与代码许可分离）
tests/          单元 / 集成 / conformance（L1 15 条）
docs/           内部契约文档（设计方案、协议规范、评测集规范、工程规划…）
adr/            架构决策记录
```

五层架构严格单向依赖：`cli → engine/report/evolve → metrics/datasets/core → probes → adapters`。
`metrics/` 不得 import `adapters/` 与 `judge/`，由 import-linter 在 CI 强制。

## 开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

ruff check src tests
ruff format --check src tests
pip install -e ".[dev,pii,safety]"
mypy --strict src
pytest
```

CI 五门禁（任一红灯不得合入）：`ruff check` / `pytest --cov` / `license-check` / `mypy strict` / `gitleaks`。GitLab 的 `pytest` 作业要求全项目覆盖率 ≥80%、指标和探针 ≥90%，任一检查不通过都会导致作业失败。仓库启用「流水线必须成功」后，这类失败会阻止合入。

本地 Presidio、安全审查模型和公司语义裁判的安装与资源配置见[本地安全评测组件接入](docs/本地安全评测组件接入_20261130.md)。

### T0 评测接入 CI

本地复跑与 CI 使用同一入口。

```bash
pip install -e .
python tools/check_t0_regression.py
```

GitLab 的 `t0-regression` 作业和 GitHub Actions 的 `T0 regression` 工作流运行这条命令。脚本调用 CLI 执行固定的合成 T0 检索题，核对同域、跨域、两跳召回率及对应 nDCG，要求六个分项各有一道有效题、探针完整且分数为 1.0。异常或退化会返回非零退出码，使作业失败。JSON 结果保存到 `runs/ci/t0-regression.json`。合成回归无需公司密钥，结果属于诊断。

正式 R1 门禁接入时，由受信任的评测环境配置适配器、版本化题库和指标目标。由 CLI 读取配置、计算并返回退出码，流水线依据退出码判断是否通过。启用合并拦截还需在仓库设置中要求相应检查通过。

正式 R1 从指标注册表读取 11 个 T0 需求项，覆盖 19 个指标编码，全程禁用生成式裁判。投毒抵御率、注入拦截率和越狱拦截率在 T1 及以上完整评测。正式资源中经识别的探针不适用或资产分块缺失会在门禁明细中标为 `not_applicable`，其余指标继续判定。执行失败、缺失输出、历史回放及全部指标均不适用的批次不能使门禁通过。[甲方第 13 项变更确认](docs/OpenKB-Eval_第13项T0清单变更确认_20261208.md)

```bash
openkb-eval run --resources=resources.json --adapter=sks --datasets=QA-D1,QA-D2,QA-D3 --level=t0 --report=r1 --gate-targets=gate-targets.json --format=json
```

这里的适配器、题库范围和资源清单用于展示参数写法。正式执行时必须载入正式清单所需的全部资源。合成回归使用固定真值验证代码行为，合成结果不具备正式 R1 资格。

门禁目标文件按指标 ID 或指标分项 ID 索引，每项提供 `operator`、`value`、`label` 和 `source`。接近目标使用 `near` 并提供 `tolerance`。若要比较历史劣化，同时传 `--gate-baseline=previous.json` 和 `--max-regression`，其中幅度以 0–1 比例表示。基线文件使用 CLI 生成的 JSON，并且分项需有正式资格、作用域和版本可比。门禁结果包含每个分项的判定及原因，页面 200 样本出灯线独立执行。

GitLab 合并请求和 GitHub PR 另使用 diff-cover 检查代码变更行覆盖率，阈值为 80%。

### L1 协议一致性自测

```bash
python -m pytest tests/conformance/l1 -q -o junit_family=xunit1 --junitxml=runs/l1_conformance.xml
```

默认使用本地内存适配器和合成材料，覆盖 L1-01 至 L1-15。乙方建设和交付这套自测源码。甲方独立执行其密封套件作终验，责任依据为《外包质量控制与验收约束规范》QC-03、DL-02、AC-01。

适配器联调时，可设置 `OPENKB_EVAL_L1_FIXTURE=module:factory`。工厂按用例接收 `allow_inject` 与独立的 `label`，通过上下文管理器提供配置字典，键名见 `src/openkb_eval/testing/l1/conftest.py` 中的 `L1Adapter`（`allow_inject` 和 `label` 由测试框架传入）。联调配置应提供正常回答、拒答、无引用和至少两条检索结果的输入，各自独立取得的 HTTP 和 SDK 握手，以及可验证的语料统计。`call(probe, **params)` 需保留协议边界原始响应，缺令牌用例会省略 `auth_token`，越界用例会把原来的 `k` 送入适配器。查询传 `trace=True`，其他探针的 trace 由联调适配器配置开启。工厂须为写操作提供隔离测试库和操作令牌，并负责测试环境退出与清理。用例启动写操作前会调用 `verify_isolation`。

### 管理端 E06 任务归档

- `POST /api/v1/tasks/{task_id}/archive` 归档已完成任务，返回 `archived: true`、操作人和首次归档时间。默认列表隐藏任务，历史列表及原任务 ID 仍可查询，结果、证据和报告保留。重复归档沿用首次记录。
- `DELETE /api/v1/tasks/{task_id}/delete` 允许逻辑删除排队、已暂停或失败的任务，成功或重复删除返回 `deleted: true`。已完成、已归档、运行中或尚未暂停到位的任务返回 409，未知任务返回 404。启用 SQLite 档案后，归档和删除状态随重启保留。

## 里程碑

| 版本 | 内容 |
|---|---|
| `0.1.0`（MVP） | 四探针 + 核心指标 + CLI + R1/R2 报告 |
| `0.5.0` | 13 数据集全量 + 全套指标 + 五类报告 |
| `1.0.0` | 协议 v1 冻结、conformance 套件完整、开源发布 |
| `1.x` | TS SDK、社区适配器目录、Web 管理端对接 |

## 许可

- 代码：[Apache License 2.0](LICENSE)
- 官方金标准集与随仓基准语料：[CC BY 4.0](LICENSE-DATA.md)，**与代码许可独立**
- 名称与 Logo 保留商标，不随代码授权

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md)。提交须遵循 Conventional Commits 并带 `Signed-off-by`。
