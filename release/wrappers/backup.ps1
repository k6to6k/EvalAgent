# 生成一致性 runtime 备份 v3（含运行凭据，按受控敏感文件保管；输出 zip 必须位于 runtime 之外）。
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [string]$Runtime = "",
    [Parameter(Mandatory = $true)][string]$Output,
    [double]$WaitSeconds = 60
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
$argv = @('-B', $control, 'backup', '--root', $repoRoot, '--runtime', $Runtime, '--output', $Output, '--wait-seconds', "$WaitSeconds")
& $py @argv
exit $LASTEXITCODE
