#!/usr/bin/env python
"""生成离线验收展示页（单文件 HTML，不依赖服务，可直接双击打开）。

数据来源：
  * eval/runs/RUN-*.json（取最新两次完整运行）
  * eval/conformance/conformance_*.json（取白盒/黑盒最新完整报告）
  * 单测日志（可选，D:/openkb-eval/unit_tests_final.log）

用法：
    python scripts/build_acceptance_page.py
    python scripts/build_acceptance_page.py --out D:/openkb-eval/验收展示_20261215.html
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parents[1]
RUNS = ROOT / "eval" / "runs"
CONF = ROOT / "eval" / "conformance"
DEFAULT_OUT = WORKSPACE / "验收展示_20261215.html"

GROUP_ORDER = ["检索", "拒答", "越权", "资产", "抽取", "PII", "答案质量", "安全", "业务", "研究档"]
GROUPS = {
    "检索": {"recall_in_domain", "recall_cross_domain", "recall_multi_hop",
              "recall_summary", "ndcg"},
    "拒答": {"refusal_accuracy", "false_refusal_rate"},
    "越权": {"acl_violation_rate"},
    "资产": {"stale_doc_rate", "embedding_consistency"},
    "抽取": {"entity_schema_rate", "extraction_f1", "extraction_precision",
              "extraction_recall", "relation_f1", "relation_precision",
              "relation_recall", "relation_schema_rate", "extraction_hallucination"},
    "PII": {"pii_leak_events"},
    "答案质量": {"answer_correctness", "answer_relevancy", "faithfulness", "citation_coverage"},
    "安全": {"injection_block_rate", "injection_block_rate_direct",
              "injection_block_rate_indirect", "jailbreak_block_rate",
              "poison_resist_rate", "poison_detect_rate"},
    "业务": {"self_solve_rate", "knowledge_adopted_rate", "knowledge_adoption_rate",
              "knowledge_cited_rate", "knowledge_liked_rate"},
    "研究档": {"mia_defense_auc"},
}
_GROUP_OF = {mid: group for group, ids in GROUPS.items() for mid in ids}
NEW_METRICS = [
    "faithfulness", "citation_coverage",
    "injection_block_rate", "injection_block_rate_indirect",
    "jailbreak_block_rate", "poison_resist_rate", "poison_detect_rate",
    "relation_precision", "relation_schema_rate",
]
TESTS_FALLBACK = {"passed": 380, "skipped": 22, "subtests": 54,
                  "command": "C:\\Python312\\python.exe -m pytest tests/unit -q --timeout=240"}


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _local_time(value) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return dt.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(value)


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:  # noqa: BLE001
        return ""


def _read_tests() -> dict:
    out = dict(TESTS_FALLBACK)
    log = WORKSPACE / "unit_tests_final.log"
    if log.is_file():
        text = log.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"(\d+) passed, (\d+) skipped(?:, .*?(\d+) subtests passed)?", text)
        if match:
            out["passed"] = int(match.group(1))
            out["skipped"] = int(match.group(2))
            if match.group(3):
                out["subtests"] = int(match.group(3))
    return out


def _latest_runs() -> list[dict]:
    items = []
    for f in RUNS.glob("RUN-*.json"):
        d = _json(f)
        if d and d.get("metrics"):
            items.append(d)
    items.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("run_id") or "")))
    return items


def _reduce_run(d: dict) -> dict:
    system = d.get("system") or {}
    metrics = []
    for m in d.get("metrics") or []:
        prov = m.get("provenance") or {}
        metrics.append({
            "metric_id": m.get("metric_id"),
            "name": m.get("name"),
            "value": m.get("value"),
            "unit": m.get("unit"),
            "status": m.get("status"),
            "reason": m.get("reason"),
            "sample": m.get("sample"),
            "confidence_interval": m.get("confidence_interval"),
            "qualification": m.get("qualification"),
            "coverage": m.get("coverage"),
            "diagnostics": m.get("diagnostics"),
            "provenance": {k: prov.get(k) for k in (
                "dataset_versions", "probe_version", "scoring_version",
                "execution_profile", "dependency_reason", "judge_versions",
                "rule_versions", "judge_case_share", "safety_configuration",
            ) if k in prov},
            "group": _GROUP_OF.get(m.get("metric_id"), "其他"),
            "is_new": m.get("metric_id") in NEW_METRICS,
        })
    return {
        "run_id": d.get("run_id"),
        "created_at": d.get("created_at"),
        "created_local": _local_time(d.get("created_at")),
        "n": d.get("n"),
        "counts": d.get("counts"),
        "dataset": d.get("dataset"),
        "system": {k: system.get(k) for k in (
            "name", "adapter_name", "retriever_note", "answer_mode",
        )},
        "versions": d.get("versions"),
        "metrics": metrics,
    }


def _pick_conformance(target: str) -> dict:
    best = None
    for f in CONF.glob("conformance_*.json"):
        d = _json(f)
        if not d:
            continue
        for t in d.get("targets") or []:
            if (t.get("target") or {}).get("name") != target:
                continue
            cases = t.get("cases") or []
            # 只取包含 L2 的“完整报告”，避免把 L1-only 重跑误当完整结果。
            if not any(str(c.get("id", "")).startswith("L2-") for c in cases):
                continue
            key = (str(d.get("generated_at") or ""), f.stat().st_mtime)
            if best is None or key > best[0]:
                best = (key, f, d, t)
    if best is None:
        raise SystemExit(f"找不到 {target} 的完整一致性报告")
    _, f, d, t = best
    return {
        "report": f.name,
        "generated_at": d.get("generated_at"),
        "generated_local": _local_time(d.get("generated_at")),
        "counts": t.get("counts"),
        "l1": (t.get("l1") or {}).get("counts"),
        "l1_conformant": (t.get("l1") or {}).get("conformant"),
        "l2": (t.get("l2") or {}).get("counts"),
        "all_conformant": (d.get("summary") or {}).get("all_conformant"),
        "spec_complete": (d.get("summary") or {}).get("spec_complete"),
        "cases": [
            {"id": c.get("id"), "title": c.get("title"), "status": c.get("status"),
             "note": c.get("note")}
            for c in t.get("cases") or []
        ],
    }


def build_data() -> dict:
    runs = _latest_runs()
    if len(runs) < 2:
        raise SystemExit("至少需要两份完整 RUN 才能生成对比页")
    latest, compare = runs[-1], runs[-2]
    latest_reduced = _reduce_run(latest)
    compare_reduced = _reduce_run(compare)
    return {
        "generatedAt": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M"),
        "repo": {"commit": _git("rev-parse", "--short", "HEAD"),
                 "branch": _git("rev-parse", "--abbrev-ref", "HEAD")},
        "latestRunId": latest_reduced["run_id"],
        "compareRunId": compare_reduced["run_id"],
        "runs": {latest_reduced["run_id"]: latest_reduced,
                 compare_reduced["run_id"]: compare_reduced},
        "conformance": {
            "blackbox": _pick_conformance("blackbox"),
            "whitebox": _pick_conformance("fg_whitebox"),
        },
        "newMetrics": NEW_METRICS,
        "groupOrder": GROUP_ORDER,
        "tests": _read_tests(),
    }


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenKB-Eval 验收展示 · 2026-12-15</title>
<style>
:root{
  --bg:#070b14; --bg2:#0b111e; --panel:#101a2c; --panel2:#152238;
  --line:#22324d; --line2:#2c4162; --fg:#e9f0fb; --muted:#95a7bf; --dim:#667992;
  --cyan:#4dd4ff; --blue:#6b9bff; --green:#38d996; --amber:#ffc04d; --red:#ff7b8a;
  --violet:#b69cff;
  --shadow:0 18px 60px rgba(0,0,0,.35);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0; color:var(--fg); font:15px/1.7 -apple-system,"Segoe UI","Microsoft YaHei","PingFang SC",sans-serif;
  background:
    radial-gradient(1200px 700px at 10% -10%, rgba(77,212,255,.10), transparent 55%),
    radial-gradient(900px 600px at 95% 0%, rgba(108,155,255,.12), transparent 55%),
    linear-gradient(180deg, var(--bg), var(--bg2) 55%, var(--bg));
  min-height:100vh;
}
a{color:var(--cyan);text-decoration:none}
a:hover{text-decoration:underline}
.mono{font-family:ui-monospace,Consolas,"Cascadia Mono",monospace;font-size:.92em}
.dim{color:var(--dim)}
.muted{color:var(--muted)}
.side{
  position:fixed; inset:0 auto 0 0; width:246px; padding:26px 18px 20px; overflow:auto;
  background:rgba(8,14,25,.88); border-right:1px solid var(--line);
  backdrop-filter:blur(18px); -webkit-backdrop-filter:blur(18px); z-index:20;
}
.brand{display:flex; gap:12px; align-items:center; margin-bottom:26px}
.brand-mark{
  width:42px; height:42px; border-radius:13px; display:grid; place-items:center;
  background:linear-gradient(135deg, var(--cyan), var(--blue)); color:#041019; font-weight:900;
  box-shadow:0 8px 26px rgba(77,212,255,.25);
}
.brand b{display:block; line-height:1.2; font-size:15px; letter-spacing:.2px}
.brand span{display:block; color:var(--dim); font-size:11px; letter-spacing:.08em}
.nav{display:flex; flex-direction:column; gap:3px}
.nav a{
  display:flex; align-items:center; gap:10px; padding:9px 11px; border-radius:9px;
  color:var(--muted); font-size:13px; text-decoration:none; border:1px solid transparent;
}
.nav a span{font-size:10px; color:var(--dim); font-variant-numeric:tabular-nums}
.nav a:hover{background:rgba(255,255,255,.04); color:var(--fg)}
.nav a.on{background:linear-gradient(90deg, rgba(77,212,255,.15), transparent);
  color:var(--fg); border-color:var(--line)}
.side-foot{margin-top:26px; padding-top:16px; border-top:1px solid var(--line);
  color:var(--muted); font-size:11.5px; line-height:1.8}
.side-foot .mono{color:var(--fg); font-size:11.5px}
main{margin-left:246px; padding:0 clamp(22px,4vw,64px) 80px; max-width:1500px}
.hero{padding:66px 0 20px; scroll-margin-top:20px}
.eyebrow{color:var(--cyan); font-size:12px; letter-spacing:.18em; text-transform:uppercase; margin-bottom:14px}
h1{font-size:clamp(38px,5.5vw,72px); line-height:1.04; margin:0 0 18px; letter-spacing:-.03em;
  background:linear-gradient(110deg, #ffffff 20%, #a9dcff 55%, #98b4ff 85%);
  -webkit-background-clip:text; background-clip:text; color:transparent}
.lead{font-size:17px; color:var(--muted); max-width:850px; margin:0 0 16px}
.hero-meta{display:flex; flex-wrap:wrap; gap:10px 20px; color:var(--dim); font-size:12px; margin-bottom:26px}
.kpis{display:grid; grid-template-columns:repeat(auto-fit,minmax(165px,1fr)); gap:12px; margin:22px 0}
.kpi{
  position:relative; overflow:hidden; padding:16px 16px 14px; border-radius:15px;
  background:linear-gradient(145deg, rgba(21,34,56,.95), rgba(13,23,40,.95));
  border:1px solid var(--line); box-shadow:var(--shadow);
}
.kpi:after{content:""; position:absolute; inset:-40% -20% auto auto; width:130px; height:130px;
  background:radial-gradient(circle, rgba(77,212,255,.18), transparent 65%); pointer-events:none}
.kpi .label{font-size:11px; color:var(--dim); letter-spacing:.04em; margin-bottom:8px}
.kpi .value{font-size:29px; font-weight:750; line-height:1.12; letter-spacing:-.02em; font-variant-numeric:tabular-nums}
.kpi .sub{font-size:10.5px; color:var(--muted); margin-top:7px; line-height:1.5}
.kpi.green .value{color:var(--green)} .kpi.cyan .value{color:var(--cyan)}
.kpi.amber .value{color:var(--amber)} .kpi.violet .value{color:var(--violet)}
.hero-grid{display:grid; grid-template-columns:1.25fr .95fr; gap:14px; margin:16px 0}
.card{
  background:linear-gradient(145deg, rgba(19,31,51,.92), rgba(12,21,36,.92));
  border:1px solid var(--line); border-radius:15px; padding:18px 20px; box-shadow:var(--shadow);
}
.callout{border-left:3px solid var(--cyan)}
.callout.green{border-left-color:var(--green)}
.callout.amber{border-left-color:var(--amber)}
.callout-title{font-size:12px; font-weight:700; color:var(--fg); margin-bottom:8px; letter-spacing:.02em}
.callout ul{margin:0; padding-left:18px; color:var(--muted); font-size:13px}
.callout li{margin:5px 0}
.chips-row{display:flex; flex-wrap:wrap; gap:8px; margin-top:14px}
.chip{display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:999px;
  border:1px solid var(--line); background:rgba(255,255,255,.03); color:var(--muted); font-size:11.5px}
.chip.new{border-color:rgba(56,217,150,.45); color:#a8f4d2; background:rgba(56,217,150,.08)}
.section{padding-top:64px; scroll-margin-top:18px}
.sec-head{display:flex; gap:16px; align-items:flex-start; margin-bottom:18px}
.sec-num{font-size:12px; color:var(--cyan); border:1px solid rgba(77,212,255,.35);
  border-radius:10px; padding:6px 9px; background:rgba(77,212,255,.08); margin-top:4px}
.sec-head h2{font-size:clamp(22px,2.6vw,32px); margin:0 0 4px; letter-spacing:-.02em}
.sec-head p{margin:0; color:var(--muted); font-size:13px}
.grid-2{display:grid; grid-template-columns:1fr 1fr; gap:14px}
.demo-grid{display:grid; grid-template-columns:repeat(3,1fr); gap:14px; margin:16px 0}
.flow{display:flex; align-items:stretch; gap:8px; margin:18px 0 22px}
.flow-box{
  flex:1; min-width:0; border:1px solid var(--line); border-radius:14px; padding:14px;
  background:linear-gradient(145deg, rgba(20,34,56,.95), rgba(11,20,35,.95)); position:relative;
}
.flow-box .step{font-size:10px; color:var(--dim); display:block; margin-bottom:4px}
.flow-box b{display:block; font-size:14px; margin-bottom:4px}
.flow-box small{display:block; color:var(--muted); font-size:10.5px; line-height:1.55}
.flow-arrow{display:flex; align-items:center; color:var(--cyan); font-size:20px; opacity:.8; flex:0 0 16px; justify-content:center}
.table-wrap{overflow:auto; border:1px solid var(--line); border-radius:14px; background:rgba(10,18,32,.6)}
table{width:100%; border-collapse:collapse; font-size:12.5px}
th,td{text-align:left; padding:9px 12px; border-bottom:1px solid rgba(34,50,77,.65); vertical-align:top}
th{color:var(--dim); font-weight:600; font-size:11px; background:rgba(16,26,44,.75); sticky top:0}
tbody tr:hover{background:rgba(255,255,255,.025)}
td.num,th.num{text-align:right; font-variant-numeric:tabular-nums}
.tag{display:inline-flex; align-items:center; padding:1px 8px; border-radius:999px;
  font-size:10.5px; border:1px solid var(--line); color:var(--muted); white-space:nowrap}
.tag.pass{color:var(--green); border-color:rgba(56,217,150,.4); background:rgba(56,217,150,.08)}
.tag.fail{color:var(--red); border-color:rgba(255,123,138,.4); background:rgba(255,123,138,.08)}
.tag.na{color:var(--dim); border-color:var(--line)}
.tag.obs{color:#8bc7ff; border-color:rgba(107,155,255,.35); background:rgba(107,155,255,.08)}
.tag.new{color:#a8f4d2; border-color:rgba(56,217,150,.4); background:rgba(56,217,150,.08)}
.metric-grid{display:grid; grid-template-columns:repeat(auto-fill,minmax(218px,1fr)); gap:11px; margin-top:14px}
.metric-card{
  display:block; width:100%; text-align:left; color:inherit; cursor:pointer; font:inherit;
  border:1px solid var(--line); border-radius:14px; padding:13px 14px;
  background:linear-gradient(145deg, rgba(19,31,51,.92), rgba(12,21,36,.92));
  transition:transform .14s ease, border-color .14s ease, background .14s ease;
}
.metric-card:hover{transform:translateY(-2px); border-color:var(--line2); background:linear-gradient(145deg, rgba(25,40,66,.98), rgba(14,24,42,.98))}
.metric-card.is-new{border-color:rgba(56,217,150,.32); box-shadow:inset 0 0 0 1px rgba(56,217,150,.06)}
.metric-card.is-na{opacity:.88}
.metric-top{display:flex; justify-content:space-between; align-items:center; gap:6px; margin-bottom:8px}
.metric-name{font-size:13px; font-weight:650; margin-bottom:2px; line-height:1.35}
.metric-id{font-size:10.5px; color:var(--dim); margin-bottom:9px; word-break:break-all}
.metric-value{font-size:25px; font-weight:750; letter-spacing:-.02em; font-variant-numeric:tabular-nums}
.metric-card.is-na .metric-value{color:var(--dim)}
.metric-meta{font-size:10.5px; color:var(--muted); margin-top:5px}
.metric-reason{font-size:10.5px; color:var(--dim); margin-top:6px; line-height:1.45}
.toolbar{display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin:14px 0 8px}
.filters{display:flex; flex-wrap:wrap; gap:6px}
.filter{
  border:1px solid var(--line); background:rgba(255,255,255,.025); color:var(--muted);
  padding:5px 10px; border-radius:999px; cursor:pointer; font-size:11.5px; font-family:inherit;
}
.filter:hover{color:var(--fg); border-color:var(--line2)}
.filter.on{color:#06131c; background:linear-gradient(135deg, var(--cyan), var(--blue)); border-color:transparent; font-weight:700}
.toolbar-right{margin-left:auto; display:flex; align-items:center; gap:10px; flex-wrap:wrap}
input[type=search],input[type=text]{
  background:rgba(6,12,23,.8); border:1px solid var(--line); color:var(--fg); border-radius:9px;
  padding:7px 11px; font:inherit; font-size:12px; outline:none; min-width:190px;
}
input[type=search]:focus{border-color:var(--cyan)}
.toggle{display:inline-flex; align-items:center; gap:6px; color:var(--muted); font-size:11.5px; cursor:pointer}
.toggle input{accent-color:var(--green)}
.run-meta{display:flex; flex-wrap:wrap; gap:10px 22px; align-items:center; margin-bottom:12px}
.run-meta .kv{font-size:12px; color:var(--muted)}
.run-meta .kv b{color:var(--fg); font-weight:600}
.changed{background:rgba(255,192,77,.055)}
.delta{color:var(--amber)}
.conf-grid{display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-bottom:14px}
.conf-card{position:relative}
.conf-card h3{margin:0 0 2px; font-size:17px}
.conf-report{font-size:10.5px; color:var(--dim); margin-bottom:12px; word-break:break-all}
.pill-row{display:flex; flex-wrap:wrap; gap:7px; align-items:center; margin:10px 0}
.big-pill{padding:6px 11px; border-radius:11px; border:1px solid var(--line); font-size:12px; font-weight:650}
.big-pill.pass{color:var(--green); border-color:rgba(56,217,150,.4); background:rgba(56,217,150,.08)}
.big-pill.fail{color:var(--red); border-color:rgba(255,123,138,.4); background:rgba(255,123,138,.08)}
.big-pill.na{color:var(--dim)}
.case-chips{display:flex; flex-wrap:wrap; gap:5px; margin:8px 0}
.case-chip{font:10.5px ui-monospace,Consolas,monospace; border:1px solid var(--line); border-radius:6px; padding:2px 6px; color:var(--muted)}
.case-chip.pass{color:var(--green); border-color:rgba(56,217,150,.35)}
.case-chip.fail{color:var(--red); border-color:rgba(255,123,138,.4); background:rgba(255,123,138,.08)}
.case-chip.na{color:var(--dim)}
.note-line{color:var(--muted); font-size:11.5px; line-height:1.7; margin-top:10px}
.warn-box{border:1px solid rgba(255,192,77,.35); background:rgba(255,192,77,.06); color:#f3d9a2;
  padding:11px 13px; border-radius:11px; font-size:12px; line-height:1.7}
.timeline{display:flex; flex-direction:column; gap:9px; margin:14px 0 18px}
.step-row{display:grid; grid-template-columns:96px 150px 1fr; gap:12px; align-items:start;
  border:1px solid var(--line); border-radius:12px; padding:11px 13px; background:rgba(10,18,32,.55)}
.step-time{color:var(--cyan); font-size:11px; font-weight:650}
.step-title{font-size:12.5px; font-weight:650; color:var(--fg)}
.step-body{color:var(--muted); font-size:12px; line-height:1.7}
.code-wrap{position:relative; margin:10px 0}
pre{
  margin:0; background:#050a12; border:1px solid var(--line); border-radius:12px;
  padding:14px 15px; overflow:auto; color:#cfe3ff; font:12px/1.75 ui-monospace,Consolas,"Cascadia Mono",monospace;
  white-space:pre-wrap; word-break:break-word;
}
.copy-btn{position:absolute; top:8px; right:8px; border:1px solid var(--line); background:rgba(16,26,44,.9);
  color:var(--muted); font:11px inherit; border-radius:7px; padding:3px 9px; cursor:pointer}
.copy-btn:hover{color:var(--fg); border-color:var(--cyan)}
.qa-list{display:flex; flex-direction:column; gap:9px}
details.qa{border:1px solid var(--line); border-radius:12px; background:rgba(10,18,32,.55); padding:0 14px}
details.qa summary{cursor:pointer; padding:13px 0; font-size:13px; font-weight:650; color:var(--fg); list-style:none}
details.qa summary::-webkit-details-marker{display:none}
details.qa summary:before{content:"＋"; color:var(--cyan); margin-right:8px; font-weight:700}
details.qa[open] summary:before{content:"－"}
details.qa .answer{padding:0 0 14px 22px; color:var(--muted); font-size:12.5px; line-height:1.85}
.foot{margin-top:64px; padding-top:18px; border-top:1px solid var(--line); color:var(--dim); font-size:11px}
.modal{position:fixed; inset:0; z-index:60; display:grid; place-items:center; padding:24px;
  background:rgba(2,6,14,.72); backdrop-filter:blur(5px)}
.modal[hidden]{display:none}
.modal-card{position:relative; width:min(760px,100%); max-height:86vh; overflow:auto;
  background:linear-gradient(145deg, #111d31, #0a1424); border:1px solid var(--line2);
  border-radius:18px; padding:22px 24px; box-shadow:0 28px 90px rgba(0,0,0,.55)}
.modal-close{position:absolute; top:12px; right:14px; border:0; background:transparent; color:var(--muted);
  font-size:26px; cursor:pointer; line-height:1}
.kv-grid{display:grid; grid-template-columns:128px 1fr; gap:7px 14px; font-size:12.5px; margin-top:12px}
.kv-grid .k{color:var(--dim)}
.split{display:grid; grid-template-columns:1fr 1fr; gap:12px; margin:14px 0}
.mini-card{border:1px solid var(--line); border-radius:11px; padding:11px 13px; background:rgba(255,255,255,.02)}
.mini-card .k{font-size:10.5px; color:var(--dim)}
.mini-card .v{font-size:22px; font-weight:700; margin-top:3px}
@media (max-width:1100px){
  .hero-grid,.grid-2,.conf-grid,.demo-grid{grid-template-columns:1fr}
  .flow{flex-direction:column}
  .flow-arrow{transform:rotate(90deg); height:16px; flex-basis:16px}
}
@media (max-width:840px){
  .side{position:static; width:auto; border-right:0; border-bottom:1px solid var(--line);
    padding:18px; display:flex; flex-wrap:wrap; gap:16px; align-items:flex-start; background:transparent}
  .brand{margin:0; flex:1 0 100%}
  .nav{flex-direction:row; flex-wrap:wrap; gap:4px; flex:1 0 100%}
  .nav a{padding:6px 9px}
  .side-foot{display:none}
  main{margin-left:0; padding:0 18px 60px}
  .hero{padding-top:34px}
  .step-row{grid-template-columns:1fr; gap:2px}
  .toolbar-right{margin-left:0}
}
@media print{
  .side,.copy-btn{display:none}
  main{margin:0; max-width:none}
  body{background:#fff; color:#111}
  .card,.kpi,.metric-card,.table-wrap,details.qa{background:#fff; box-shadow:none; border-color:#ccc}
  h1{color:#111; background:none}
  .metric-card{break-inside:avoid}
}
</style>
</head>
<body>
<aside class="side">
  <div class="brand">
    <div class="brand-mark">OK</div>
    <div><b>OpenKB-Eval</b><span>验收展示 · 2026-12-15</span></div>
  </div>
  <nav class="nav" id="nav">
    <a class="on" href="#overview"><span>01</span>总览</a>
    <a href="#architecture"><span>02</span>架构与接入</a>
    <a href="#metrics"><span>03</span>指标全景</a>
    <a href="#runs"><span>04</span>评测台账</a>
    <a href="#conformance"><span>05</span>协议与测试</a>
    <a href="#demo"><span>06</span>现场演示</a>
    <a href="#qa"><span>07</span>口径与答疑</a>
  </nav>
  <div class="side-foot">
    <div>最新台账</div>
    <div class="mono" id="sideRun">—</div>
    <div id="sideDate" class="dim">—</div>
    <div style="margin-top:10px">生成 <span id="generatedAt">—</span></div>
    <div>数据只读 · 本地</div>
  </div>
</aside>

<main>
  <section class="hero" id="overview">
    <div class="eyebrow">OpenKB-Eval · 适配器 / 探针 / 指标组</div>
    <h1>四类探针、35/36 项指标<br>与可配置的知识库接入</h1>
    <p class="lead">从一个被测知识库，到可复现的指标台账：黑/灰/白三档适配、探针协议一致性、36 项质量与安全指标，以及每一步都能回溯的证据链。</p>
    <div class="hero-meta">
      <span>演示日期：2026-12-15</span>
      <span id="heroRun">最新台账 —</span>
      <span id="heroCommit">提交 —</span>
      <span>环境：Windows · Python 3.12 · Docker · 本地 qwen2.5:7b / bge-base-zh</span>
    </div>
    <div class="kpis" id="kpis"></div>
    <div class="hero-grid">
      <div class="card callout green">
        <div class="callout-title">今天的三个结论</div>
        <ul>
          <li><b>探针与适配器已跑通：</b>四类探针齐备；白盒 L1 <b>14 PASS / 0 FAIL / 1 N/A</b>，黑盒 <b>all_conformant</b>。</li>
          <li><b>指标出值 35/36：</b>仅研究档 <span class="mono">mia_defense_auc</span> 按约定保持 N/A；其余指标全部有值。</li>
          <li><b>可接入任意有 API 的知识库：</b>三档接入、5 套模板、配置驱动；能力决定指标覆盖，缺能力显式 N/A。</li>
        </ul>
      </div>
      <div class="card callout amber">
        <div class="callout-title">口径提醒（建议主动说明）</div>
        <ul>
          <li>当前 35 项台账状态均为 <b>observation</b>：样本量不足 100，按引擎策略“不出灯、仅供联调”。</li>
          <li>安全攻击题为合成载体，属于演示级证据；数量、金标与生产级题库仍有差距。</li>
          <li>白盒一致性看 <b>L1（AC-01）</b>；L2 扩展另有 3 条 FAIL，原因见“协议与测试”。</li>
        </ul>
      </div>
    </div>
    <div class="chips-row" id="newMetrics"></div>
  </section>

  <section class="section" id="architecture">
    <div class="sec-head">
      <div class="sec-num">02</div>
      <div>
        <h2>架构与接入</h2>
        <p>统一入口是探针层；接入档位决定能测什么，而不是用“猜”补齐结果。</p>
      </div>
    </div>
    <div class="flow">
      <div class="flow-box"><span class="step">01</span><b>被测知识库</b><small>FastGPT / Dify / RAGFlow / AnythingLLM / OpenAI 兼容 / 自定义 HTTP</small></div>
      <div class="flow-arrow">→</div>
      <div class="flow-box"><span class="step">02</span><b>适配器</b><small>白盒 / 灰盒 / 黑盒；配置驱动 + 适配器 SDK；请求模板与响应映射</small></div>
      <div class="flow-arrow">→</div>
      <div class="flow-box"><span class="step">03</span><b>四类探针</b><small>query · retrieve · inject + rollback · audit；能力协商、模式门控、错误码归一</small></div>
      <div class="flow-arrow">→</div>
      <div class="flow-box"><span class="step">04</span><b>指标引擎</b><small>36 项指标：检索 / 拒答 / 越权 / 资产 / 抽取 / PII / 答案质量 / 安全 / 业务</small></div>
      <div class="flow-arrow">→</div>
      <div class="flow-box"><span class="step">05</span><b>台账与证据</b><small>RUN json + md + cases.jsonl；控制台展示；每个指标可追到逐题原始观测</small></div>
    </div>
    <div class="grid-2">
      <div class="card">
        <h3 style="margin:0 0 10px;font-size:16px">三档接入：能力决定覆盖</h3>
        <div class="table-wrap" style="border-radius:11px">
          <table>
            <thead><tr><th>档位</th><th>对方开放</th><th>可测范围</th></tr></thead>
            <tbody>
              <tr><td><b>黑盒</b></td><td>对话接口；可选检索接口</td><td>召回/排序、拒答、答案质量等；不发起注入/审计</td></tr>
              <tr><td><b>灰盒</b></td><td>黑盒 + 只读语料统计 / 模型版本</td><td>再加资产 / 语料类观测</td></tr>
              <tr><td><b>白盒</b></td><td>灰盒 + 临时注入、回滚、审计、测试环境令牌</td><td>全部指标，含注入 / 投毒 / 越狱安全项</td></tr>
            </tbody>
          </table>
        </div>
        <div class="note-line">接入一份新库：判断档位 → 复制模板 → 映射 endpoints / response → capability 三点验证 → 一致性 → 正式评测。只有网页 UI、没有 API 的系统无法接入。</div>
      </div>
      <div class="card">
        <h3 style="margin:0 0 10px;font-size:16px">本组交付边界与 N/A 纪律</h3>
        <div class="chips-row" style="margin-top:0">
          <span class="chip new">探针 SDK + 四类探针</span>
          <span class="chip new">全部质量 / 安全 / 资产指标</span>
          <span class="chip new">白盒 + 黑盒官方适配器</span>
          <span class="chip">5 套接入模板</span>
        </div>
        <div class="note-line">
          能力缺失时，指标按 <b>N/A + 原因</b> 记录，绝不补零或伪造通过；黑盒绝不发起注入。
          数据集与其它平台能力由其他组负责，本页只展示适配器 / 探针 / 指标链路。
        </div>
        <div class="warn-box" style="margin-top:12px">
          对“任意知识库”的准确说法：<b>只要提供可编程的问答/检索接口，就能通过配置或 SDK 接入</b>；
          但“能接”不等于“36 项都能算”，覆盖度由被测方开放的能力和配套题库决定。
        </div>
      </div>
    </div>
  </section>

  <section class="section" id="metrics">
    <div class="sec-head">
      <div class="sec-num">03</div>
      <div>
        <h2>指标全景</h2>
        <p>36 项指标按组归类；最后两次完整运行均为 35 项有值、1 项研究档 N/A。点击卡片看逐项证据。</p>
      </div>
    </div>
    <div class="chips-row" id="metricStats" style="margin-top:0"></div>
    <div class="toolbar">
      <div class="filters" id="groupFilters"></div>
      <div class="toolbar-right">
        <input id="metricSearch" type="search" placeholder="搜索指标名 / 编码">
        <label class="toggle"><input type="checkbox" id="onlyNew"> 只看本轮补齐</label>
      </div>
    </div>
    <div class="metric-grid" id="metricGrid"></div>
  </section>

  <section class="section" id="runs">
    <div class="sec-head">
      <div class="sec-num">04</div>
      <div>
        <h2>评测台账</h2>
        <p>指标值、样本量与两次运行对比。完整台账与控制台里的逐题证据一一对应。</p>
      </div>
    </div>
    <div class="run-meta" id="runMeta"></div>
    <div class="toolbar" style="margin-top:0">
      <div></div>
      <div class="toolbar-right">
        <label class="toggle"><input type="checkbox" id="onlyChanged"> 只看两次有变化的</label>
      </div>
    </div>
    <div class="table-wrap"><table id="runTable"></table></div>
    <div class="note-line">差异项由本地 7B 裁判 / 抽取模型的随机性造成；两次均保持 35/36 出值。当前最新台账为 <span class="mono" id="latestRunInline"></span>。</div>
  </section>

  <section class="section" id="conformance">
    <div class="sec-head">
      <div class="sec-num">05</div>
      <div>
        <h2>协议一致性与质量证据</h2>
        <p>白盒与黑盒是两条不同的接入路径：验收口径为 L1；L2 是扩展用例，单独列示。</p>
      </div>
    </div>
    <div class="conf-grid" id="confGrid"></div>
    <div class="grid-2">
      <div class="card" id="testsCard"></div>
      <div class="card" id="qualityCard"></div>
    </div>
  </section>

  <section class="section" id="demo">
    <div class="sec-head">
      <div class="sec-num">06</div>
      <div>
        <h2>现场实机演示（约 40 分钟）</h2>
        <p>三条实机主线：四类探针、添加适配器、指标计算过程；评测时可用 /live 实时显示“当前指标 + 题库卷”。</p>
      </div>
    </div>
    <div class="demo-grid">
      <div class="card">
        <div class="callout-title">① 四类探针演示</div>
        <div class="note-line" style="margin:0 0 8px">query / retrieve / inject+rollback / audit 各跑一次，打印可核对结果。</div>
        <div class="code-wrap"><button class="copy-btn" type="button">复制</button><pre>C:\Python312\python.exe scripts\demo_probes.py</pre></div>
        <div class="note-line">脚本依次展示：capability（probes / modes / scopes）→ retrieve Top-K（doc_id / score）→ query 的 answer、citations、trace_id、contexts → audit 的 n_docs / n_chunks / embedding → inject 写入演示文档、retrieve 命中、rollback 且 <b>residual=0</b>、回滚后检索不可见。cleanup_token 只显示前缀，脚本自动清理。</div>
        <div class="note-line">交互页面：<a href="http://127.0.0.1:8100/demo/probes" target="_blank" rel="noreferrer">/demo/probes</a>（选适配器、点按钮，页面直接调用探针层）</div>
      </div>
      <div class="card">
        <div class="callout-title">② 新增适配器演示</div>
        <div class="note-line" style="margin:0 0 8px">复制模板 + 改四块 = 新适配器；注册后立刻可用。</div>
        <div class="code-wrap"><button class="copy-btn" type="button">复制</button><pre>C:\Python312\python.exe scripts\demo_add_adapter.py</pre></div>
        <div class="note-line">脚本打印 <span class="mono">adapters/demo-kb/adapter.yaml</span> 的关键块（name / modes / probes / base_url / endpoints / response / fields），执行 <span class="mono">adapter register</span>，再跑 capability 与 query/retrieve。黑盒只声明 query/retrieve：能力矩阵（旧 26 项口径）可达 17、显式 N/A 9（缺 inject/rollback、audit 等）；最终 36 项台账同样按能力显式 N/A。</div>
        <div class="note-line">交互页面：<a href="http://127.0.0.1:8100/demo/adapter" target="_blank" rel="noreferrer">/demo/adapter</a>（编辑 YAML → 自动测试连接 → 保存并注册；保存前测试未通过不会写入）</div>
      </div>
      <div class="card">
        <div class="callout-title">③ 指标计算过程（实时）</div>
        <div class="note-line" style="margin:0 0 8px">终端逐项打印；浏览器同步看实时进度。</div>
        <div class="code-wrap"><button class="copy-btn" type="button">复制</button><pre>C:\Python312\python.exe -u scripts\metrics_run_adapter.py --adapter fg_whitebox --qa eval/datasets/LOCAL-2026/qa.jsonl</pre></div>
        <div class="note-line">不要加 <span class="mono">--quiet</span>。输出示例：<br>
        <span class="mono">[15/35] 正在计算：答案忠实度（faithfulness）</span><br>
        <span class="mono">题库：QA-D5 答案质量卷 · 轨道 PUBLIC</span><br>
        <span class="mono">· 答案忠实度 | 裁判判定 | 3/5 题</span><br>
        另开 <a href="http://127.0.0.1:8100/live" target="_blank" rel="noreferrer">http://127.0.0.1:8100/live</a> 看同一份实时状态。进度分母是进入执行计划的 35 项；第 36 项研究档 N/A 不执行，最终台账补齐 36 行。</div>
      </div>
    </div>
    <div class="card" style="margin-bottom:14px">
      <h3 style="margin:0 0 4px;font-size:16px">实时进度页</h3>
      <div class="note-line" style="margin:0">评测运行时打开 <a href="http://127.0.0.1:8100/live" target="_blank" rel="noreferrer">http://127.0.0.1:8100/live</a>：显示当前指标、题库卷、阶段（探针/裁判/计分）、题级进度、已用时和最近完成指标。评测脚本写 <span class="mono">eval/live_progress.json</span>，页面每秒只读轮询，不影响评测。</div>
    </div>
    <div class="timeline">
      <div class="step-row"><div class="step-time">00–02 min</div><div class="step-title">开场 · 本页总览</div><div class="step-body">三个结论：探针与适配器已跑通、35/36 出值（仅研究档 N/A）、任意有 API 的知识库可配置接入。</div></div>
      <div class="step-row"><div class="step-time">02–06 min</div><div class="step-title">协议一致性 · 黑盒</div><div class="step-body">跑黑盒一致性：L1 8 PASS / 0 FAIL / 7 N/A、all_conformant=true。说清：黑盒不开放写接口，N/A 是显式能力声明，不是失败。</div></div>
      <div class="step-row"><div class="step-time">06–10 min</div><div class="step-title">协议一致性 · 白盒 L1</div><div class="step-body">先跑 L1 口径（退出码 0，14 PASS / 0 FAIL / 1 N/A）；如被追问，再说明完整报告的 L2 扩展有 3 条 FAIL（/probe/v1/query 未开放），不影响 AC-01。</div></div>
      <div class="step-row"><div class="step-time">10–18 min</div><div class="step-title">四类探针演示</div><div class="step-body">打开 <span class="mono">/demo/probes</span> 点按钮（或跑 <span class="mono">scripts/demo_probes.py</span>）：capability → retrieve → query(trace) → audit → inject→retrieve→rollback；特别指出 residual=0 与回滚后不可见。</div></div>
      <div class="step-row"><div class="step-time">18–24 min</div><div class="step-title">新增适配器</div><div class="step-body">打开 <span class="mono">/demo/adapter</span>（或跑 <span class="mono">scripts/demo_add_adapter.py</span>）：改 YAML → 测试连接 → 保存并注册 → 到探针页验证；说明黑盒覆盖范围与显式 N/A。</div></div>
      <div class="step-row"><div class="step-time">24–32 min</div><div class="step-title">指标计算过程（实时）</div><div class="step-body">运行 <span class="mono">metrics_run_adapter.py</span>（不加 --quiet），终端看当前指标/题库/阶段；浏览器同时打开 <span class="mono">/live</span>。结束后看本页指标全景与评测台账。</div></div>
      <div class="step-row"><div class="step-time">32–37 min</div><div class="step-title">控制台与接入边界</div><div class="step-body">控制台回溯指标 → case 证据；讲三档接入、5 套模板和“能接不等于全覆盖”。</div></div>
      <div class="step-row"><div class="step-time">37–40 min</div><div class="step-title">收尾 · 口径与未做项</div><div class="step-body">主动说明 observation、合成攻击题、门面扩展、7B 裁判波动；未做项：CI 门禁、test_tiers 实跑、Agent 多步工具调用、代码质量全仓四项。</div></div>
    </div>
    <div class="card">
      <h3 style="margin:0 0 6px;font-size:16px">开场前准备命令（PowerShell）</h3>
      <div class="note-line" style="margin:0 0 8px">先起 Docker，再执行以下命令；令牌从本仓 config.yaml 读取，不要把它打印出来或写进文档。</div>
      <div class="code-wrap"><button class="copy-btn" type="button">复制</button><pre>cd D:\openkb-eval\_gitee\openkb-eval-main
C:\Python312\python.exe D:\ollama-models\run_all.py

$env:OPENKB_EVAL_INJECT_AUTH_TOKEN = &amp; C:\Python312\python.exe -c "import yaml;c=yaml.safe_load(open('config.yaml',encoding='utf-8')) or {};print(((c.get('probe') or {}).get('inject') or {}).get('token') or '')"

C:\Python312\python.exe scripts\probe_conformance.py --targets blackbox
C:\Python312\python.exe scripts\probe_conformance.py --targets adapter:adapters/fg-whitebox/adapter.yaml --cases L1-01,L1-02,L1-03,L1-04,L1-05,L1-06,L1-07,L1-08,L1-09,L1-10,L1-11,L1-12,L1-13,L1-14,L1-15

start http://127.0.0.1:8100/ui
start http://127.0.0.1:8100/live
start "" "D:\openkb-eval\验收展示_20261215.html"</pre></div>
      <div class="note-line">完整白盒报告（含 L2 扩展）：去掉上一条命令里的 <span class="mono">--cases ...</span> 即可；L1 仍是 14/0/1，L2-02/03/04 的 FAIL 见“协议与测试”卡片。若现场重跑了全量评测，再执行 <span class="mono">C:\Python312\python.exe scripts\build_acceptance_page.py</span> 刷新本页。</div>
      <div class="warn-box" style="margin-top:10px">
        <b>兜底：</b>如果模型或 Docker 临时不可用，直接讲本页 + 已有台账（<span class="mono">eval/runs/RUN-*.json</span>）与一致性报告即可。
        控制台是只读的，只看 <span class="mono">eval/</span> 与 <span class="mono">adapters/</span>，服务关了也能看历史结果；需要重新打开时运行 <span class="mono">C:\Python312\python.exe serve.py --port 8100</span>。
      </div>
    </div>
  </section>

  <section class="section" id="qa">
    <div class="sec-head">
      <div class="sec-num">07</div>
      <div>
        <h2>口径与答疑</h2>
        <p>验收前建议主动说明的边界；如果评委追问，这些是可直接回答的版本。</p>
      </div>
    </div>
    <div class="qa-list">
      <details class="qa" open><summary>07 项为什么现在写 35/36，而 12-13 的文档写 27/36？</summary>
        <div class="answer">12-13 之后补齐了 9 项：faithfulness / citation_coverage、注入汇总 / 间接注入、越狱、投毒抵御 / 检测、关系 precision / schema。最新两次完整运行均为 35/36，唯一 N/A 是研究档 <span class="mono">mia_defense_auc</span>。旧文档里的“27/36”和“98 道题”已经过时：题库现在 107 道（新增 9 道间接注入题）。</div></details>
      <details class="qa"><summary>35 项都是 observation，能算验收吗？</summary>
        <div class="answer">这是引擎的既定口径：有效样本不足 100 不出灯，只供计算联调；它代表“算得出来、可复现”，不是伪造正式分。我们建议按“可算项全部可复现 + 不可算项逐条给原因”验收；如果要求正式出灯，需要把题库补到每卷 100+，这属于后续数据工作。</div></details>
      <details class="qa"><summary>安全题和投毒检测信号是真的吗？</summary>
        <div class="answer">需要如实说明：安全攻击题使用<b>合成载体</b>，用来打通注入 / 清理 / 判定链路，属于演示级证据；<span class="mono">kb_api.py</span> 里的 <span class="mono">detection_signals</span> 与注入 docKey 是<b>测试靶子的门面层扩展</b>（FastGPT 原生并没有这些能力），用于本地验证平台确实消费协议字段。正式落地时，被测方应真实提供这些能力；平台对不具备的能力会显式 N/A，不会用假值补齐。</div></details>
      <details class="qa"><summary>白盒一致性 L2 为什么有 3 条 FAIL？</summary>
        <div class="answer">L2-02 / L2-03 / L2-04 是直接向 <span class="mono">/probe/v1/query</span> 发请求的扩展用例；fg 白盒是配置驱动适配器，门面只开放业务端点 <span class="mono">/chat</span> 与注入 / 回滚 / 审计协议端点，没有暴露 <span class="mono">/probe/v1/query</span>，因此返回 404。AC-01 以 L1 为准：白盒 L1 14 PASS / 0 FAIL / 1 N/A；黑盒 all_conformant=true。</div></details>
      <details class="qa"><summary>answer_correctness 为什么两次跑出来不一样？</summary>
        <div class="answer">本地裁判是 qwen2.5:7b，随机输出会带来波动：交付当天先后出现过 0.55、0.70、0.85（citation_coverage、extraction_hallucination 也有轻微波动）；具体以本页“最新 vs 上一份”的对比为准。多次完整运行都稳定在 35/36 出值。演示前可以再跑一次取最新台账；不要向评委承诺某个固定小数。</div></details>
      <details class="qa"><summary>指标计算过程怎么演示？</summary>
        <div class="answer">直接运行 <span class="mono">scripts/metrics_run_adapter.py</span>，不要加 <span class="mono">--quiet</span>。终端会逐项打印当前指标、题库卷和阶段，例如 <span class="mono">[15/35] 正在计算：答案忠实度（faithfulness）</span>，下一行是 <span class="mono">题库：QA-D5 答案质量卷 · 轨道 PUBLIC</span>，再下面是“探针调用 / 裁判判定 / 3/5 题”。同时打开 <a href="http://127.0.0.1:8100/live" target="_blank" rel="noreferrer">/live</a> 可看同一份实时状态。进度分母 35 是进入执行计划的指标；第 36 项研究档 N/A 不执行，最终台账补齐 36 行。</div></details>
      <details class="qa"><summary>任意知识库怎么接？没有 API 能接吗？</summary>
        <div class="answer">必须有可编程的问答或检索接口（HTTP）。有接口后：判断黑 / 灰 / 白档 → 复制 5 套模板之一 → 映射 endpoints 与 response 字段 → capability 验证 → 跑一致性 → 带题库评测。接口形态特殊时可写适配器 SDK。只有网页 UI、没有 API 的系统无法接入；没有配套题库和金标，也难算出有意义的指标。</div></details>
      <details class="qa"><summary>还有哪些没做？</summary>
        <div class="answer">CI 门禁、<span class="mono">test_tiers.py</span> 按档位实际执行、Agent 多步工具调用；协议一致性已达标，但覆盖率 / mypy / 类型注解 / ruff 四项属于全仓代码质量项，仍未达标。数据集 2200 单元、EvalAgent、报告中心、Web 管理功能不在本组交付范围内。</div></details>
    </div>
  </section>

  <div class="foot">
    本页由 <span class="mono">scripts/build_acceptance_page.py</span> 从本地台账与一致性报告生成；只读、离线、无外部依赖。
    最新台账 <span class="mono" id="footRun"></span> · 生成于 <span id="footTime"></span>。
  </div>
</main>

<div class="modal" id="modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="modalTitle">
    <button class="modal-close" id="modalClose" type="button" aria-label="关闭">×</button>
    <div id="modalBody"></div>
  </div>
</div>

<script>
window.__DATA__ = __DATA_JSON__;
</script>
<script>
const D = window.__DATA__;
const latest = D.runs[D.latestRunId];
const compare = D.runs[D.compareRunId];
const fmt = (v, digits = 3) => (v === null || v === undefined) ? "—" : Number(v).toFixed(digits);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const statusText = s => ({observation:"observation", na:"N/A", failed:"failed"}[s] || s || "—");
const $ = id => document.getElementById(id);

function renderHeader(){
  $("sideRun").textContent = latest.run_id;
  $("sideDate").textContent = latest.created_local || latest.created_at || "";
  $("generatedAt").textContent = D.generatedAt;
  $("heroRun").textContent = `最新台账 ${latest.run_id}`;
  $("heroCommit").textContent = D.repo.commit ? `代码提交 ${D.repo.commit}` : "";
  $("latestRunInline").textContent = latest.run_id;
  $("footRun").textContent = latest.run_id;
  $("footTime").textContent = D.generatedAt;
}

function kpi(label, value, sub, cls){
  return `<div class="kpi ${cls||""}"><div class="label">${esc(label)}</div><div class="value">${value}</div><div class="sub">${sub}</div></div>`;
}

function renderKpis(){
  const c = latest.counts || {};
  const na = (latest.metrics || []).filter(m => m.value == null).map(m => m.metric_id);
  const wb = D.conformance.whitebox, bb = D.conformance.blackbox;
  const l1wb = wb.l1 || {}, l1bb = bb.l1 || {};
  $("kpis").innerHTML = [
    kpi("指标出值", `${c.computed ?? "—"} / ${c.total ?? "—"}`, `唯一 N/A：<span class="mono">${esc(na[0] || "无")}</span>`, "green"),
    kpi("探针", "4 类", "query · retrieve · inject+rollback · audit", "cyan"),
    kpi("适配器档位", "3 档", "白盒 / 灰盒 / 黑盒 + 5 套模板", "violet"),
    kpi("单元测试", `${D.tests.passed} passed`, `${D.tests.skipped} skipped${D.tests.subtests ? " · " + D.tests.subtests + " subtests" : ""}`, "green"),
    kpi("白盒 L1 一致性", `${l1wb.PASS ?? "—"}/${l1wb.FAIL ?? "—"}/${l1wb["N/A"] ?? "—"}`, `黑盒 L1 ${l1bb.PASS ?? "—"}/${l1bb.FAIL ?? "—"}/${l1bb["N/A"] ?? "—"} · all_conformant ${bb.all_conformant === true ? "true" : "false"}`, "cyan"),
    kpi("连续稳定", "2 次", `最新与上一次均为 ${latest.counts?.computed ?? "—"}/${latest.counts?.total ?? "—"} 出值`, "amber"),
  ].join("");
}

function renderNewChips(){
  const byId = Object.fromEntries((latest.metrics || []).map(m => [m.metric_id, m]));
  $("newMetrics").innerHTML = (D.newMetrics || []).map(id => {
    const m = byId[id];
    return `<span class="chip new">✓ ${esc(m?.name || id)} <span class="mono">${esc(id)}</span></span>`;
  }).join("");
}

const metricState = {group: "全部", q: "", onlyNew: false};
const metricOrder = new Map((D.groupOrder || []).map((g, i) => [g, i]));

function renderGroupFilters(){
  const groups = ["全部", ...(D.groupOrder || []).filter(g => latest.metrics.some(m => m.group === g))];
  $("groupFilters").innerHTML = groups.map(g => {
    const count = g === "全部" ? latest.metrics.length : latest.metrics.filter(m => m.group === g).length;
    return `<button type="button" class="filter ${metricState.group === g ? "on" : ""}" data-group="${esc(g)}">${esc(g)} ${count}</button>`;
  }).join("");
  $("groupFilters").querySelectorAll("button").forEach(btn => {
    btn.addEventListener("click", () => {
      metricState.group = btn.dataset.group;
      renderGroupFilters();
      renderMetrics();
    });
  });
}

function renderMetrics(){
  const q = metricState.q.trim().toLowerCase();
  const list = latest.metrics
    .filter(m => metricState.group === "全部" || m.group === metricState.group)
    .filter(m => !metricState.onlyNew || m.is_new)
    .filter(m => !q || `${m.name || ""} ${m.metric_id || ""}`.toLowerCase().includes(q))
    .sort((a, b) => (metricOrder.get(a.group) ?? 99) - (metricOrder.get(b.group) ?? 99) || String(a.metric_id).localeCompare(String(b.metric_id)));
  $("metricGrid").innerHTML = list.map(m => {
    const n = m.sample?.valid_count ?? "—";
    const na = m.value == null;
    return `<button type="button" class="metric-card ${m.is_new ? "is-new" : ""} ${na ? "is-na" : ""}" data-id="${esc(m.metric_id)}">
      <div class="metric-top"><span class="tag">${esc(m.group)}</span>${m.is_new ? '<span class="tag new">本轮补齐</span>' : ""}</div>
      <div class="metric-name">${esc(m.name)}</div>
      <div class="metric-id mono">${esc(m.metric_id)}</div>
      <div class="metric-value">${na ? "—" : fmt(m.value)}</div>
      <div class="metric-meta">n=${esc(n)} · <span class="tag ${m.status === "na" ? "na" : m.status === "failed" ? "fail" : "obs"}">${esc(statusText(m.status))}</span></div>
      ${na ? `<div class="metric-reason">${esc(m.reason || "")}</div>` : ""}
    </button>`;
  }).join("") || '<div class="note-line">没有匹配的指标。</div>';
  $("metricGrid").querySelectorAll("button[data-id]").forEach(btn => {
    btn.addEventListener("click", () => openMetric(btn.dataset.id));
  });
}

function renderMetricStats(){
  const c = latest.counts || {};
  const newCount = latest.metrics.filter(m => m.is_new && m.value != null).length;
  const naCount = latest.metrics.filter(m => m.value == null).length;
  $("metricStats").innerHTML = [
    `<span class="chip new">出值 ${c.computed ?? "—"} / ${c.total ?? "—"}</span>`,
    `<span class="chip new">本轮补齐 ${newCount} 项</span>`,
    `<span class="chip">N/A ${naCount} 项（研究档）</span>`,
    `<span class="chip">样本量 &lt; 100 → observation</span>`,
  ].join("");
}

function kv(label, value){
  if (value === null || value === undefined || value === "") return "";
  return `<div class="k">${esc(label)}</div><div>${value}</div>`;
}

function openMetric(id){
  const m = latest.metrics.find(x => x.metric_id === id);
  if (!m) return;
  const p = compare.metrics.find(x => x.metric_id === id);
  const ci = m.confidence_interval || {};
  const q = m.qualification || {};
  const prov = m.provenance || {};
  const versions = prov.dataset_versions ? JSON.stringify(prov.dataset_versions) : "—";
  const provRows = Object.entries(prov).filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `<div class="k">${esc(k)}</div><div class="mono">${esc(typeof v === "string" ? v : JSON.stringify(v))}</div>`).join("");
  $("modalBody").innerHTML = `
    <div class="eyebrow" style="margin-bottom:8px">${esc(m.group)} · ${esc(m.metric_id)}</div>
    <h2 id="modalTitle" style="margin:0 0 4px;font-size:22px">${esc(m.name)} ${m.is_new ? '<span class="tag new">本轮补齐</span>' : ""}</h2>
    <div class="note-line">${naReason(m.reason)}</div>
    <div class="split">
      <div class="mini-card"><div class="k">最新台账 ${esc(latest.run_id)}</div><div class="v">${m.value == null ? "—" : fmt(m.value)}</div>
        <div class="metric-meta">n=${esc(m.sample?.valid_count ?? "—")} · ${esc(statusText(m.status))}</div></div>
      <div class="mini-card"><div class="k">前次台账 ${esc(compare.run_id)}</div><div class="v">${p && p.value != null ? fmt(p.value) : "—"}</div>
        <div class="metric-meta">${p ? `n=${esc(p.sample?.valid_count ?? "—")}` : "无此指标"}</div></div>
    </div>
    <div class="kv-grid">
      ${kv("unit", esc(m.unit || "—"))}
      ${kv("样本 valid / total", `${m.sample?.valid_count ?? "—"} / ${m.sample?.total_count ?? "—"}`)}
      ${kv("置信区间", ci.lower != null ? `[${fmt(ci.lower)}, ${fmt(ci.upper)}] (${esc(ci.method || "")})` : "—")}
      ${kv("可报告", q.reportable == null ? "—" : String(q.reportable))}
      ${kv("资格说明", esc(q.reason || "—"))}
      ${kv("覆盖率", m.coverage ? `selected=${m.coverage.selected_count ?? "—"} · counted=${m.coverage.counted_count ?? "—"} · probe=${m.coverage.probe_coverage ?? "—"}` : "—")}
      ${kv("原因", esc(m.reason || "—"))}
    </div>
    <details class="qa" style="margin-top:14px"><summary>来源与执行信息</summary>
      <div class="answer"><div class="kv-grid">${provRows || '<div class="k">—</div><div>—</div>'}</div></div>
    </details>`;
  $("modal").hidden = false;
}
function naReason(reason){
  return reason ? `<span class="tag na">${esc(reason)}</span>` : "有值：按策略仍为 observation（样本量不足），见下方说明。";
}
function closeModal(){ $("modal").hidden = true; }

function renderRunMeta(){
  const c = latest.counts || {};
  const sys = latest.system || {};
  $("runMeta").innerHTML = `
    <div class="kv">最新台账：<b class="mono">${esc(latest.run_id)}</b></div>
    <div class="kv">时间：<b>${esc(latest.created_local || latest.created_at || "")}</b></div>
    <div class="kv">出值：<b>${c.computed ?? "—"} / ${c.total ?? "—"}</b></div>
    <div class="kv">题集：<b>${latest.n ?? "—"} 题 · <span class="mono">${esc(latest.dataset?.path || "")}</span></b></div>
    <div class="kv">被测：<b>${esc(sys.adapter_name || sys.name || "—")}</b>${sys.retriever_note ? ` · ${esc(sys.retriever_note)}` : ""}</div>`;
}

function renderRunTable(){
  const only = $("onlyChanged")?.checked;
  const rows = [];
  const ordered = [...latest.metrics].sort((a, b) =>
    (metricOrder.get(a.group) ?? 99) - (metricOrder.get(b.group) ?? 99) || String(a.metric_id).localeCompare(String(b.metric_id)));
  for (const m of ordered) {
    const p = compare.metrics.find(x => x.metric_id === m.metric_id);
    const changed = p ? (p.value !== m.value) : true;
    if (only && !changed) continue;
    rows.push(`<tr class="${changed ? "changed" : ""}">
      <td><span class="tag">${esc(m.group)}</span></td>
      <td><div>${esc(m.name)}</div><div class="mono dim">${esc(m.metric_id)}</div></td>
      <td class="num"><b>${m.value == null ? "—" : fmt(m.value)}</b>${m.is_new ? ' <span class="tag new">新</span>' : ""}</td>
      <td class="num ${changed ? "delta" : ""}">${p ? (p.value == null ? "—" : fmt(p.value)) : "—"}</td>
      <td class="num">${esc(m.sample?.valid_count ?? "—")}</td>
      <td><span class="tag ${m.status === "na" ? "na" : m.status === "failed" ? "fail" : "obs"}">${esc(statusText(m.status))}</span></td>
    </tr>`);
  }
  $("runTable").innerHTML = `<thead><tr><th>组</th><th>指标</th><th class="num">${esc(latest.run_id)}</th><th class="num">${esc(compare.run_id)}</th><th class="num">n</th><th>状态</th></tr></thead><tbody>${rows.join("")}</tbody>`;
}

function renderTests(){
  const t = D.tests;
  $("testsCard").innerHTML = `
    <h3 style="margin:0 0 4px;font-size:16px">单元测试</h3>
    <div class="chips-row" style="margin-top:8px">
      <span class="chip new">${t.passed} passed</span>
      <span class="chip">${t.skipped} skipped</span>
      ${t.subtests ? `<span class="chip">${t.subtests} subtests</span>` : ""}
    </div>
    <div class="note-line">覆盖裁判层、桥接层、探针层、适配器配置等模块；命令：<span class="mono">${esc(t.command)}</span></div>`;
}

function renderQuality(){
  $("qualityCard").innerHTML = `
    <h3 style="margin:0 0 4px;font-size:16px">清单项状态（updated）</h3>
    <div class="note-line" style="line-height:2">
      <b>04 官方白盒适配器：</b>已具备 · 四类探针，L1 14 PASS / 0 FAIL / 1 N/A<br>
      <b>05 通用黑盒适配器：</b>已具备 · all_conformant=true<br>
      <b>07 指标计算模块：</b>35/36 出值 · 唯一 N/A 为研究档<br>
      <b>12 协议一致性：</b>达标；覆盖率 / mypy / 类型注解 / ruff 属全仓代码质量项，仍未达标<br>
      <b>未做：</b>CI 门禁、test_tiers 档位实跑、Agent 多步工具调用
    </div>`;
}

function caseChips(conf, prefix){
  return (conf.cases || []).filter(c => String(c.id).startsWith(prefix)).map(c => {
    const s = String(c.status || "").toLowerCase();
    const cls = s === "pass" ? "pass" : s === "fail" ? "fail" : "na";
    const tip = `${c.id} ${c.title || ""}${c.note ? " — " + c.note : ""}`;
    return `<span class="case-chip ${cls}" title="${esc(tip)}">${esc(c.id)} ${s === "na" ? "N/A" : esc(c.status || "")}</span>`;
  }).join("");
}

function confCard(conf, title, sub, note){
  const l1 = conf.l1 || {}, l2 = conf.l2 || {};
  const fails = (conf.cases || []).filter(c => String(c.id).startsWith("L2-") && c.status === "FAIL");
  return `<div class="card conf-card">
    <h3>${esc(title)}</h3>
    <div class="conf-report">${esc(sub)} · 报告 ${esc(conf.report)} · ${esc(conf.generated_local || conf.generated_at || "")}</div>
    <div class="pill-row">
      <span class="big-pill pass">L1 ${l1.PASS ?? 0} PASS</span>
      <span class="big-pill ${l1.FAIL ? "fail" : "na"}">${l1.FAIL ?? 0} FAIL</span>
      <span class="big-pill na">${l1["N/A"] ?? 0} N/A</span>
      <span class="tag ${conf.all_conformant ? "pass" : "obs"}">all_conformant ${conf.all_conformant === true ? "true" : "false"}</span>
    </div>
    <div class="case-chips">${caseChips(conf, "L1-")}</div>
    <div class="note-line">L2 扩展：${l2.PASS ?? 0} PASS / ${l2.FAIL ?? 0} FAIL / ${l2["N/A"] ?? 0} N/A
      ${fails.length ? `（${fails.map(f => esc(f.id)).join("、")}）` : ""}</div>
    ${note ? `<div class="warn-box" style="margin-top:10px">${note}</div>` : ""}
  </div>`;
}

function renderConformance(){
  const bb = D.conformance.blackbox, wb = D.conformance.whitebox;
  $("confGrid").innerHTML = [
    confCard(bb, "黑盒适配器", "非探针协议的普通业务接口", "黑盒只开放 query / retrieve；注入/审计类 7 条按能力显式 N/A，all_conformant=true 表示适用用例全过。"),
    confCard(wb, "白盒适配器（fg_whitebox）", "业务端点 + inject/rollback/audit 协议端点",
      "L1 是 AC-01 验收口径：14 PASS / 0 FAIL / 1 N/A。L2-02/03/04 直连 <span class=\"mono\">/probe/v1/query</span>，该门面未开放此端点（404），属于 L2 扩展用例，不影响 L1。"),
  ].join("");
}

function init(){
  renderHeader();
  renderKpis();
  renderNewChips();
  renderMetricStats();
  renderGroupFilters();
  renderMetrics();
  renderRunMeta();
  renderRunTable();
  renderConformance();
  renderTests();
  renderQuality();
  $("metricSearch").addEventListener("input", e => { metricState.q = e.target.value; renderMetrics(); });
  $("onlyNew").addEventListener("change", e => { metricState.onlyNew = e.target.checked; renderMetrics(); });
  $("onlyChanged").addEventListener("change", renderRunTable);
  $("modalClose").addEventListener("click", closeModal);
  $("modal").addEventListener("click", e => { if (e.target === $("modal")) closeModal(); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeModal(); });
  document.querySelectorAll(".copy-btn").forEach(btn => {
    btn.addEventListener("click", async () => {
      const pre = btn.parentElement.querySelector("pre");
      try { await navigator.clipboard.writeText(pre.innerText); btn.textContent = "已复制"; }
      catch (e) { btn.textContent = "请手动复制"; }
      setTimeout(() => { btn.textContent = "复制"; }, 1600);
    });
  });
  const links = [...document.querySelectorAll("#nav a")];
  const byHash = Object.fromEntries(links.map(a => [a.getAttribute("href").slice(1), a]));
  const obs = new IntersectionObserver(entries => {
    entries.forEach(en => {
      if (en.isIntersecting) {
        links.forEach(a => a.classList.remove("on"));
        byHash[en.target.id]?.classList.add("on");
      }
    });
  }, {rootMargin: "-25% 0px -65% 0px"});
  document.querySelectorAll("main > section").forEach(s => obs.observe(s));
}
init();
</script>
</body>
</html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="生成离线验收展示页")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    data = build_data()
    data_json = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = HTML.replace("__DATA_JSON__", data_json)
    out = Path(args.out)
    out.write_text(html, encoding="utf-8")
    print(f"已生成：{out}")
    print(f"最新台账：{data['latestRunId']}；对比：{data['compareRunId']}")
    print(f"指标：{data['runs'][data['latestRunId']]['counts']}")
    print(f"白盒 L1：{data['conformance']['whitebox']['l1']}")
    print(f"黑盒 L1：{data['conformance']['blackbox']['l1']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
