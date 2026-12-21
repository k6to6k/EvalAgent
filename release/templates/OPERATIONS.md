# 运维说明

## 本地发布运行目录

- 发布代码在解包目录只读使用；可变状态全部位于 `runtime/`：`formal.sqlite`、`calibration.json`、`accounts.json`、`retest.json`、`adapter.yaml`、`secrets/`、`retests/`、`logs/`、PID/启停记录。
- `runtime/logs/probe.log` / `formal.log` 为本地标准输出日志；`runtime/retests/retest_ledger.sqlite3` 是真实复测幂等账本，每个请求的输出、新 RUN JSON/MD/cases 与独立 report store 在 `runtime/retests/requests/<id>/`。
- 服务只绑定 `127.0.0.1`。生产接入需在前方配置 TLS/反向代理、企业 SSO/真人身份和网络策略；本包账号是服务端独立测试账号，不声称企业 SSO 或真人签署。

## 启动/停止/健康

```powershell
.\start.ps1
.\healthcheck.ps1
.\stop.ps1
.\stop.ps1 -Force
```

- 正常关闭：`control.py stop` 向本次启动的 PID 发送 Ctrl+Break，等待最多 12 秒；记录退出/是否回退。若服务已自行退出，记录 `already_exited`。
- 强制终止：`stop.ps1 -Force` 使用 `taskkill /T /F`，用于强制终止重启恢复性测试。强制终止不保证服务完成收尾，但已提交数据/归档必须仍可回读。
- 仅停止 `runtime/pids.json` 记录的 PID；不要对不相关进程使用 PID 文件。
- 健康检查：Probe `GET /health`、管理 `GET /api/v1/health`，并核对目标校准版本/PID。

## 正式 HTTP 操作摘要

1. `POST /api/v1/auth/login {username,password}` 获取服务端会话 token（也可使用服务端 Basic；客户端角色头不授权）。
2. `GET /api/v1/change-requests` / `GET /api/v1/change-requests/{chg_id}` 查看原单、风险、证据、状态、回滚归档。
3. `POST /api/v1/change-requests/{chg_id}/approve {note}`：QA1、Ops1 两个不同角色；第二签后才真实实施。批准/实施失败不报告成功。
4. `POST /api/v1/change-requests/{chg_id}/revoke {reason}`：授权真实恢复，成功回执后自动复测并归档；失败时 `retest_state=ERROR` 与 `retest_error`，不假称完成。
5. `POST /api/v1/change-requests/{chg_id}/retest {reason}`：手工重放/恢复使用同一幂等路径。
6. 前端与 API 同源由 formal server 提供；打开 `http://127.0.0.1:<formal_port>/`。

## 日志与故障排除

- 启动失败查看 `runtime/last_start.json` 中日志尾部；未初始化时先执行 `init_runtime.ps1`。
- 普通初始化是 `formal` 空库，缺少真实配置/令牌/执行器时启动会报告 `FORMAL_CAPABILITIES_NOT_READY`，这是明确的未就绪；只有显式 `-AcceptanceMode isolated` 才允许本地预置验收夹具。
- 401/403：账号不使用 X-Demo-User；登录会话来自服务端账号文件，重启后内存会话失效，重新登录即可。
- 复测失败：读 `runtime/logs/formal.log`、`runtime/retests/requests/<request>/runner.log` 与 ledger；补齐 Probe/依赖后通过 `/retest` 或重启恢复，不手工伪造归档。
- Review 记录/计数：可直接只读查询 `runtime/formal.sqlite` 的 `change_approval`、`proposal_lifecycle_event`、`handoff_proposal_event_detail`、`rollback_recovery_archive`、`evolution_archive`。

## 备份/恢复

见 `docs/BACKUP_RESTORE.md`。备份含运行凭据，按受控敏感文件保管。
