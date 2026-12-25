# OpenKB-Eval EvalAgent · 一键启动链路 B 的三个服务（自包含，全部来自 0-EvalAgent）
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_services.ps1
#
# 起三个进程（后台 Start-Process）：
#   ① 探针 8120   openkb_llama（LlamaIndex 边车）  语料 kb/wiki_zh + 模型 models/bge-base-zh-v1.5
#   ② 指标 8782   feat__metrics-probes/tools/management_service.py（vended 子包，自带 src）
#   ③ 目录 8790   data/wiki_e2e/catalog_service.py
#
# 前置：已 pip install -e . 与 pip install -e ".[llama,sut]"（见本地安装启动说明 §1）；
#       0-EvalAgent/.env 有 OPENKB_EVALAGENT_PROBE_TOKEN；config.yaml 的 probe.token 与之相同。
# 起来后跑批：见本地安装启动说明 §3.3（run_live_win.ps1 或 agent_cli demo）。
#
# 可选参数：
#   -ProbePort 8120 / -MetricPort 8782 / -CatalogPort 8790

[CmdletBinding()]
param(
    [int]$ProbePort = 8120,
    [int]$MetricPort = 8782,
    [int]$CatalogPort = 8790
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = $env:PYTHON
if ([string]::IsNullOrWhiteSpace($py)) { $py = 'python' }

# .env 里的探针令牌（WIKI_PROBE_TOKEN 给指标服务连探针用）
$probeToken = $env:OPENKB_EVALAGENT_PROBE_TOKEN
if ([string]::IsNullOrWhiteSpace($probeToken)) {
    $envFile = Join-Path $root '.env'
    if (Test-Path $envFile) {
        $line = Get-Content $envFile -Encoding UTF8 |
            Where-Object { $_ -match '^\s*OPENKB_EVALAGENT_PROBE_TOKEN\s*=' } | Select-Object -First 1
        if ($line) { $probeToken = ($line -split '=', 2)[1].Trim() }
    }
}
if ([string]::IsNullOrWhiteSpace($probeToken)) {
    throw '缺少 OPENKB_EVALAGENT_PROBE_TOKEN（.env 或环境变量）；请先配置。'
}

$results = Join-Path $root 'results'
New-Item -ItemType Directory -Force -Path $results | Out-Null
$metricDir = Join-Path $root 'feat__metrics-probes'
if (-not (Test-Path $metricDir)) {
    throw "缺少指标服务子包：$metricDir（本轮已 vendor 自 0-before）"
}
$requiredAssets = @(
    (Join-Path $root 'kb\wiki_zh\chunks.jsonl'),
    (Join-Path $root 'kb\wiki_zh\vectors.npy'),
    (Join-Path $root 'models\bge-base-zh-v1.5\pytorch_model.bin'),
    (Join-Path $root 'data\replay\adapter-20261208\eval\datasets\QA-D3\cases.jsonl')
)
foreach ($asset in $requiredAssets) {
    if (-not (Test-Path -LiteralPath $asset)) {
        throw "缺少运行资产：$asset 。请先按 docs/智能体组交付文档/B侧整合实施说明_20261221.md 运行 scripts/integration/install_b_assets.py 并核对清单。"
    }
}
# 探针与 Web 执行器读写同一份检索配置；显式固定绝对路径，避免 site-packages/cwd 分叉。
$env:OPENKB_RETRIEVAL_CONFIG = Join-Path $root 'results\wiki_retrieval_config.json'

Write-Host "[start_services] ① 探针 $ProbePort ..."
$env:PYTHONPATH = $root
Start-Process -FilePath $py -WindowStyle Hidden `
    -ArgumentList '-u', '-m', 'openkb_llama', '--corpus', 'kb/wiki_zh', '--name', 'wiki_zh', '--port', "$ProbePort" `
    -WorkingDirectory $root `
    -RedirectStandardOutput (Join-Path $results '_probe_service.out.log') `
    -RedirectStandardError (Join-Path $results '_probe_service.err.log') | Out-Null

Write-Host "[start_services] ② 指标 $MetricPort ..."
$env:PYTHONPATH = (Join-Path $metricDir 'src')
$env:WIKI_PROBE_TOKEN = $probeToken
$env:WIKI_PROBE_BASE_URL = "http://127.0.0.1:$ProbePort"
$env:WIKI_PROBE_KB = 'wiki_zh'
Start-Process -FilePath $py -WindowStyle Hidden `
    -ArgumentList '-u', 'tools/management_service.py',
        '--accounts', '../data/wiki_e2e/accounts.json',
        '--resources', '../data/wiki_e2e/resources.json',
        '--store', 'metric_secure.sqlite3', '--port', "$MetricPort",
        '--shared', '../data/wiki_e2e/shared_v13.sqlite3' `
    -WorkingDirectory $metricDir `
    -RedirectStandardOutput (Join-Path $results '_metric_service.out.log') `
    -RedirectStandardError (Join-Path $results '_metric_service.err.log') | Out-Null

Write-Host "[start_services] ③ 目录 $CatalogPort ..."
$env:PYTHONPATH = $root
Start-Process -FilePath $py -WindowStyle Hidden `
    -ArgumentList 'data/wiki_e2e/catalog_service.py', '--port', "$CatalogPort" `
    -WorkingDirectory $root `
    -RedirectStandardOutput (Join-Path $results '_catalog_service.out.log') `
    -RedirectStandardError (Join-Path $results '_catalog_service.err.log') | Out-Null

Start-Sleep -Seconds 3
foreach ($p in $ProbePort, $MetricPort, $CatalogPort) {
    $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    if ($c) { Write-Host "[start_services] port $p 监听 pid $($c.OwningProcess)" }
    else { Write-Host "[start_services] port $p 尚未监听（探针冷启动建索引需数十秒，见 results/_probe_service.err.log）" }
}
Write-Host "[start_services] 日志：results/_probe_service.*.log / _metric_service.*.log / _catalog_service.*.log"
