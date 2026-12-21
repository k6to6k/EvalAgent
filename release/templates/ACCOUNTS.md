# 账号初始化与服务端认证说明（不含凭据）

1. `init_runtime.ps1` 在运行目录生成 `runtime/accounts.json`，包含两个不同角色的服务端账号：`QA1`（quality，approver=true）、`Ops1`（ops，approver=true）。密码在运行时随机生成，只在运行目录保存；脚本/日志/发布包/验收证据均不打印或复制明文。
2. 也可单独执行 `.\init_accounts.ps1`（已有文件默认拒绝覆盖）或 `.\init_accounts.ps1 -Force` 重新生成。重新生成会使旧密码/会话失效，应在停止服务并完成备份后执行；不会清除数据库里的历史签署。
3. 文件字段：`username`、`password`（运行时秘密）、`role`、`approver`。正式部署应由企业身份/密钥系统注入或替换该运行时文件，仅服务端可信代码读取；不要提交到版本库。
4. 认证：`POST /api/v1/auth/login` 校验服务端账号后发放随机 Bearer/cookie 会话；`/auth/logout` 失效；客户端 `X-Demo-User`/`X-Role` 不授予权限。审批要求作者不可自审、高风险需两个不同角色分别签署；同一人重复签不累计第二票。
5. 验收脚本从 `runtime/accounts.json` 读取账号仅用于本地真实 HTTP 登录，不把密码写入命令日志/证据。本包默认账号是隔离验收账号，不代表真人签署或企业 SSO。
