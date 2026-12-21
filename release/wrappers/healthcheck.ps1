param([string]$Runtime = "")
$ErrorActionPreference = "Stop"
if (-not $Runtime) { $Runtime = Join-Path $PSScriptRoot "runtime" }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) { $py = "python" }
& $py -B (Join-Path $PSScriptRoot "release\control.py") health --root $PSScriptRoot --runtime $Runtime
exit $LASTEXITCODE
