# 初始化 A 统一布局下的 release 隔离 runtime（默认空 formal 业务库，不 seed 夹具）。
# 路径全部由仓库根推导：release/wrappers/ 的上两级即 A 仓库根。
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [string]$Runtime = "",
    [int]$FormalPort = 0,
    [ValidateSet("", "formal", "isolated")]
    [string]$Profile = "",
    [ValidateSet("", "formal", "isolated")]
    [string]$AcceptanceMode = "formal",
    [string]$AgentConfig = "",
    [string]$RetestConfig = "",
    [switch]$NoRetestConfig,
    [string]$JudgeConsumerUrl = "",
    [switch]$Fresh,
    [switch]$DryRun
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
$control = Join-Path $repoRoot 'release\control.py'
if (-not (Test-Path -LiteralPath $control)) {
    [Console]::Error.WriteLine("缺少 release\control.py：$control（请用 -Root 指向 A 仓库根）")
    exit 2
}
if ([string]::IsNullOrWhiteSpace($Runtime)) { $Runtime = Join-Path $repoRoot 'release\runtime' }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = '1'
$argv = @('-B', $control, 'init', '--root', $repoRoot, '--runtime', $Runtime)
if ($FormalPort -gt 0) { $argv += @('--formal-port', "$FormalPort") }
if (-not [string]::IsNullOrWhiteSpace($Profile)) { $argv += @('--profile', $Profile) }
if (-not [string]::IsNullOrWhiteSpace($AcceptanceMode)) { $argv += @('--acceptance-mode', $AcceptanceMode) }
if (-not [string]::IsNullOrWhiteSpace($AgentConfig)) { $argv += @('--agent-config', $AgentConfig) }
if (-not [string]::IsNullOrWhiteSpace($RetestConfig)) { $argv += @('--retest-config', $RetestConfig) }
if ($NoRetestConfig) { $argv += '--no-retest-config' }
if (-not [string]::IsNullOrWhiteSpace($JudgeConsumerUrl)) { $argv += @('--judge-consumer-url', $JudgeConsumerUrl) }
if ($Fresh) { $argv += '--fresh' }
if ($DryRun) { $argv += '--dry-run' }
& $py @argv
exit $LASTEXITCODE
