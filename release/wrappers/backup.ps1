param(
    [string]$Runtime = "",
    [Parameter(Mandatory = $true)][string]$Output
)
$ErrorActionPreference = "Stop"
if (-not $Runtime) { $Runtime = Join-Path $PSScriptRoot "runtime" }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) { $py = "python" }
& $py -B (Join-Path $PSScriptRoot "release\control.py") backup --root $PSScriptRoot --runtime $Runtime --output $Output
exit $LASTEXITCODE
