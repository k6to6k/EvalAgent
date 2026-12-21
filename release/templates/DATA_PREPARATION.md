# 数据与资产准备（A 统一布局）

## 1. A 布局的数据/资产位置

- `data/wiki_e2e/agent.wiki.yaml`：默认 wiki agent profile（`target=wiki_zh`；探针 8120 / 指标 8782 / 目录 8790 与 `scripts/start_services.ps1` 一致）；`config/agent.yaml` 为通用样例；`config/retest.wiki.json` 为存在时默认恢复复测配置。
- `data/wiki_e2e/`：共享库、目录服务脚本、指标注册表、回放夹具与说明；`data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl` 是跟踪的回放题集。
- `results/`：模型/校准/检索配置与验收证据；默认复测配置引用 `results/wiki_retrieval_config.json`（由 A 真实执行器读写）。
- `kb/wiki_zh/{chunks.jsonl,vectors.npy,docs.jsonl,meta.json,qa.jsonl}` 与 `models/bge-base-zh-v1.5/*`：Git 忽略的运行资产，由 A 的 `scripts/integration/install_b_assets.py` 按 `scripts/integration/b_assets_manifest.json` 校验 17 项 SHA-256 后安装；**不在 release 备份/恢复范围内**，重新部署时用同一安装脚本准备。
- `feat__metrics-probes/`、`openkb/`、`openkb_llama/`、`src/openkb_eval/`：A 现有源码；本层不复制，也不把它们藏进 runtime。

本层不包含旧 B 发布包的隔离候选知识库、S4 题集或随包基线；`init_runtime` 不生成任何“验收基线”。formal profile 只做真实配置/能力预检，缺项即 fail-closed。

## 2. 安装资产

```powershell
# 从 B adapters 源目录核验 17 项并安装到当前 A 仓库根的 kb/ 与 models/
.\release\wrappers\install.ps1 -AssetsSource '<B adapters 目录>'
# 仅核验源资产哈希，不写目标
.\release\wrappers\install.ps1 -CheckAssetsOnly -AssetsSource '<B adapters 目录>'
```

清单见 `scripts/integration/b_assets_manifest.json`；安装脚本拒绝整目录复制、只复制显式条目并逐字节核验。`install.ps1` 在未提供 `-AssetsSource` 时检查关键资产是否已存在，缺失则非零退出（`-SkipAssets` 可仅安装依赖，但正式 profile 仍需资产）。

## 3. 真实五阶段与恢复复测数据

1. 在 A 根 `.env` 配置真实令牌（`OPENKB_EVALAGENT_PROBE_TOKEN`、`OPENKB_EVALAGENT_METRIC_TOKEN`、`OPENKB_EVALAGENT_LLM_API_KEY` 等；不要提交）。
2. 按 A 文档运行 `scripts/start_services.ps1`，确认探针/指标/目录可用（`results/_probe_service.*.log` 等）。
3. 真实恢复复测配置（默认 `config/retest.wiki.json`）需包含不可变基线版本/任务/批次与 `current_version`（如 `retrieval_config` 指向 A 真实检索配置），不能由“当前配置摘要”冒充基线；没有可用配置时不要伪造，撤销应如实返回 `NOT_CONFIGURED`。
4. `init_runtime` 自动记录存在的 `config/retest.wiki.json`（或 `--retest-config` 显式路径；`--no-retest-config` 禁用）；`formal_server.py` 收到 `--retest-config` 才装配协调器。构建协调器不发网络请求；只有真实撤销/显式复测才调用指标服务。基线/批次/版本必须来自真实指标数据。
5. 备份/恢复边界：`http` 复测配置只备份配置并重定位路径，不备份 A 仓库级目标文件；`report_store_runner` 的基线 report store、题集、适配器配置会随备份放入 `recovery_assets/`，恢复时指向新 runtime 的 `recovery_assets/`。基线必须由真实 Probe + `scripts/metrics_run_adapter.py` 运行生成，不手写数值。

## 4. 生产替换与边界

- 生产目标知识库/题集/基线应独立准备与校验（语料哈希、版本指纹、RUN/批次绑定）；不要把本地 wiki 演示数据当作生产发布数据。
- 生产检索配置/目标状态属于 A 仓库与正式执行器管理；release 备份只保护 `runtime/` 的治理状态，不搬移仓库级目标文件，也不替代 A 的正式验收。
- 真实 LlamaIndex/faiss、外部 LLM/指标服务与自动恢复复测的端到端需在受控环境验证；本轮不声明 G5/G7 或新机通过。
