# 备份、恢复与受控快照处置

备份是**含运行凭据的受控运维件**（账号文件、探针令牌）。只保存在受控目录，不放进发布 ZIP、日志或可分享证据。可分享的是脱敏 manifest、SHA-256 与前后状态。

## 一致性边界

- 正式管理服务对每个持久化写请求（审批、真实目标写入、执行器回执、撤销、自动复测与启动恢复）持有 runtime 级跨进程内核互斥量；备份控制器持有同一把锁。
- 备份只在没有进行中写入的恢复点开始，使用 SQLite backup API 生成 `formal.sqlite`、`*.operations.sqlite3`、复测 ledger、复测 report store 的一致性副本，并校验 `PRAGMA integrity_check`。
- 清单 schema 为 `evalagent-release-backup/v2`，记录逐文件 SHA-256/大小、必需组件、SQLite 完整性、操作库行校验与受控证据目录。备份包含校准目标、对应执行器操作库（存在时强制）、`formal.sqlite.evidence`、复测请求的账本/report store/新 RUN 材料，以及独立打包的基线 report store 与 QA（`runtime/recovery_assets`）。
- 不会把手写配置或缺失的执行器账本伪装成成功备份：已生效但缺操作库、受控证据缺失/摘要不符、归档但缺重测账本/report store 时备份非零失败。
- `--wait-seconds` 内不能获得独占写入窗口时返回 `BACKUP_BUSY`（退出 75），不生成目标 zip；可稍后重试。

## 在线备份

```powershell
.\backup.ps1 -Output 'D:\protected-backups\evalagent-runtime-20261221.zip'
# 等价 CLI（可设定等待预算）
.\.venv\Scripts\python.exe -B .\release\control.py backup --runtime .\runtime --output 'D:\protected-backups\runtime.zip' --wait-seconds 60
```

拒绝覆盖已有备份；输出 zip、`.sha256` 回执与 zip 内 `backup_manifest.json`。不包含服务日志/PID 或 Probe 可执行代码/KB（启动时由同版本发布包补齐）。

## 异目录恢复预检

1. 在新的同版本发布解包目录运行 `install.ps1`；恢复目标必须不存在或为空。原运行目录可以离线/不可访问。
2. 执行：

```powershell
.\restore.ps1 -Backup 'D:\protected-backups\evalagent-runtime-20261221.zip' -Target 'D:\restored-runtime'
```

恢复在目标同级暂存区完成**全部**校验后才原子启用目标：

- `.sha256` 回执、ZIP 路径穿越/重复/链接、manifest 逐文件 SHA-256/大小与必需组件；
- 旧 `v1` 备份因缺少执行器操作库、受控证据与复测材料保证，明确 `LEGACY_BACKUP_INCOMPLETE` 拒绝，不推断或生成历史快照；
- 缺失/错绑/损坏快照、缺操作库、证据目录缺失或证据 payload 摘要不符、目标版本漂移均在写正式目标前失败；
- `*.operations.sqlite3` 每个应用操作校验 canonical 状态摘要与 `restore.json` 绑定、回执 request_id；重测 ledger 与 report store 做 SQLite 完整性检查。

启用前，副本内的配置路径指向新 runtime；SQLite 的 `evidence.payload_ref`/`handoff_evidence.payload_ref` 只重定位路径索引，**不改证据文件字节和 payload_digest**；重测 ledger `out_dir` 与 retest 配置指向新位置及自包含基线/题集，依赖指向当前新发布包的 `runtime_deps`。不修改发布包内 `runtime_deps`。恢复生成 `restore_receipt.json`（校验份数、证据数、备份摘要），失败清理暂存区且不污染既有环境。

3. 启动并回读：

```powershell
.\start.ps1 -Runtime 'D:\restored-runtime\runtime'
.\healthcheck.ps1 -Runtime 'D:\restored-runtime\runtime'
```

端口沿用备份 `runtime/config.json`。生效后恢复的原单可用授权账号合法撤销并触发真实自动复测；重复撤销/复测/重启不新增任务或归档。恢复归档在 `rollback_recovery_archive`，不等同收益归档 `evolution_archive`。

## 异常快照的授权处置

运行中撤销若被缺失/损坏/错绑快照阻断，API 返回 409、具体原因、请求号与 `incident_id`；管理端页面和 `GET /api/v1/change-requests/{id}` 的 `recovery_issues` 显示安全阻断状态与授权处置入口，目标不会被写。

仅授权管理员在停止接单后，可提交**经外部摘要核验的可信原件**：

```powershell
.\.venv\Scripts\python.exe -B .\release\control.py repair-snapshot --runtime .\runtime `
  --proposal-ref '<proposal_ref>' --request-id '<原 apply 请求号>' `
  --snapshot-file 'D:\trusted-originals\calibration-v1.json' --operator '<管理员>' --reason '<工单/原因>'
```

- 仅接受能通过校准模型校验、其 canonical 摘要与已 APPLIED 操作持久化 `before_version` 一致、且当前目标仍等于记录 `after_version` 的原件；不匹配返回非零，保持阻断。
- 该命令只修复操作库中损坏的恢复快照并记录 `runtime/recovery_manual_actions.json` 审计；不改目标、不创建回执、不清除 PENDING、不宣告撤销成功。之后仍须走授权撤销接口，由正常执行器验证并产生真实回执/复测。
- 没有可信原件时维持安全阻断，需人工核验目标或从已核验的备份恢复；不得直接改库清除 PENDING 或手写成功回执。
