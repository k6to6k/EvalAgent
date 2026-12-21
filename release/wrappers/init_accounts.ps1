# 重新生成 release runtime 的服务端账号（不打印密码；已有文件需显式 -Force 覆盖）。
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [string]$Runtime = "",
    [switch]$Force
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
$argv = @('-B', $control, 'init-accounts', '--root', $repoRoot, '--runtime', $Runtime)
if ($Force) { $argv += '--force' }
& $py @argv
exit $LASTEXITCODE
