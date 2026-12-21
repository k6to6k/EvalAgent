param(
    [string]$Runtime = "",
    [switch]$Force
)
$ErrorActionPreference = "Stop"
if (-not $Runtime) { $Runtime = Join-Path $PSScriptRoot "runtime" }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) { $py = "python" }
$argsList = @("-B", (Join-Path $PSScriptRoot "release\control.py"), "init-accounts", "--root", $PSScriptRoot, "--runtime", $Runtime)
if ($Force) { $argsList += "--force" }
& $py @argsList
exit $LASTEXITCODE
