param(
    [Parameter(Mandatory = $true)][string]$Output,
    [Parameter(Mandatory = $true)]
    [ValidateSet("isolated")]
    [string]$AcceptanceMode,
    [string]$ReleaseZip = ""
)
$ErrorActionPreference = "Stop"
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$root = $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $py)) {
    Write-Error "Run .\install.ps1 first (missing .venv\Scripts\python.exe)"
    exit 2
}
$argsList = @("-B", (Join-Path $root "release\acceptance.py"), "--root", $root, "--output", $Output, "--acceptance-mode", $AcceptanceMode)
if ($ReleaseZip) { $argsList += @("--release-zip", $ReleaseZip) }
& $py @argsList
exit $LASTEXITCODE
