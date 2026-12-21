# 【已脱敏】原件含明文令牌（探针 / 指标两个服务令牌），发布副本已改为占位符。
# 【已脱敏】运行前请先设置 $env:OPENKB_EVALAGENT_PROBE_TOKEN 与 $env:OPENKB_EVALAGENT_METRIC_TOKEN。
# 【已脱敏】除上述令牌外，脚本逻辑与原件逐字一致。
# wiki_zh 五阶段真实联调（Windows 版）：真实模型 + 真实 Probe + 真实 Dataset + 真实 Metric
#
# 与同目录 run_live.sh 语义等价，差异只在"平台适配"，逐条如下：
#   1. python3 -> 由 $env:PYTHON 指定，未设置时回退 PATH 上的 python（Windows 无 python3 命令）
#   2. 题库路径与 run_live.sh **完全一致**，均为 data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl
#      （2026-12-15 更正：本文件此前写作 data/replay/eval/...，该路径在包内与源包内均不存在，已修复）
#   3. set -euo pipefail -> $ErrorActionPreference='Stop' + 显式 $LASTEXITCODE 检查
#   4. 环境变量由 export 改为 $env: 赋值，并显式补齐两个令牌（原脚本用 :- 默认值）
#   5. 新增 results / results/evidence/wiki / results/logs 目录自举（原脚本假设已存在）
#   6. 新增 --trigger-level T2 显式化（原脚本也传 T2，这里保持默认但可被 -TriggerLevel 覆盖）
#
# 前置：8120 探针、8782 指标、8790 目录三个服务已启动。
#
# 解释器选择（2026-12-15 修订，去掉硬编码绝对路径）：
#   优先取环境变量 $env:PYTHON；未设置时用 PATH 上的 python。
#   例：$env:PYTHON = 'C:\path\to\env311\python.exe'; .\run_live_win.ps1
#
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File data/wiki_e2e/run_live_win.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File data/wiki_e2e/run_live_win.ps1 -RunId RUN-WIKI-LIVE-010 -TriggerLevel T2

[CmdletBinding()]
param(
    [string]$RunId = 'RUN-WIKI-LIVE-009',
    [string]$TriggerLevel = 'T2'
)

$ErrorActionPreference = 'Stop'

# --- 0. 定位仓库根（本脚本位于 data/wiki_e2e/，根在其上两级） -----------------
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = (Resolve-Path (Join-Path $Here '..\..')).Path
Set-Location $Root

# --- 1. 解释器定位（优先 $env:PYTHON，回退 PATH 上的 python） ------------------
# 2026-12-15 修订：原为硬编码 'D:\kwn\Software\miniconda\envs\env311\python.exe'，
# 该绝对路径在交付方以外的机器上必然不存在，会导致脚本在第一步即 exit 90。
# 现改为：$env:PYTHON 优先；为空则用 PATH 上的 python；两者都不可用时才报错。
$Py = $env:PYTHON
if ([string]::IsNullOrWhiteSpace($Py)) {
    $Py = 'python'
}
$Cmd = Get-Command $Py -ErrorAction SilentlyContinue
if (-not $Cmd) {
    Write-Error ("找不到 Python 解释器：'{0}'。请先设置 `$env:PYTHON='<python.exe 的完整路径>'，或把所需的 python 加入 PATH。" -f $Py)
    exit 90
}
$Py = $Cmd.Source
$Ver = & $Py -c "import sys;print(sys.executable);print(sys.version)"
Write-Output '=== INTERPRETER ==='
$Ver | ForEach-Object { Write-Output $_ }

# --- 2. 环境变量（与原脚本一一对应） -----------------------------------------
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = Join-Path $Root 'src'
# 仅补齐尚未设置的环境变量；真实值从当前环境或 .env 读取，不再写入非空占位符
# （占位符会因 env_loader 的 override=False 压过 .env 中的真实令牌）。
$envFile = Join-Path $Root '.env'
if (Test-Path $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile -Encoding UTF8) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $name = $Matches[1]
            $value = $Matches[2].Trim().Trim('"').Trim("'")
            if (-not [Environment]::GetEnvironmentVariable($name) -and $value) {
                [Environment]::SetEnvironmentVariable($name, $value, 'Process')
            }
        }
    }
}
foreach ($name in @('OPENKB_EVALAGENT_PROBE_TOKEN', 'OPENKB_EVALAGENT_METRIC_TOKEN')) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name))) {
        Write-Error "缺少 $name。请在 .env 或环境变量中配置真实令牌；脚本不会用占位符冒充凭据。"
        exit 92
    }
}

# --- 3. 输出目录自举（原 run_live.sh 缺少这一步，是阻断点 #3） ----------------
foreach ($d in @('results', 'results\evidence\wiki', 'results\logs')) {
    if (-not (Test-Path $d)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
}

# --- 4. 五阶段主流程 ---------------------------------------------------------
# 题库路径（2026-12-15 修订）：与 run_live.sh 第 19 行保持一致。
#   原路径 data/replay/eval/datasets/QA-D3/cases.jsonl   <- 在包内与源包内均不存在（阻断点）
#   现路径 data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl   <- 实测存在
#   实测：11,928 B；sha256 = 9f255200622a7c2b3e0727e578008a5e28cafcdd88ebc16508012e53743c7fee
#   等价副本：03_运行与演示/演示数据/QA-D3.cases.jsonl（逐字节相同，同 sha256）
$Questions = 'data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl'
if (-not (Test-Path $Questions)) {
    Write-Error "找不到回放题库：$Questions。请按安装说明从 B 资产补齐 data/replay 回放数据。"
    exit 91
}
$ExpectedQuestionsSha256 = '9f255200622a7c2b3e0727e578008a5e28cafcdd88ebc16508012e53743c7fee'
$ActualQuestionsSha256 = (Get-FileHash -LiteralPath $Questions -Algorithm SHA256).Hash.ToLowerInvariant()
if ($ActualQuestionsSha256 -ne $ExpectedQuestionsSha256) {
    Write-Error "回放题库摘要不符：$Questions 必须为 RUN-20261215 绑定的 9f2552… 版本，不能用其他 QA-D3 文件改名顶替。"
    exit 91
}
$ResultJson = "results/$RunId.json"

Write-Output '=== COMMAND ==='
Write-Output ("{0} -m openkb_eval demo --config data/wiki_e2e/agent.wiki.yaml " +
    "--rules data/wiki_e2e/wiki_multi_hop_rules.yaml --run-id {1} " +
    "--trigger-level {2} --replay-run data/wiki_e2e/RUN-20261215-WIKI-E2E.json " +
    "--replay-questions {3} --replay-metric recall_multi_hop --result-json {4}") -f `
    $Py, $RunId, $TriggerLevel, $Questions, $ResultJson

& $Py -m openkb_eval demo `
    --config data/wiki_e2e/agent.wiki.yaml `
    --rules data/wiki_e2e/wiki_multi_hop_rules.yaml `
    --run-id $RunId `
    --trigger-level $TriggerLevel `
    --replay-run data/wiki_e2e/RUN-20261215-WIKI-E2E.json `
    --replay-questions $Questions `
    --replay-metric recall_multi_hop `
    --result-json $ResultJson

$Code = $LASTEXITCODE
Write-Output "=== EXIT CODE: $Code ==="
exit $Code
