# 账号初始化与服务端认证说明（不含凭据）

1. `init_runtime.ps1`（或 `control.py init`）在 runtime 目录生成 `accounts.json`，包含两个不同角色的服务端账号：`QA1`（quality，approver=true）、`Ops1`（ops，approver=true）。密码在运行时随机生成，只在 runtime 保存；脚本/日志/发布文件/证据均不打印或复制明文。
2. 也可单独执行 `init_accounts.ps1`（已有文件默认拒绝覆盖，退出 2）或 `init_accounts.ps1 -Force` 重新生成。重新生成会使旧密码/会话失效，应在停止服务并完成备份后执行；不会清除数据库里的历史签署。
3. 文件字段：`username`、`password`（运行时秘密）、`role`、`approver`。正式部署应由企业身份/密钥系统注入或替换该运行时文件，仅服务端可信代码读取；不要提交到版本库。runtime 目录由 `release/.gitignore` 忽略。
4. 认证：默认 `formal` profile 使用 **A 根 `formal_server.py`** 的服务端账号体系：`POST /api/v1/auth/login` 校验服务端账号后发放随机 Bearer/HttpOnly cookie 会话；`/auth/logout` 失效；过期返回 401。客户端 `X-Demo-User`/`X-Role` 不授予权限；审批要求作者不可自审、高风险需两个不同角色分别签署；同一人重复签不累计第二票。可用 `--profile isolated` 做本地认证冒烟，认证机制不变。
5. 本地演示入口 `scripts/start_agent.ps1`（或 `start.ps1 -Mode demo`）仍使用 `X-Demo-User` 预设审批人，只允许绑定环回地址，**不是**正式认证部署；正式认证/只读/能力诊断请用 `formal_server.py`。
6. 本层账号是隔离验收用的服务端账号，不代表真人签署或企业 SSO；生产接入需在前方配置 TLS、企业 SSO/可信身份与网络策略。
