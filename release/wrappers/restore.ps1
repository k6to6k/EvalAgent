param(
    [Parameter(Mandatory = $true)][string]$Backup,
    [Parameter(Mandatory = $true)][string]$Target
)
$ErrorActionPreference = "Stop"
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) { $py = "python" }
& $py -B (Join-Path $PSScriptRoot "release\control.py") restore --root $PSScriptRoot --backup $Backup --target $Target
exit $LASTEXITCODE
