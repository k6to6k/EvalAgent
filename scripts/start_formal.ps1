# OpenKB-Eval EvalAgent · 一键启动正式治理台（formal_server，8122，双模式）
#
#   用法：
#     1) R5 历史联调模式（默认，供前端第 1 步复验 40 循环与 R5-RUN-20261222-0004）：
#        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_formal.ps1
#     2) 公司库 8901 联调模式（供前端对接 8901 只读 observation 新测量与方案 A 共享库）：
#        $env:OPENKB_EVAL_MAIN_ROOT = 'D:\学习\KEYAN\openkb-eval_src\openkb-eval_20261225_extraction_v2b'
#        powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_formal.ps1 -Mode company_8901 -TailscaleProxy 'http://127.0.0.1:1056'
#
#   浏览器打开 http://127.0.0.1:8122/static/evolution.html （账号见 results/formal_accounts.json，密码本地生成、不随仓库分发）

[CmdletBinding()]
param(
    [ValidateSet('historical_r5', 'company_8901')]
    [string]$Mode = 'historical_r5',
    [int]$Port = 8122,
    [string]$Profile = 'isolated',
    [string]$DbPath = '',
    [string]$ConfigPath = '',
    [string]$TargetId = '',
    [string]$RetestConfig = '',
    [string]$AccountsPath = 'results/formal_accounts.json',
    [string]$JudgeConsumerUrl = 'http://127.0.0.1:8123',
    [string]$TailscaleProxy = '',
    [switch]$AutoAssembleCompanyShared,
    [switch]$PrintCapabilities
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = $env:PYTHON
if ([string]::IsNullOrWhiteSpace($py)) { $py = 'python' }

# formal_server.py 不自动读 .env，须显式加载 OPENKB_EVAL_* 进进程。
$envFile = Join-Path $root '.env'
if (Test-Path $envFile) {
    Get-Content $envFile -Encoding UTF8 |
        Where-Object { $_ -match '^OPENKB_EVAL_' -and $_ -notmatch '^\s*#' } |
        ForEach-Object {
            $k = ($_ -split '=', 2)[0].Trim()
            $v = ($_ -split '=', 2)[1].Trim()
            Set-Item -Path "env:$k" -Value $v
        }
}

if (-not [string]::IsNullOrWhiteSpace($TailscaleProxy)) {
    $env:OPENKB_EVAL_TAILSCALE_PROXY = $TailscaleProxy
}

$env:PYTHONPATH = Join-Path $root 'src'
$env:PYTHONUTF8 = '1'

if ($Mode -eq 'company_8901') {
    if ([string]::IsNullOrWhiteSpace($DbPath)) { $DbPath = 'results/formal_company.sqlite' }
    if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = 'config/agent.company_fresh.yaml' }
    if ([string]::IsNullOrWhiteSpace($TargetId)) { $TargetId = 'fastgpt_company_insurance' }
    if ([string]::IsNullOrWhiteSpace($RetestConfig)) { $RetestConfig = 'config/retest.company_8901.json' }
    $dbFull = Join-Path $root $DbPath
    if (-not (Test-Path $dbFull)) {
        Write-Host "[start_formal] 初始化公司模式治理库：$dbFull"
        & $py -c "from openkb_eval.evolve.management.service import ManagementService; s = ManagementService(r'$dbFull'); s.close()"
    }
    $sharedDb = Join-Path $root 'eval\agent_input\shared_v13_company.sqlite3'
    if ($AutoAssembleCompanyShared -or -not (Test-Path $sharedDb)) {
        if (-not [string]::IsNullOrWhiteSpace($env:OPENKB_EVAL_MAIN_ROOT)) {
            Write-Host "[start_formal] 装配方案 A 公司库共享输入 DB：$sharedDb"
            & $py -B (Join-Path $root 'scripts\assemble_company_shared_db.py') --out $sharedDb --verify-comparability
            if ($LASTEXITCODE -ne 0) { throw "assemble_company_shared_db.py 失败（exit=$LASTEXITCODE）" }
        } elseif (-not (Test-Path $sharedDb)) {
            Write-Warning "[start_formal] 缺少 $sharedDb 且未设置 OPENKB_EVAL_MAIN_ROOT，请先运行 scripts\assemble_company_shared_db.py"
        }
    }
} else {
    if ([string]::IsNullOrWhiteSpace($DbPath)) { $DbPath = 'results/formal.sqlite' }
    if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = 'data/wiki_e2e/agent.yaml' }
    if ([string]::IsNullOrWhiteSpace($TargetId)) { $TargetId = 'wiki_zh' }
}

$argv = @(
    '-B', 'formal_server.py',
    '--db', $DbPath,
    '--accounts', $AccountsPath,
    '--calibration', 'results/_serve_calibration.json',
    '--profile', $Profile,
    '--config', $ConfigPath,
    '--target-id', $TargetId,
    '--retrieval-config', 'results/wiki_retrieval_config.json',
    '--evidence-dir', 'results/evidence',
    '--port', "$Port"
)
if (-not [string]::IsNullOrWhiteSpace($RetestConfig)) {
    $argv += @('--retest-config', $RetestConfig)
}
if ($JudgeConsumerUrl) { $argv += @('--judge-consumer-url', $JudgeConsumerUrl) }
if ($PrintCapabilities) { $argv += @('--print-capabilities') }

Write-Host "[start_formal] mode=$Mode · http://127.0.0.1:$Port/static/evolution.html"
Write-Host "[start_formal] profile=$Profile · target=$TargetId · config=$ConfigPath · db=$DbPath"
& $py @argv
