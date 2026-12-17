# 启动 OpenKB HTTP 服务（默认 127.0.0.1:8100，接口文档在 /docs）
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

$env:PYTHONIOENCODING = 'utf-8'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'

& "$root\.venv\Scripts\python.exe" "$root\serve.py" @args
