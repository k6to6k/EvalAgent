# OpenKB-Eval EvalAgent · 一键启动 Web 进化中心（前端 + 后端）
#
# 一条命令拉起智能体管理端：
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_agent.ps1
#   # 浏览器打开 http://127.0.0.1:8001/
#
# 承载内容：
#   - 后端：evolve/management/api.py 的 27 个 /api/v1/* 接口（FastAPI）
#   - 前端：web/evolution.html（五阶段耗时 + 「查看完整过程」详情页 + 审批/撤销/复测）
#   - 审批名单：config/agent.yaml 的 evolution.approval.approvers（双人会签）
#
# 可选参数：
#   -Port 8001             服务端口
#   -DbPath <path>         管理端库（默认 results/mgmt.sqlite）
#   -ProposalDbPath <path> 已废弃！统一使用管理库内正式 handoff 生命周期；传入会被拒绝启动。
#
# 说明：本脚本只起「智能体程序本体」（链路 A）。真实五阶段跑批（链路 B）需另起
#       探针 8120 / 指标 8782 / 目录 8790，见 docs/智能体组交付文档/本地安装启动说明_智能体组.md §3。

[CmdletBinding()]
param(
    [int]$Port = 8001,
    [string]$DbPath = "",
    [string]$ProposalDbPath = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = Join-Path $root 'src'

# Python 解释器：优先 $env:PYTHON，否则 PATH 上的 python
$py = $env:PYTHON
if ([string]::IsNullOrWhiteSpace($py)) {
    $py = 'python'
}

$argv = @('serve_agent.py', '--port', "$Port")
if ($DbPath) { $argv += @('--db', $DbPath) }
if ($ProposalDbPath) { $argv += @('--proposal-db', $ProposalDbPath) }

Write-Host "[start_agent] 启动 Web 进化中心：http://127.0.0.1:$Port/"
Write-Host "[start_agent] 管理库：$($DbPath -or 'results/mgmt.sqlite')"
Write-Host "[start_agent] 提案库：统一使用管理库（real formal store）；旧 -ProposalDbPath 已废止"
Write-Host "[start_agent] 本地演示身份仅允许环回地址；正式认证部署请用：python formal_server.py --db ... --accounts ... --calibration ..."
& $py @argv
