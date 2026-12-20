# 起服务 -> 打几个真实请求 -> 关掉。用来确认 HTTP 层没坏。
param([int]$Port = 8100)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$base = "http://127.0.0.1:$Port"

$env:PYTHONIOENCODING = 'utf-8'
$env:HF_HUB_OFFLINE = '1'
$env:TRANSFORMERS_OFFLINE = '1'

$proc = Start-Process -FilePath "$root\.venv\Scripts\python.exe" `
    -ArgumentList "$root\serve.py", "--port", $Port -PassThru -WindowStyle Hidden
try {
    $ok = $false
    for ($i = 0; $i -lt 120; $i++) {
        try { Invoke-RestMethod "$base/health" -TimeoutSec 2 | Out-Null; $ok = $true; break }
        catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $ok) { throw "服务在 60 秒内没有起来" }

    Write-Host ''
    Write-Host '== GET /health ==' -ForegroundColor Cyan
    Invoke-RestMethod "$base/health" | ConvertTo-Json -Depth 4

    Write-Host ''
    Write-Host '== GET /kb ==' -ForegroundColor Cyan
    (Invoke-RestMethod "$base/kb").kbs |
        Format-Table name, lang, n_docs, n_chunks, n_qa, embedding_dim -AutoSize

    Write-Host ''
    Write-Host '== POST /search (dense, 中文库) ==' -ForegroundColor Cyan
    $body = @{ kb = 'wiki_zh'; query = '长江有多长'; top_k = 3 } | ConvertTo-Json
    # 必须发 UTF-8 字节：Windows PowerShell 5.1 默认按 ANSI 发 body，中文会变乱码
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
    $r = Invoke-RestMethod "$base/search" -Method Post -Body $bytes `
        -ContentType 'application/json; charset=utf-8'
    $r.hits | Select-Object rank, chunk_id, score, title | Format-Table -AutoSize
    $head = $r.hits[0].text
    if ($head.Length -gt 90) { $head = $head.Substring(0, 90) }
    Write-Host "  首条片段：$head"

    Write-Host ''
    Write-Host '== POST /answer (extract) ==' -ForegroundColor Cyan
    $r2 = Invoke-RestMethod "$base/answer" -Method Post -Body $bytes `
        -ContentType 'application/json; charset=utf-8'
    $r2 | Select-Object kb, mode, abstained, latency_s, answer | Format-List

    Write-Host ''
    Write-Host '== POST /search (bm25, 同一库) ==' -ForegroundColor Cyan
    $q2 = '长江流经哪些省份'
    $body2 = @{ kb = 'wiki_zh'; query = $q2; top_k = 2; retriever = 'bm25' } | ConvertTo-Json
    $bytes2 = [System.Text.Encoding]::UTF8.GetBytes($body2)
    $r3 = Invoke-RestMethod "$base/search" -Method Post -Body $bytes2 `
        -ContentType 'application/json; charset=utf-8'
    $r3.hits | Select-Object rank, chunk_id, score, title | Format-Table -AutoSize

    Write-Host ''
    Write-Host '== GET /probe/v1/capability（契约层）==' -ForegroundColor Cyan
    $ph = @{ 'Authorization' = 'Bearer openkb-test-token'; 'X-Probe-Version' = '1.0.0' }
    $cap = Invoke-RestMethod "$base/probe/v1/capability" -Headers $ph
    "  ok=$($cap.ok) probes=$($cap.data.probes -join ',') modes=$($cap.data.modes -join ',') default_kb=$($cap.data.default_kb)"

    Write-Host ''
    Write-Host '== POST /probe/v1/retrieve ==' -ForegroundColor Cyan
    $body3 = @{ query = '长江有多长'; k = 2 } | ConvertTo-Json
    $b3 = [System.Text.Encoding]::UTF8.GetBytes($body3)
    $rr = Invoke-RestMethod "$base/probe/v1/retrieve" -Method Post -Body $b3 `
        -ContentType 'application/json; charset=utf-8' -Headers $ph
    $rr.data.chunks | Select-Object doc_id, score, @{n='head';e={
        if ($_.text.Length -gt 40) { $_.text.Substring(0, 40) } else { $_.text } }} | Format-Table -AutoSize

    Write-Host ''
    Write-Host '== POST /probe/v1/query ==' -ForegroundColor Cyan
    $body4 = @{ question = '长江有多长' } | ConvertTo-Json
    $b4 = [System.Text.Encoding]::UTF8.GetBytes($body4)
    $qa = Invoke-RestMethod "$base/probe/v1/query" -Method Post -Body $b4 `
        -ContentType 'application/json; charset=utf-8' -Headers $ph
    "  ok=$($qa.ok) refusal=$($qa.data.refusal) tokens_in=$($qa.data.tokens_in) latency_ms=$($qa.data.latency_ms)"
    "  answer=$($qa.data.answer)"
    "  citations=$($qa.data.citations.Count) 条"

    Write-Host 'HTTP 自检通过' -ForegroundColor Green
}
finally {
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
}
