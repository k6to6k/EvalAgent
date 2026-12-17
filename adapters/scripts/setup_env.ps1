# 重建 .venv（当前已存在，仅换机器或环境损坏时需要）
# 依赖 torch 由系统 Python 提供，所以用 --system-site-packages。
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py   = 'C:\Python312\python.exe'

if (-not (Test-Path $py)) { throw "找不到 $py；请改成你的 Python 3.12 路径" }
if (Test-Path "$root\.venv") { Remove-Item "$root\.venv" -Recurse -Force }

& $py -m venv --system-site-packages "$root\.venv"
& "$root\.venv\Scripts\python.exe" -m pip install --no-input --disable-pip-version-check -r "$root\requirements.txt"

Write-Host "`n完成。自检：" -ForegroundColor Green
& "$root\.venv\Scripts\python.exe" "$root\scripts\smoke_test.py"
