# 备份、恢复与受控快照处置（A 统一布局）

备份是**含运行凭据的受控运维件**（`accounts.json`、服务端账号密码）。只保存在受控目录，不放进 `release/`、日志或可分享证据。可分享的是脱敏 manifest、SHA-256 与前后状态。

## 1. 备份 schema 与范围

- 本层备份 schema 为 `evalagent-release-backup/v3`（`layout=a-unified`）；与旧 B 发布包的 v1/v2 不兼容。恢复时遇到 v1/v2 明确返回 `LEGACY_BACKUP_LAYOUT_UNSUPPORTED`，不推断、不改写。
- A 布局只备份 `runtime/` 的状态：`config.json`、`accounts.json`、受控证据目录、`formal.sqlite` 与 `calibration.json`、存在时的 `*.operations.sqlite3`、`retests/`、`recovery_manual_actions.json`；存在 `retest_config` 时把归一化后的配置副本放入 `recovery_assets/retest_config.json`。
- 若复测配置为 `report_store_runner`，还打包基线 report store、QA 题集与适配器配置到 `recovery_assets/`；`http` 类型只保存配置，不打包外部指标服务或 A 仓库级目标文件。
- **不备份**：日志、PID/启停记录、`release/` 代码、`kb/` 与 `models/` 资产、A 根 `results/` 下的仓库级目标/校准文件（例如默认复测配置引用的 `results/wiki_retrieval_config.json`）。这些由 A 仓库/资产安装/正式配置管理；恢复后 `current_version` 路径重定位到当前 A 根，但不会把旧目标文件复制回来。
- 备份输出必须在 runtime 之外；已存在同名输出拒绝覆盖。zip 内含 `backup_manifest.json`（逐文件 SHA-256/大小、必需组件、目录清单、SQLite 完整性、操作库行校验、证据摘要），同级写 `.sha256` 回执。

## 2. 一致性边界

- `formal_server.py` 对每个持久化写请求持有 runtime 级跨进程互斥量；备份控制器持有同一把锁（`runtime_gate.mutation_gate`）。
- 备份在无进行中写入的恢复点开始，用 SQLite backup API 生成数据库一致性副本并校验 `PRAGMA integrity_check`。
- 不会把缺失的执行器操作库、缺失/越界/摘要不符的受控证据、缺基线的 `report_store_runner` 归档伪装成成功备份。
- `--wait-seconds` 内不能获得独占写窗口时返回 `BACKUP_BUSY`（退出 75），不生成目标 zip，可稍后重试。

## 3. 在线备份

```powershell
.\release\wrappers\backup.ps1 -Output 'D:\protected-backups\release-runtime.zip'
# 等价 CLI（可设等待预算）
.\.venv\Scripts\python.exe -B .\release\control.py backup --runtime .\release\runtime --output 'D:\protected-backups\release-runtime.zip' --wait-seconds 60
```

输出 zip、`.sha256` 回执与 zip 内 `backup_manifest.json`。备份不包含 Probe 可执行代码/KB，也不含 A 三服务状态。

## 4. 异目录恢复预检

1. 在 A 仓库根（同版本或兼容版本）准备；恢复目标必须不存在或为空。原运行目录可以离线/不可访问。恢复只写 `<Target>/runtime`，不修改当前 A 仓库的 `results/`、`config/` 或 `release/`。
2. 执行：

```powershell
.\release\wrappers\restore.ps1 -Backup 'D:\protected-backups\release-runtime.zip' -Target 'D:\restored-release'
```

恢复在目标同级暂存区完成**全部**校验后才原子启用目标：

- `.sha256` 回执、ZIP 路径穿越/重复/链接、manifest 逐文件 SHA-256/大小、必需组件与目录清单；
- 旧 v1/v2 备份拒绝；缺配置/账号/校准/证据目录、缺操作库、证据 payload 越界/缺失/摘要不符、目标版本漂移等均在启用前失败；
- `*.operations.sqlite3` 校验 canonical 状态摘要与 `restore.json` 绑定、回执 request_id；所有 SQLite 做完整性检查；
- `report_store_runner`：校验并恢复自包含基线/题集/适配器，`dependency_root` 指向当前 A 根，`runner_script` 指向 A 根 `scripts/metrics_run_adapter.py`，`retests_dir`/`out_dir` 重定位到新 runtime；
- `http` 类型：`retest_config` 归一化副本随备份恢复，`current_version.path` 等旧 A 根路径重写到当前 A 根；回执记录 `external_target.present_now`，外部目标文件本身不在备份中（不搬移、不改写 A 仓库状态）；
- 证据只重定位 SQLite `payload_ref` 路径索引，**不改证据字节和 payload_digest**；恢复生成 `restore_receipt.json`（schema `evalagent-release-restore-receipt/v2`，含校验份数、证据数、备份摘要、当前 A 根代码路径）。
- 失败清理暂存区，不污染既有环境。

3. 启动并回读：

```powershell
.\release\wrappers\start.ps1 -Runtime 'D:\restored-release\runtime'
.\release\wrappers\healthcheck.ps1 -Runtime 'D:\restored-release\runtime'
```

端口沿用备份 `config.json`；`config.root` 更新为当前 A 根。正式 profile 的能力（真实配置/令牌/judge_consumer/资产）仍需当前环境满足，否则 fail-closed。恢复归档在 `rollback_recovery_archive`，不等同收益归档。

## 5. 异常快照的授权处置

仅授权管理员在停止接单后，可提交**经外部摘要核验的可信原件**：

```powershell
.\.venv\Scripts\python.exe -B .\release\control.py repair-snapshot --runtime .\release\runtime `
  --proposal-ref '<proposal_ref>' --request-id '<原 apply 请求号>' `
  --snapshot-file 'D:\trusted-originals\calibration-v1.json' --operator '<管理员>' --reason '<工单/原因>'
```

- 仅接受能通过校准模型校验、其 canonical 摘要与已 APPLIED 操作持久化 `before_version` 一致、且当前目标仍等于记录 `after_version` 的原件；不匹配返回非零，保持阻断。
- 该命令只修复操作库中损坏的恢复快照并记录 `runtime/recovery_manual_actions.json` 审计；不改目标、不创建回执、不清除 PENDING、不宣告撤销成功。之后仍须走授权撤销接口，由正常执行器验证并产生真实回执/复测。
- 没有可信原件时维持安全阻断，需人工核验目标或从已核验的备份恢复；不得直接改库清除 PENDING 或手写成功回执。
