# 旧 W5 干净发布包验收已退役：本入口只把显式拒绝传递给 release/acceptance.py。
# 不会启动服务、访问网络、创建凭据或写 evidence；A 统一布局请用 pytest 与 A 主入口验收。
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [Parameter(Mandatory = $true)][string]$Output,
    [ValidateSet("offline", "isolated")]
    [string]$AcceptanceMode = "offline",
    [string]$ReleaseZip = ""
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
$acceptance = Join-Path $repoRoot 'release\acceptance.py'
if (-not (Test-Path -LiteralPath $acceptance)) {
    [Console]::Error.WriteLine("缺少 release\acceptance.py：$acceptance（请用 -Root 指向 A 仓库根）")
    exit 2
}
if (-not [string]::IsNullOrWhiteSpace($ReleaseZip)) {
    [Console]::Error.WriteLine('旧 W5 -ReleaseZip 验收模式已退役：A 统一布局没有独立发布 zip 验收；本入口不会启动服务或伪造证据。请使用 pytest 与 A 主入口。')
    exit 2
}
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = '1'
$argv = @('-B', $acceptance, '--root', $repoRoot, '--output', $Output, '--acceptance-mode', $AcceptanceMode)
& $py @argv
exit $LASTEXITCODE
