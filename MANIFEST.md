# openkb-eval · adapters 分支代码包

| 项 | 值 |
|---|---|
| 分支 | `adapters`（远端 `origin/adapters`） |
| 提交 | `1fc5981` |
| 提交时间 | 2026-12-20 23:41:54 |
| 提交说明 | 修正部分错误 |
| 文件总数 | 803 |
| 打包时间 | 2026-12-20 23:50:32 |

## 目录结构

解压后根目录为 `openkb-eval-adapters/`，为该分支 HEAD 的完整源码树，路径与仓库一致。

| 模块 | 路径 | 文件数 | 大小 | 说明 |
|---|---|---|---|---|
| 适配器实现 | `src/openkb_eval/adapters` | 6 | 85.1 KB | HTTP 适配器、归一化、注册表与内置参考适配器 |
| 演进引擎 | `src/openkb_eval/evolve` | 94 | 1194.1 KB | 感知/规划/行动演进、交接、agent_auto 与内容演化 |
| 指标体系 | `src/openkb_eval/metrics` | 49 | 311.6 KB | 指标口径、扩展指标与窗口校验 |
| 探针服务 | `src/openkb_eval/probes` | 27 | 270.1 KB | 探针与一致性校验（conformance） |
| 报告输出 | `src/openkb_eval/report` | 23 | 120.3 KB | 报告生成与导出 |
| 指标驱动 | `src/openkb_eval/metric_driver` | 12 | 117.8 KB | 指标执行管线与 legacy 适配 |
| 评测流水线 | `src/openkb_eval/pipeline` | 12 | 153.3 KB | 评测流水线编排 |
| 核心引擎 | `src/openkb_eval/engine, src/openkb_eval/core` | 22 | 117.9 KB | 评测引擎与核心抽象 |
| 判定器 | `src/openkb_eval/judge` | 13 | 59.2 KB | 金标准判定与打分 |
| 智能体 | `src/openkb_eval/agent, src/openkb_eval/agent_core, src/openkb_eval/agent_cli` | 22 | 138.9 KB | Agent 运行时、设置与 CLI |
| 命令行 | `src/openkb_eval/cli` | 21 | 68.9 KB | openkb-eval CLI 入口与子命令 |
| 数据集 | `src/openkb_eval/datasets` | 9 | 21.3 KB | 数据集读取与管理 |
| 测试框架 | `src/openkb_eval/testing` | 7 | 46.9 KB | 测试支撑与适配 |
| 适配器配置 | `adapters` | 19 | 33.4 KB | 各产品适配器 YAML 配置（anythingllm/fastgpt/ragflow/dify 等） |
| 测试用例 | `tests` | 139 | 1090.0 KB | 单元与集成测试 |
| 运行脚本 | `scripts` | 54 | 575.4 KB | 适配器基准、指标运行、探针等脚本 |
| 配置 | `config` | 11 | 18.5 KB | Agent 与评测提供方配置 |
| 文档 | `docs` | 110 | 3255.6 KB | 设计与接口文档 |
| 架构记录 | `adr` | 3 | 5.8 KB | 架构决策记录 ADR |
| 评测产物 | `eval` | 59 | 2277.2 KB | 评测输出与基准结果 |
| 样例与夹具 | `samples, fixtures` | 8 | 26.0 KB | 样例数据与测试夹具 |
| 前端页面 | `web` | 9 | 196.0 KB | 控制台与演示页面 |

## 顶层文件

```
.env.example
.gitignore
.gitlab-ci.yml
.pre-commit-config.yaml
CHANGELOG.md
CODE_OF_CONDUCT.md
CONTRIBUTING.md
LICENSE
LICENSE-DATA.md
README.md
ROADMAP.md
SECURITY.md
app.py
boot.py
config.yaml
eval_kb.py
preview.py
preview_snapshot.py
pyproject.toml
requirements.lock.txt
requirements.txt
serve.py
stage_demo.html
visualize.html
交付说明.md
快速上手_接入自己的知识库.md
```

## 打包口径

本包取自 `git archive` 导出的提交快照，内容与 `origin/adapters` 该提交**逐文件一致**（已校验，无缺失无多余，抽样内容与 git blob 逐字节比对一致）。

**已排除**（不属于源码，未纳入本包）：

| 目录 | 原因 | 规模 |
|---|---|---|
| `.venv_mai/` | Python 虚拟环境被误提交进 git（`.gitignore` 漏配该路径），非源码 | 2655 文件 / 82.2 MB |
| `data/` | 运行时数据与评测产物 | 3308 文件 / 8.7 MB |

**如需上述内容**，请从远端仓库单独获取，或告知后可另打全量包。

## 使用提示

```bash
# 安装依赖
pip install -r requirements.txt
# 或使用锁文件
pip install -r requirements.lock.txt

# 运行
python -m openkb_eval.cli --help   # CLI 入口
python serve.py                    # 服务启动
python preview.py                  # 预览
```

配置模板见 `config/`，环境变量样例见 `.env.example`，适配器配置见 `adapters/`。
