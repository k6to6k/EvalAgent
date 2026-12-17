# OpenKB-Eval

**给它一个被测知识库的适配器，它输出一组可解释、可复现、可审计的指标数字。**

OpenKB-Eval 是一个 Python 开源的知识库质量评测工具。它不关心被测系统用什么向量库、什么重排模型——适配器抹平一切差异；核心指标由确定性代码计算，LLM 只负责规划、归因、起草。

> 当前状态：**工程骨架阶段（M1 进行中）**。目录结构、工程定义与契约类型已落地，业务实现尚未开始，详见 [里程碑](#里程碑)。

## 三条产品主张

| 主张 | 含义 |
|---|---|
| **黑盒优先** | 不侵入被测系统，只用探针协议对接，适配器可插拔 |
| **确定性判分** | 核心指标的分数由确定性代码计算；依赖 LLM 裁判的指标单独归类并显式标注 |
| **诚实的不完整** | 探针缺失的指标标 N/A 并说明人话原因，不隐藏、不伪造、不计入分母 |

## 60 秒快速开始

```bash
# 1. 安装（M1 起可用；当前骨架阶段仅包结构可见）
pip install openkb-eval

# 2. 建适配器骨架与配置文件
openkb-eval init --adapter my-kb

# 3. 校验评测集（四道闸：schema / 可达 / 防泄漏 / 去重）
openkb-eval validate datasets/QA-D1/1.2.0

# 4. 适配器一致性自检（conformance L1 15 条必测）
openkb-eval check --adapter ./my_adapter.py

# 5. 跑评测并出 R1 报告
openkb-eval run --adapter=my-kb --level=t0 --report=r1
```

`run --report=r1` 的**退出码就是 CI 门禁结论**：`0` 全过 / `1` 指标越阈 / `2` 配置或适配器错误 / `3` 探针不可达。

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

ruff check --strict src tests
ruff format --check src tests
mypy --strict src
pytest
```

CI 五门禁（任一红灯不得合入）：`ruff check` / `pytest --cov` / `license-check` / `mypy strict` / `gitleaks`。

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

---

# openkb_s4（S4 标注平台，源自 LieerTsuki/s4 s4-development 分支）

# OpenKB-Eval S4 双盲标注与质量控制系统

独立研发目录：`D:\openkb-eval\liyue\s4`。系统已实现账号与对象权限、候选校验、分层抽样、固定双人、两阶段作业、原始κ、仲裁/重标、人工定稿、审计、持久任务及六文件交接。语源与旧版管线不在本工程范围内。

当前源码与本机工作台已升级到0003及REVIEW v2。S3/S5仍未与其他人员对齐；合成演练发布为`DEMO_READY`，登记实际演示交付证据后可为`HANDOFF_SENT`，不产生正式S5接收。D4/D6/SEC专项统计和D7放大规则保留明确阻塞。详细范围见[规则对齐说明](docs/requirements-alignment.md)，实测证据见[本轮补齐验收](docs/audits/2026-10-28-S4补齐验收.md)。

**当前新批次**使用全量双人标注。先备份并在隔离库验证迁移，再在 backend 环境执行 `python -m alembic upgrade head`（0017_personal_review），同步更新 API、worker 和前端。新导入及未建计划的 QA 来源采用双标。既有计划和旧 SEC 来源保留历史规则，不把旧单签复制成双签。旧批如需切换，按新来源版本重新接入。详见[全量双标交接约定](contracts/v13/full-dual.md)。

## 本机已启动的入口

- 容器同源入口：<http://localhost:8084>
- 可选开发模式使用5174/8004，按下文单独启动；默认使用8084容器入口。
- 容器入口连接 `s4_dev`；自动化演练连接独立 `s4_e2e`，二者账号和数据互不共享，演练辅助进程在验证后关闭。

没有通用默认账号或密码。首次使用容器入口，请在PowerShell中执行下方bootstrap，密码由终端隐藏输入。管理员只管理账号，随后创建独立运营和两位标注员；管理员不会自动取得业务读取权限。

```powershell
Set-Location D:\openkb-eval\liyue\s4
docker compose --env-file .env -f deploy/compose.yml exec api python -m openkb_s4.cli bootstrap --username admin --display-name 系统管理员 --person-id YOUR-ACTUAL-PERSON-ID
```

`person_id`应标识真实人员，同一人不能靠多个账号占据A/B席位。bootstrap只允许在没有账号时执行，不覆盖既有管理员。管理员创建独立运营、两名标注人员及两名独立复验员；person_id对应真实人员。导入者已接触草案，不能成为同族材料首次盲答人员；受信管理员不兼任隔离盲答员。

管理员可在「账号与角色」为指定账号分配 **S5 交接专员**（`s5`）。该角色可登录并查看专员首页，S5 工作功能由后续版本接入。现有候选、标注、导出和回执权限仍按各自角色设置。

## 开发启动

需要PowerShell 7、Docker Desktop（Linux containers）、Node.js 24及uv。运行产物、凭据、数据库及工具缓存均被Git忽略。

```powershell
Set-Location D:\openkb-eval\liyue\s4
.\scripts\dev.ps1 setup
.\scripts\dev.ps1 migrate
.\scripts\dev.ps1 bootstrap -Username admin -DisplayName 系统管理员 -PersonId YOUR-ACTUAL-PERSON-ID
```

再用三个终端分别启动：

Windows开发与Compose使用不同文件目录。切换到Windows开发前先停止本项目Compose的api/worker/gateway，保留db；两种模式不要同时领取同库导出任务。

```powershell
.\scripts\dev.ps1 api
.\scripts\dev.ps1 worker
.\scripts\dev.ps1 web
```

setup在没有`.env`时生成不同的随机数据库密码；已有配置保持原样。API和worker缺一不可，心跳缺失时readiness为503。数据库开发端口只绑定`127.0.0.1:55434`。

## 新版操作（当前批次，全量双人标注）

1. 在新版接入页导入`contracts/v13/examples/demo-import.json`结构的合成数据或已协商的真实v2数据。核验原始S3总体通过率和最终PASS集合，不能洗分母；正式协议仍标未对齐。
2. 每个数据集建立一个全量双标计划，选择真实身份不同的 A、B。N 题生成 2N 份任务。
3. 每人每题独立封存后立即进入自己的复核，无需等另一席或运营。本人尚有同源盲答时继续隔离，另一人的进度不影响本人。
4. 两席分别核对答案、证据和拒答。QA-D1 可登记独立事实、关联原文并对照候选稿。
5. 全部复核封存后在计划详情执行复算。双方全判同一类仅通过一致性检查。单方恒定转仲裁。其他情况按 0.7 / 0.6 分界通过、仲裁重标、退回。
6. 逐题内容结论独立检查。修订候选由两名独立人员依次复验，双方通过后才更新最终版本，出包仍需同摘要的 S3 PASS。
7. 新过程包含N候选、N核实、n观测和IAA、报告、质量动作及manifest。它不替代S5最终六文件；下载、真实发送和接收分别登记，尚不生成正式接收或HF发布。

## 操作顺序（v1 旧版流程，保留历史）

1. 管理员创建运营、两位不同实际人员的标注员，以及需要时的第三仲裁员、独立负责人、审计员和独立复验人`verifier`。
2. 运营在“候选导入”提交完整JSON或UTF-8 JSONL及契约/报告，等待持久任务完成并查看逐项错误。可先使用[12题合成材料](contracts/examples/demo-import.json)。导入者已经看过草案，会登记暴露，不能再担任这些材料的首次盲答人员。
3. 按dataset创建统计批次，选定固定A/B和随机种子。样本为`max(8,ceil(0.1N))`，按难度分层；N不足8会明确阻塞。
4. A/B分别在“我的任务”独立阅读原文、暂存并封存BLIND。此时看不到草案、另一方标签或κ。
5. 整个批次双方BLIND全部封存后，运营统一开放REVIEW，进入答案要点、证据相关度、可答性三栏。每点/每文档及题级判断分别记录理由；要点绑定原文定位，wrong确无支持时填写已核查范围。原文与本人盲答可展开参考。
6. 运营计算批次一致性。κ≥0.7仍须人工逐题确认最终内容；灰区须第三人裁决及独立负责人确认；κ<0.6保留旧轮，校准后从冻结总体重抽完整新轮。
7. 实质修订/定位变更先登记候选并指定独立verifier复验；闭环后才可封存定稿和创建交接。详情页展示N/n、摘要及受控原始复算资料；实际交付后登记发送证据。未抽中单元完整传递，不生成虚假人工标签。

标注封存不可编辑；草稿有版本冲突检查；重试有幂等键；材料和跨D1/D7同源族登记暴露。更换人员不能把已经读过草案的人重新当作首次盲答人员。详细操作及异常处理见[运行手册](docs/operations.md)。

旧v1任务保留只读，未完成的旧轮由运营登记原因后建新轮升级，避免补造历史理由。“我的任务”当前若标记BLIND，仍先独立作答；整批统一开放后才有三栏。材料问题可在任务页上报，由独立运营处理，BLIND整席位替换保留原分配与迟到历史。

## 验证与部署

```powershell
.\scripts\dev.ps1 test
docker compose --env-file .env -f deploy/compose.yml up -d --build --wait
```

开发测试只使用专用`s4_test`数据库；浏览器演练准备与启动见运行手册。锁文件包括`backend/uv.lock`、带hash的生产`requirements.lock`和两份`package-lock.json`；基础镜像固定digest。

备份/隔离恢复、日志、CI、SBOM及已知待验收项分别见[运行手册](docs/operations.md)和[验收记录](docs/acceptance.md)。正式部署还需真实20题双人演练、专项规则确认、外部联调及目标环境恢复证据；本地自动化结果不能替代这些记录。
