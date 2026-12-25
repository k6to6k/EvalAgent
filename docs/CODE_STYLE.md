# OpenKB-Eval 代码规范与质量门禁（v1.3）

> 版本：v1.3（2026-09-17）｜配套：设计方案 §7.1 / §7.6，外包验收约束规范（文档 3659）第 3 章 EC-01..EC-10 + 第 4 章 QC-01..QC-10
> 受众：乙方入职必读 / 甲技代码审查 / CI 流水线配置
> 原则：**所有 M 级条款合同期内必须遵守**；I 级条款签约时可按"默认值"协商

## 1. 协议与开源约束

| 协议 | 适用范围 | 强制级 |
|---|---|---|
| **Apache 2.0** | 全部交付代码（核心 + 适配器 + 公共基准集） | **M**（AR-13） |
| **CC-BY-4.0** | 官方金标准集（高价值、带标注） | **M** |
| **不采用 AGPL-3.0** | 防止企业规避 | **M** |
| **商标保留** | OpenKB-Eval 名称 + Logo 不随代码授权 | **M** |
| 依赖许可 | 禁止引入 GPL/AGPL 等传染性协议 | **M** |

CI 检查：`license check`（QC-02 五项门禁之一）+ gitleaks 密钥扫描（EC-05/EC-09）。

## 2. 工程与编码规范（EC-01..EC-10）

| 编号 | 强度 | 条款 | CI 检查方式 |
|---|---|---|---|
| **EC-01** | M | 语言与运行时：MVP Python ≥ 3.10；v1 起 TS SDK 兼容 Node LTS 20+；版本在 `pyproject`/`package.json` 与环境说明中固定 | CI 每次合入用目标版本解释器执行构建与测试；甲技走查环境声明文件 |
| **EC-02** | M | 类型注解：公共 API（探针 SDK、指标注册接口、CLI 入口）100% 注解；内部代码 ≥ 90%；**mypy strict 模式零错误** | CI 每次合入运行 mypy strict 与覆盖率统计 |
| **EC-03** | M | 错误处理：统一异常层级（按 `core/probes/adapters/evolve/report` 分模块派生）；**禁止裸 except 与吞异常**；对外异常必须带探针名/请求标识/时间戳/错误码 | CI 运行 ruff 自定义规则 `BLIND_EXCEPT` / `E722`；甲技代码审查抽查 |
| **EC-04** | M | 日志规范：结构化 JSON；DEBUG/INFO/WARN/ERROR 四级；含 `trace_id`；**禁止明文 PII / API 密钥 / 授权令牌 / 评测题原文** | CI 运行敏感字段扫描规则；甲QA 终验时开 DEBUG 级别跑一轮人工抽检 |
| **EC-05** | M | 配置管理：配置与代码分离；支持环境变量 + 配置文件两级覆盖；**敏感信息禁止硬编码或入库**（走环境变量/secret 管理）；仓库提供 `.env.example` 全量样例 | CI 运行 gitleaks 密钥扫描；甲技走查配置模块与 `.env.example` 完整性 |
| **EC-06** | M | 依赖管理：lockfile + 哈希校验必须提交；每次发版生成 SBOM（CycloneDX 格式）；**依赖变更必须走 PR 评审，禁止直接改 lockfile** | CI 校验 lockfile 一致性并生成 SBOM 产物；甲技里程碑评审审查 |
| **EC-07** | **I** | 文档注释：公共 API docstring ≥ 95%（参数/返回值/异常/示例）；复杂算法（归因分析/κ 计算/漂移检测）注释链接对应 ADR 编号 | CI 跑 docstring 覆盖率检查；甲技代码审查抽查 |
| **EC-08** | M | 代码风格：ruff 统一 lint + format；**CI 风格零告警方可合入**；禁止提交时绕过（disable 注释需评审说明理由） | CI 每次合入运行 `ruff check --strict` 与格式校验 |
| **EC-09** | **I** | 安全编码：外部输入（探针响应、配置文件、评测集）全部校验后使用；文件路径操作防穿越；子进程命令白名单化；gitleaks + semgrep 基础规则集 CI 必过 | CI 每次合入运行静态安全扫描；甲技终验时抽查 |
| **EC-10** | M | 提交纪律：Conventional Commits 格式；**DCO sign-off（Signed-off-by）必须**；作者须在 QC-09 核心成员名单内；提交信息关联任务单号 | CI 校验提交格式与 sign-off 完整性；甲技月度抽查 |

**强度速记**：M = 违反即 VL-02/03/04/05 处置（返工 / 升级处置 / 终止协作）；I = 违反记录在案（默认值可调，签约时协商）。

## 3. 过程质量控制（QC-01..QC-10）

| 编号 | 强度 | 条款 | 验证方式 |
|---|---|---|---|
| **QC-01** | M | 仓库与合流权：全部开发在甲方指定 Git 仓库；乙方以分支+PR 方式贡献；**主分支合并权归甲方** | 甲技核查主分支每周均有乙方合入记录 |
| **QC-02** | M | **CI 五项门禁**（lint / 单测 / 覆盖率 ≥ 80% / license / 密钥扫描）全部通过方可合并；门禁红灯的代码**不得计入里程碑交付** | 甲QA 周度抽查 CI 运行记录 |
| **QC-03** | M | 三层测试纪律：单元测试 / 集成测试 / conformance 测试；**P0/P1 缺陷修复必须附回归用例** | 甲技代码审查 + 甲QA 终验 |
| **QC-04** | M | 代码审查：每个 PR ≥ 1 名甲方评审；`core/`、`probes/`、`evolve/` 目录改动须 2 名评审 | 仓库保护规则强制 |
| **QC-05** | M | 周报（每周五 18:00 前）+ 双周 Demo（**必须可现场操作**，不得只放演示视频） | 甲QA 周报到达率 100% 核对 |
| **QC-06** | M | ADR 决策留痕（架构分层/探针协议/指标口径/依赖引入/裁判选型） | 甲技审查 + 里程碑盘点 |
| **QC-07** | M | 变更管理：任何偏离基线（设计方案/探针协议/指标口径/验收阈值）必须变更单 + 甲方书面批准；**口头承诺/聊天记录不构成基线变更** | 甲QA 终验时核对差异清单 |
| **QC-08** | M | 4 闸口评审（M1/M2/M3/终验）；评审前 3 工作日交评审包 | 甲技主持评审并归档 |
| **QC-09** | M | 核心成员锁定（≥ 4 人）；退出/更换须提前 10 工作日书面通知 | 甲技月度核对 git 提交作者与名单一致性 |
| **QC-10** | **I** | 分支与版本：trunk-based 或短生命周期分支（存活 ≤ 5 工作日）；main 保持随时可发版 | CI 统计分支存活时长 |

## 4. 测试与覆盖率

| 项 | 要求 | 验收依据 |
|---|---|---|
| 测试结构 | 三层：单元 + 集成 + conformance | DL-02 |
| 整体行覆盖率 | **≥ 80%** | AC-05 / QC-02 |
| 增量代码覆盖率 | **≥ 80%**（验收 tag 相对上里程碑 tag） | AC-05 |
| 单测通过率 | **100%** | DL-02 |
| conformance 套件 | L1 必测 15 条 100% 通过（AC-01） | 协议规范 §6.1 |
| 回归用例 | P0/P1 缺陷修复必附 | QC-03 |

## 5. CI 五项门禁（QC-02 落地）

每个 PR 必须全过：

```
1. ruff check --strict         （EC-08 代码风格）
2. pytest --cov                 （QC-03 测试 + AC-05 覆盖率 ≥ 80%）
3. license-check                （AR-13 协议合规 + gitleaks EC-05）
4. mypy strict                  （EC-02 类型注解）
5. gitleaks detect              （EC-05/09 密钥扫描）
```

## 6. 提交格式样例（EC-10 + Conventional Commits）

```
feat(probe): add canary drift detection for query latency
- Implement §5.3 control band ±2σ trigger
- Add IAA κ recalibration hook
- Update conformance test L1-09

Signed-off-by: Alice <alice@uni-cs.cn>
Refs: REQ-M1-05, EC-10
```

## 7. 配置文件样例（EC-05 + EC-08）

### `pyproject.toml`（节选）

```toml
[project]
name = "openkb-eval"
requires-python = ">=3.10"
license = {text = "Apache-2.0"}

[tool.ruff]
line-length = 100
target-version = "py310"

[tool.ruff.lint]
select = ["E", "F", "I", "BLIND_EXCEPT", "B"]
ignore = ["E501"]  # 配合 formatter 控制行长

[tool.mypy]
strict = true
disallow_untyped_defs = true
disallow_any_unimported = true
no_implicit_optional = true
warn_unused_ignores = true

[tool.pytest.ini_options]
addopts = "--cov=openkb_eval --cov-fail-under=80"
testpaths = ["tests"]
```

### `.env.example`（节选）

```bash
# 运行时必需
OPENKB_EVAL_LOG_LEVEL=INFO
OPENKB_EVAL_RESULTS_DB=sqlite:///var/lib/openkb-eval/results.db

# 探针接入
SKS_ADAPTER_TOKEN=<placeholder>
OPENAI_COMPAT_BASE_URL=<placeholder>
OPENAI_COMPAT_API_KEY=<placeholder>

# inject/rollback 授权令牌（仅测试环境）
OPENKB_EVAL_INJECT_AUTH_TOKEN=<placeholder>
```

## 8. 违反处置（VL 速查）

| 违反项 | 处置 |
|---|---|
| EC-01/02/03/06/08/10、QC-01/02/05/06/07/08/09、AR-13 | VL-02 A 级（重大违约） |
| EC-04/05、QC-03、AR-05、AR-06 | VL-03 B 级（中等违约） |
| EC-07、EC-09、QC-04/10、AR-11 | VL-04 C 级（一般违约） |
| VL-05 | 涉及诚信/舞弊：质量档案 + 累计升级 |
| VL-06 | 涉及数据/安全红线：判定 A 级处置 + 终止协作 |
| VL-08 | 涉及知识产权：升级处置 + 追责 |

## 9. 一句话速记

> **合同期内：5 个 CI 门禁、10 条工程规范、10 条过程规范、4 个 M 级交付门——全部 M 级条款都是 A/B 级违反处置；I 级可在签约时按默认值协商。**
