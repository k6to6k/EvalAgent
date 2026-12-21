param(
    [string]$Runtime = "",
    [int]$ProbePort = 0,
    [int]$FormalPort = 0,
    [ValidateSet("", "formal", "isolated")]
    [string]$AcceptanceMode = "",
    [switch]$Fresh
)
$ErrorActionPreference = "Stop"
if (-not $Runtime) { $Runtime = Join-Path $PSScriptRoot "runtime" }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) { $py = "python" }
$argsList = @("-B", (Join-Path $PSScriptRoot "release\control.py"), "init", "--root", $PSScriptRoot, "--runtime", $Runtime)
if ($ProbePort -gt 0) { $argsList += @("--probe-port", "$ProbePort") }
if ($FormalPort -gt 0) { $argsList += @("--formal-port", "$FormalPort") }
if ($AcceptanceMode) { $argsList += @("--acceptance-mode", $AcceptanceMode) }
if ($Fresh) { $argsList += "--fresh" }
& $py @argsList
exit $LASTEXITCODE
