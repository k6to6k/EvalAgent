# 数据准备与索引/基线重建说明

## 包内自包含隔离验收数据

- `data/s4_candidates/kb/s4_candidates`：S4 候选知识库快照（来自原 S4 natural 真实候选材料），由本地 Probe 服务读取。
- `data/s4_candidates/eval/datasets/S4-D1/qa.jsonl`：S4-D1 题集（252 题，QA-D1，版本取文件 SHA-256 前 16 位）；仅隔离验收。
- `data/s4_candidates/report_store.db`：构建 W5 包时用**真实 Probe + 真实 `metrics_run_adapter.py`（1fc5981）**对上述题集/知识库重新执行 T2 formal 得到的基线；不是旧手工伪值。其范围 `target=s4_candidates, adapter=httpjson, track=PUBLIC`，包含 `recall_in_domain`、`ndcg` 等真实结果；baseline RUN/批次/值/摘要记于 `baseline_metadata.json` 和构建清单。
- `data/s4_candidates/adapter.template.yaml`：探针 HTTP 适配器模板（含必填协议字段/响应路径），运行时只替换本地 Probe URL。

## 生产替换/索引重建

1. 在独立工作目录准备目标知识库快照与精确版本题集；本包附带的 S4 数据不得当作生产发布数据。SQLite/元数据采用复制替换，不修改本发布包原件。
2. 目标索引（以 OpenKB 为例）：按目标库构建工具/原始材料生成 `kb/<name>/{meta.json,docs.jsonl,chunks...}` 并校验 `corpus_sha256`/文档数/版本指纹；OpenKB Probe 启动时读取 `runtime/probe/kb/<name>`。本包仅随附探针运行源码，不提供任意生产语料的向量索引训练服务；生产大型向量索引应在目标侧按其既有构建流水线生成后作为只读快照放入，不能伪造索引/版本。
3. 制作适配器配置：复制 `adapter.template.yaml`，将 `sut.name`、`base_url`、认证 token 环境变量及探针响应字段映射为目标实际值；token 只运行时注入。
4. 生成新基线（示例，PowerShell；用本包 `.venv` Python 与包内依赖，不清除发布目录）：

```powershell
$py = '.\.venv\Scripts\python.exe'
$runner = '.\runtime_deps\openkb-eval-adapters\scripts\metrics_run_adapter.py'
$out = '.\runtime\production_baseline'
New-Item -ItemType Directory -Force $out | Out-Null
& $py -B $runner --adapter httpjson --config '.\runtime\adapter.yaml' `
  --base-url 'http://127.0.0.1:<probe_port>' --qa '<目标题集路径>' `
  --trigger-level T2 --formal --quiet --out "$out\runs" --store "$out\report_store.db" --no-live --kb '<目标 kb 名>'
```

5. 校验新 report store：RUN 编号/批次、目标/适配器/轨道、题集版本、registry/scoring 版本、reportable/coverage/样本完整；只有当 baseline 的 `system_version` 与实际变更前目标版本一致才可用于复测。将新 report store/数据集/适配器纳入受控基线目录并更新 `runtime/retest.json` 的 baseline_store、baseline_task_id、baseline_batch_id、baseline_system_version、track 等（不要沿用 S4 包内元数据）。
6. 若只做本地验收重建：使用包内 `.venv`、同一 `data/s4_candidates` 题集/KB 与 `--trigger-level T2 --formal`；新 RUN 会使用新编号/新输出目录，不覆盖旧运行档案。重建后重新执行显式 `init_runtime.ps1 -AcceptanceMode isolated -Fresh` 并跑隔离 HTTP 验收；普通 `init_runtime.ps1` 不生成验收夹具。

## 边界

- 包内 baseline 是构建时真实重算的隔离验收基线；`retest` 时由包内真实 Probe+runner 再次执行生成新 RUN/新批次，不复用基线值冒充复测。
- 生产索引重建可能需要额外大型模型/依赖，本包不把这些未随包能力声称为已安装；需按目标侧流水线准备只读索引快照。
