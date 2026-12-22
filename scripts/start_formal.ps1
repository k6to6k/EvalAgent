# OpenKB-Eval EvalAgent · 一键启动正式治理台（formal_server，8122，含登录与真实五阶段）
#
#   用法：
#     $env:PYTHON = 'D:\kwn\Software\miniconda\envs\env311\python.exe'   # 你的 python 路径
#     powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_formal.ps1
#     浏览器打开 http://127.0.0.1:8122/static/evolution.html （账号见 results/formal_accounts.json，密码本地生成、不随仓库分发）
#
# 前置：
#   1) 三服务已起（scripts\start_services.ps1），且 .env 已配 OPENKB_EVALAGENT_* 令牌；
#   2) 运行资产已安装（scripts\integration\install_b_assets.py）；
#   3) 已存在 results/formal_accounts.json、results/_serve_calibration.json、results/wiki_retrieval_config.json。
#
# 说明：
#   - 默认 --profile isolated（允许缺 judge_consumer 仍启动，用于受控验收）；
#     需全部能力就绪时改 -Profile formal 并另起 judge_consumer.py（8123）。
#   - 本脚本会自动加载 .env 的 OPENKB_EVALAGENT_* 环境变量（formal_server 不自行读 .env）。

[CmdletBinding()]
param(
    [int]$Port = 8122,
    [string]$Profile = 'isolated',
    [string]$DbPath = 'results/formal_wiki.sqlite',
    [string]$ConfigPath = 'data/wiki_e2e/agent.wiki.yaml',
    [string]$TargetId = 'wiki_zh',
    [string]$JudgeConsumerUrl = 'http://127.0.0.1:8123'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = $env:PYTHON
if ([string]::IsNullOrWhiteSpace($py)) { $py = 'python' }

# formal_server.py 不自动读 .env，须显式加载 OPENKB_EVALAGENT_* 进进程。
$envFile = Join-Path $root '.env'
if (Test-Path $envFile) {
    Get-Content $envFile -Encoding UTF8 |
        Where-Object { $_ -match '^OPENKB_EVALAGENT_' -and $_ -notmatch '^\s*#' } |
        ForEach-Object {
            $k = ($_ -split '=', 2)[0].Trim()
            $v = ($_ -split '=', 2)[1].Trim()
            Set-Item -Path "env:$k" -Value $v
        }
}

$env:PYTHONPATH = Join-Path $root 'src'
$env:PYTHONUTF8 = '1'

$argv = @(
    '-B', 'formal_server.py',
    '--db', $DbPath,
    '--accounts', 'results/formal_accounts.json',
    '--calibration', 'results/_serve_calibration.json',
    '--profile', $Profile,
    '--config', $ConfigPath,
    '--target-id', $TargetId,
    '--retrieval-config', 'results/wiki_retrieval_config.json',
    '--evidence-dir', 'results/evidence',
    '--port', "$Port"
)
if ($JudgeConsumerUrl) { $argv += @('--judge-consumer-url', $JudgeConsumerUrl) }

Write-Host "[start_formal] 正式治理台：http://127.0.0.1:$Port/static/evolution.html"
Write-Host "[start_formal] profile=$Profile · db=$DbPath · 账号见 results/formal_accounts.json"
& $py @argv
