# F5 本地 Wiki 机制闭环验收脚本（非正式、非 FastGPT）

这些脚本用于复跑 **F5 / 03-P02** 的 B 侧本地可独立完成部分：在隔离的 127.0.0.1:28xxx 栈上，通过候选 `formal_server` 的真实业务 HTTP API 完成
real G3 → 提案 → QA1/Ops1 双签 → 真实 apply → 读回 → 两周期真实复测 → 自动判定/归档 → 撤销/恢复复测 → 重启回查 → 历史 DB 副本兼容读取。

**边界**：目标为本地 Wiki `wiki_zh`，`formal=false`、`allow_unreportable=true`、本地 `gain_period_s=90` 机制窗。不是 FastGPT、不是正式收益、不是甲方两周期验收；不得把 90s 本地窗口当作正式周期。

## 运行前置

- Windows；`python` 依赖可用；`<KEYAN>/openkb-eval_src/key.env` 有真实 DeepSeek 凭据（仅由本地 gateway 进程内读取，不写入代码/日志）。
- 历史资产：
  - `<KEYAN>/openkb-eval_src/_local_stack`（agent/metric 共享库、基线 report store、本地栈资产）
  - `<KEYAN>/EvalAgent_AB_PR_20261222_2135/kb/wiki_zh` + `models/bge-base-zh-v1.5`（真实 WikiIndex/BGE）
  - `<KEYAN>/EvalAgent_B_P0_5至P0_8_20261221/eval/datasets/QA-D3/cases.jsonl`（基线一致的 21 题 QA-D3，sha256 前缀 `9f255200622a7c2b`）
- 候选仓库根：`F5_CANDIDATE_ROOT`（不设时按当前脚本在仓库中的相对位置推导）。
- 外部工作目录：`F5_WORKDIR`（不设时默认为脚本目录；`--fresh` 会重建该目录下 `assets/config/runtime_new/runtime_compat`，不会修改上述历史原件）。
- `<KEYAN>` 指候选仓库的父目录；`<runtime>/f5` 为本轮运行资产目录，可用环境变量 `F5_WORKDIR` 指向任意空/独立目录。

## 最短复跑

```powershell
# 先将本目录脚本复制到独立运行目录（该目录即 F5_WORKDIR）
$env:F5_WORKDIR = '<runtime>\f5'
python "$env:F5_WORKDIR\run_all.py" --fresh
```

`run_all.py` 会：`prepare_runtime --fresh` → `stack_ctl start --mode new` → 真实 G3（最多 4 次，漂移提案经业务 API reject）→ `run_main_flow`（审批/两周期/归档/撤销/重启）→ `collect_final_evidence` → 切 `runtime_compat` 读历史副本 → `stack_ctl stop`。真实 LLM 与 90s 窗口约需 8–10 分钟。

分步脚本即本轮实际执行顺序；`README` 对应的完整证据在 `F5_WORKDIR\evidence\`，主报告见 `F5_WORKDIR\F5_复测与归档回执_本地闭环证据_20261224.md`。

## 离线回归（可选）

```powershell
cd <candidate>
python -m pytest `
 tests/integration/test_archive_closeout_alignment.py `
 tests/unit/evolve/test_rollback_retest.py `
 tests/unit/evolve/test_retest_concurrency.py `
 tests/unit/evolve/test_retest_mode_isolation.py `
 tests/unit/evolve/test_closeout_binding.py `
 tests/unit/evolve/test_gain_config_wiring.py `
 tests/integration/test_n2_auto_sync_two_cycles.py `
 -q --basetemp="<runtime>\f5\tmp\pytest_f5" -p no:cacheprovider
```

预期 `99 passed`（约 25s）。

## 脚本清单

| 文件 | 作用 |
|---|---|
| `prepare_runtime.py` | 复制准备本地资产/配置，初始化空 `runtime_new` 与历史副本 `runtime_compat` |
| `stack_ctl.py` | 启动/停止/重启 6 个本地服务（gateway 28090、judge 28123、formal 28127、probe 28220、metric 28482、catalog 28490） |
| `run_g3.py` | 通过 `POST /api/v1/runs` 发起真实 G3 并轮询 |
| `run_drift_check.py` | 漂移提案 approve 409 阻断 + 真实 reject |
| `run_main_flow.py` | 从有效 pending 提案开始：双签、重复回调、验证、归档、撤销、重启 |
| `run_verify_part.py` | 从已 APPLIED 提案继续（本轮首次验证因 QA-D3 版本失败后使用） |
| `run_compat_readback.py` | 候选读取历史真实机制 DB 副本（只读；旧原件不变） |
| `collect_final_evidence.py` | 最终 DB 快照、生命周期、复测原始件、目标账本提取 |
| `run_all.py` | 从零编排驱动 |

注：本目录脚本为本轮实际运行版本的副本。默认端口 28xxx，不访问 8110/远端；运行结束务必确认 `stack_ctl.py status` 与端口空闲。`run_all.py` 要求 `F5_WORKDIR` 中已有本目录脚本副本（或直接把本目录作为 `F5_WORKDIR`）。
