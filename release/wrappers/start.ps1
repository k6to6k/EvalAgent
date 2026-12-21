# 启动 A 主入口：
#   -Mode formal（默认）→ release/control.py start → A 根 formal_server.py（认证、默认 formal profile）
#   -Mode demo          → A 根 scripts/start_agent.ps1（本地 X-Demo-User，仅环回演示；不归本层 stop/backup 管理）
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [string]$Runtime = "",
    [ValidateSet("formal", "demo")]
    [string]$Mode = "formal",
    [ValidateSet("", "formal", "isolated")]
    [string]$Profile = "",
    [switch]$DryRun,
    [int]$DemoPort = 8001,
    [string]$DemoDb = ""
)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
if (-not [string]::IsNullOrWhiteSpace($Root)) { $repoRoot = (Resolve-Path -LiteralPath $Root).Path }
$venvPython = Join-Path $repoRoot '.venv\Scripts\python.exe'
$py = ''
if (-not [string]::IsNullOrWhiteSpace($Python)) { $py = $Python }
elseif (Test-Path -LiteralPath $venvPython) { $py = $venvPython }
elseif (-not [string]::IsNullOrWhiteSpace($env:PYTHON)) { $py = $env:PYTHON }
else { $py = 'python' }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = '1'
if ($Mode -eq 'demo') {
    if (-not [string]::IsNullOrWhiteSpace($Profile)) {
        [Console]::Error.WriteLine('-Profile 只适用于 -Mode formal；-Mode demo 直接委托 A 根 scripts\start_agent.ps1（本地演示身份）。')
        exit 2
    }
    $startAgent = Join-Path $repoRoot 'scripts\start_agent.ps1'
    if (-not (Test-Path -LiteralPath $startAgent)) {
        [Console]::Error.WriteLine("缺少 A 主入口 scripts\start_agent.ps1：$startAgent（请用 -Root 指向 A 仓库根）")
        exit 2
    }
    $demoParams = @{ Port = $DemoPort }
    if (-not [string]::IsNullOrWhiteSpace($DemoDb)) { $demoParams['DbPath'] = $DemoDb }
    if ($DryRun) {
        Write-Output ("DRY_RUN mode=demo script=$startAgent Port=$DemoPort DbPath=$DemoDb")
        exit 0
    }
    Write-Host '[start] -Mode demo：委托 A 主入口 scripts\start_agent.ps1（X-Demo-User 本地演示，仅环回）。'
    Write-Host '[start] 该模式为前台进程，不写入 release runtime 的 PID；停止用 Ctrl+C。正式认证/备份/健康请用 -Mode formal。'
    & $startAgent @demoParams
    exit $LASTEXITCODE
}
$control = Join-Path $repoRoot 'release\control.py'
if (-not (Test-Path -LiteralPath $control)) {
    [Console]::Error.WriteLine("缺少 release\control.py：$control（请用 -Root 指向 A 仓库根）")
    exit 2
}
if ([string]::IsNullOrWhiteSpace($Runtime)) { $Runtime = Join-Path $repoRoot 'release\runtime' }
$argv = @('-B', $control, 'start', '--root', $repoRoot, '--runtime', $Runtime)
if (-not [string]::IsNullOrWhiteSpace($Profile)) { $argv += @('--profile', $Profile) }
if ($DryRun) { $argv += '--dry-run' }
& $py @argv
exit $LASTEXITCODE
