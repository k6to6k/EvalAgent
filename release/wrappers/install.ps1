param([string]$Python = "python")
$ErrorActionPreference = "Stop"
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$root = $PSScriptRoot
$venvPython = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating clean virtual environment at $root\.venv"
    & $Python -m venv (Join-Path $root ".venv")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
Write-Host "Installing pinned runtime dependencies from requirements-release.txt"
& $venvPython -m pip install --disable-pip-version-check --no-cache-dir --no-input --progress-bar off --requirement (Join-Path $root "requirements-release.txt")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host "INSTALL_OK python=$venvPython"
