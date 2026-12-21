# 安装 A 统一布局依赖与资产：
#   1) 在仓库根创建/复用 .venv，用 A 根 pyproject.toml 执行 pip install -e .（-WithServices 追加 [llama,sut]）；
#   2) 调用 A 根 scripts/integration/install_b_assets.py 安装/核验 17 项语料与模型资产。
# requirements-release.txt 仅作为 A 根 requirements.txt 的兼容入口（-r ../requirements.txt）。
[CmdletBinding()]
param(
    [string]$Root = "",
    [string]$Python = "",
    [string]$Venv = "",
    [string]$AssetsSource = "",
    [switch]$WithServices,
    [switch]$SkipAssets,
    [switch]$CheckAssetsOnly
)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
if (-not [string]::IsNullOrWhiteSpace($Root)) { $repoRoot = (Resolve-Path -LiteralPath $Root).Path }
if (-not (Test-Path -LiteralPath (Join-Path $repoRoot 'pyproject.toml'))) {
    [Console]::Error.WriteLine("缺少 A 根 pyproject.toml：$repoRoot（请用 -Root 指向 A 仓库根）")
    exit 2
}
$assetsScript = Join-Path $repoRoot 'scripts\integration\install_b_assets.py'
if (-not (Test-Path -LiteralPath $assetsScript)) {
    [Console]::Error.WriteLine("缺少 A 资产安装脚本：$assetsScript")
    exit 2
}
$basePython = ''
if (-not [string]::IsNullOrWhiteSpace($Python)) { $basePython = $Python }
elseif (-not [string]::IsNullOrWhiteSpace($env:PYTHON)) { $basePython = $env:PYTHON }
else { $basePython = 'python' }
if ([string]::IsNullOrWhiteSpace($Venv)) { $Venv = Join-Path $repoRoot '.venv' }
$venvPython = Join-Path $Venv 'Scripts\python.exe'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
$env:PYTHONUTF8 = '1'
if ($CheckAssetsOnly) {
    if ([string]::IsNullOrWhiteSpace($AssetsSource)) {
        [Console]::Error.WriteLine('-CheckAssetsOnly 需要 -AssetsSource <B adapters 目录>（按清单核验 17 项资产哈希）')
        exit 2
    }
    & $basePython -B $assetsScript --source $AssetsSource --check-only
    exit $LASTEXITCODE
}
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating clean virtual environment at $Venv"
    & $basePython -m venv $Venv
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
Write-Host "Installing A unified package from $repoRoot\pyproject.toml (editable)"
& $venvPython -m pip install --disable-pip-version-check --no-cache-dir --no-input --progress-bar off -e $repoRoot
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if ($WithServices) {
    Write-Host 'Installing A optional probe stack extras: [llama,sut]'
    & $venvPython -m pip install --disable-pip-version-check --no-cache-dir --no-input --progress-bar off -e "${repoRoot}[llama,sut]"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
if ($SkipAssets) {
    Write-Host 'ASSETS_SKIPPED: -SkipAssets 已指定（正式 profile 需自行保证 kb/ 与 models/ 资产齐备）。'
} elseif (-not [string]::IsNullOrWhiteSpace($AssetsSource)) {
    Write-Host "Installing A wiki assets from $AssetsSource via scripts/integration/install_b_assets.py --apply"
    & $venvPython -B $assetsScript --source $AssetsSource --apply
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    $requiredAssets = @(
        (Join-Path $repoRoot 'kb\wiki_zh\chunks.jsonl'),
        (Join-Path $repoRoot 'kb\wiki_zh\vectors.npy'),
        (Join-Path $repoRoot 'models\bge-base-zh-v1.5\config.json'),
        (Join-Path $repoRoot 'models\bge-base-zh-v1.5\pytorch_model.bin'),
        (Join-Path $repoRoot 'data\replay\adapter-20261208\eval\datasets\QA-D3\cases.jsonl')
    )
    $missing = @($requiredAssets | Where-Object { -not (Test-Path -LiteralPath $_) })
    if ($missing.Count -gt 0) {
        [Console]::Error.WriteLine(("ASSETS_MISSING: 请用 -AssetsSource <B adapters 目录> 重新运行 install.ps1 以调用 scripts/integration/install_b_assets.py --apply；或使用 -SkipAssets 仅安装依赖。缺失: " + ($missing -join '; ')))
        exit 3
    }
    Write-Host 'ASSETS_OK: 已检测到 kb/wiki_zh、models/bge-base-zh-v1.5 与 QA-D3 回放题集；如需重装请传 -AssetsSource。'
}
Write-Host "INSTALL_OK python=$venvPython root=$repoRoot"
