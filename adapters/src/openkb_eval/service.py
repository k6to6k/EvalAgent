"""评测控制台服务（只读）。

设计原则
--------
1. **只读**：它不写任何文件，不重算指标，不调被测系统。看到的都是 `eval/` 与
   `adapters/` 里已经落盘的东西。
2. **零业务依赖**：只 import fastapi / uvicorn / pyyaml 与 `openkb_eval.core.registry`。
   不 import `openkb`（被测系统）——交付包不需要装被测系统就能起。
3. **只展示当下有的**：报告层是骨架，所以没有“生成报告”的按钮；智能体接口已移出，
   所以没有 `/agent/v1`。不做未来功能的空壳页面。

路由
----
    GET /ui                          单页控制台（web/console.html）
    GET /api/overview                汇总
    GET /api/runs                    RUN 列表
    GET /api/runs/{run_id}           单份 RUN 全量
    GET /api/runs/{run_id}/cases     逐题明细（分页）
    GET /api/adapters                适配器清单（读 adapter.yaml）
    GET /api/catalog                 指标目录（26 项定义）
    GET /api/conformance             一致性报告列表与最近摘要
    GET /api/health                  自检
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

ROOT = Path(os.environ.get("OPENKB_EVAL_ROOT") or Path(__file__).resolve().parents[2])
RUNS = ROOT / "eval" / "runs"
DATASETS = ROOT / "eval" / "datasets"
CONFORMANCE = ROOT / "eval" / "conformance"
ADAPTERS = ROOT / "adapters"
WEB = Path(os.environ.get("OPENKB_WEB_DIR") or (ROOT / "web"))

app = FastAPI(title="OpenKB-Eval Console", version="0.3.0")


# ------------------------------------------------------------------ 读取工具
def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _runs() -> list[dict]:
    """所有 RUN，按时间倒序。文件名即 run_id。"""
    if not RUNS.is_dir():
        return []
    items = []
    for f in RUNS.glob("RUN-*.json"):
        d = _read_json(f)
        if not d:
            continue
        d["_file"] = f.name
        d["_has_cases"] = (f.with_suffix(".cases.jsonl")).is_file()
        items.append(d)
    items.sort(key=lambda x: (x.get("created_at") or "", x.get("run_id") or ""), reverse=True)
    return items


def _run_by_id(run_id: str) -> dict:
    p = RUNS / f"{run_id}.json"
    d = _read_json(p) if p.is_file() else None
    if not d:
        raise HTTPException(status_code=404, detail=f"找不到 RUN：{run_id}")
    d["_file"] = p.name
    d["_has_cases"] = p.with_suffix(".cases.jsonl").is_file()
    return d


def _adapters() -> list[dict]:
    """读 adapters/*/adapter.yaml 的元信息，不实例化适配器、不发请求。"""
    import yaml

    out = []
    if not ADAPTERS.is_dir():
        return out
    for d in sorted(ADAPTERS.iterdir()):
        cfg_file = d / "adapter.yaml"
        if not d.is_dir() or not cfg_file.is_file():
            continue
        try:
            cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001 - 一个坏 yaml 不该拖垮整个列表
            out.append({"dir": d.name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        modes = cfg.get("modes") or []
        probes = cfg.get("probes") or []
        out.append({
            "dir": d.name,
            "name": cfg.get("name") or d.name,
            "version": cfg.get("version"),
            "mode": modes[0] if modes else "",
            "modes": modes,
            "probes": probes,
            "base_url": cfg.get("base_url"),
            "retriever": (cfg.get("sut") or {}).get("retriever") or "",
            "retriever_note": (cfg.get("sut") or {}).get("retriever_note") or "",
            "config_path": str(cfg_file.relative_to(ROOT)).replace("\\", "/"),
        })
    return out


def _datasets() -> list[dict]:
    out = []
    if not DATASETS.is_dir():
        return out
    for d in sorted(DATASETS.iterdir()):
        if not d.is_dir():
            continue
        m = _read_json(d / "manifest.json") or {}
        n_cases = m.get("n_cases") or m.get("n") or 0
        if not n_cases and (d / "qa.jsonl").is_file():
            n_cases = len(_read_jsonl(d / "qa.jsonl"))
        out.append({
            "name": d.name,
            "n_cases": n_cases,
            "kb_version": m.get("kb_version") or "",
            "created_at": m.get("created_at") or "",
            "purpose": (m.get("purpose") or "")[:120],
        })
    return out


def _conformance() -> list[dict]:
    out = []
    if not CONFORMANCE.is_dir():
        return out
    for f in sorted(CONFORMANCE.glob("*.json"), reverse=True):
        d = _read_json(f)
        if not d:
            continue
        targets = d.get("targets") or []
        names = []
        for t in targets:
            target = t.get("target") or {}
            names.append(target.get("name") or target.get("kind") or "?")
        out.append({
            "file": f.name,
            "generated_at": d.get("generated_at") or "",
            "targets": names,
            "summary": d.get("summary") or {},
            "case_count": d.get("case_count"),
        })
    return out


# ------------------------------------------------------------------ 路由
@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "root": str(ROOT),
        "runs": len(_runs()),
        "adapters": len(_adapters()),
        "web": (WEB / "console.html").is_file(),
    }


@app.get("/api/overview")
def overview() -> dict:
    runs = _runs()
    adapters = _adapters()
    datasets = _datasets()
    conf = _conformance()

    latest = runs[0] if runs else {}
    kbs = {}
    for r in runs:
        kb = r.get("kb") or {}
        name = kb.get("name") or "?"
        cur = kbs.setdefault(name, {"name": name, "n_docs": kb.get("n_docs"),
                                    "n_chunks": kb.get("n_chunks"), "runs": 0})
        cur["runs"] += 1
        if not cur.get("n_docs") and kb.get("n_docs"):
            cur["n_docs"], cur["n_chunks"] = kb.get("n_docs"), kb.get("n_chunks")

    metrics = latest.get("metrics") or []
    computed = [m for m in metrics if m.get("value") is not None]

    return {
        "counts": {
            "runs": len(runs),
            "adapters": len(adapters),
            "datasets": len(datasets),
            "conformance_reports": len(conf),
            "metrics_total": len(metrics) if metrics else 0,
            "metrics_computed": len(computed),
        },
        "kbs": sorted(kbs.values(), key=lambda x: -x["runs"]),
        "latest_run": {
            "run_id": latest.get("run_id"),
            "created_at": latest.get("created_at"),
            "system": latest.get("system") or {},
            "dataset": (latest.get("dataset") or {}).get("path"),
            "n": latest.get("n"),
            "counts": latest.get("counts") or {},
        },
        "adapters": adapters,
        "datasets": datasets,
        "conformance_latest": conf[0] if conf else None,
    }


@app.get("/api/runs")
def list_runs(limit: int = Query(50, ge=1, le=500)) -> dict:
    runs = _runs()[:limit]
    items = []
    for r in runs:
        metrics = r.get("metrics") or []
        items.append({
            "run_id": r.get("run_id"),
            "created_at": r.get("created_at"),
            "kb": (r.get("kb") or {}).get("name"),
            "dataset": Path((r.get("dataset") or {}).get("path") or "").name,
            "system": r.get("system") or {},
            "n": r.get("n"),
            "counts": r.get("counts") or {},
            "has_cases": r.get("_has_cases"),
            "has_value": sum(1 for m in metrics if m.get("value") is not None),
        })
    return {"items": items, "total": len(items)}


def _metric_view(metric: dict) -> dict:
    """给指标记录补前端读的老字段名，**只作用于接口出参**，不改 RUN 文件。

    记录的事实源是引擎形状（``metric_id`` / ``requirement_id`` / ``status`` /
    ``sample`` / ``confidence_interval``）；控制台前端读的是 ``mid`` / ``light`` /
    ``n`` / ``na_reason``。两套名字在这里一次对齐，新旧 RUN 走同一条渲染路径。

    编号列按**合同条目**展示（M1-06），计算项名（``metric_code``）另留一份，
    这样 M1-06 下的 8 项在界面上是 8 行、同一个编号，不会看成一堆陌生英文。
    """
    view = dict(metric)
    code = metric.get("metric_id") or metric.get("mid")
    view["metric_code"] = code
    view["mid"] = metric.get("requirement_id") or code
    view["light"] = metric.get("status") or metric.get("light") or "na"
    sample = metric.get("sample") or {}
    view["n"] = sample.get("valid_count", metric.get("n"))
    view["na_reason"] = (metric.get("reason") if metric.get("value") is None
                         else metric.get("na_reason"))
    view["light_reason"] = metric.get("reason") or metric.get("light_reason")
    return view


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict:
    r = _run_by_id(run_id)
    r.pop("_file", None)
    if isinstance(r.get("metrics"), list):
        r["metrics"] = [_metric_view(m) for m in r["metrics"] if isinstance(m, dict)]
    return r


@app.get("/api/runs/{run_id}/cases")
def get_cases(run_id: str, offset: int = Query(0, ge=0),
              limit: int = Query(50, ge=1, le=500)) -> dict:
    _run_by_id(run_id)  # 校验存在
    rows = _read_jsonl(RUNS / f"{run_id}.cases.jsonl")
    if not rows:
        raise HTTPException(status_code=404, detail=f"{run_id} 没有逐题明细（cases.jsonl）")
    return {"total": len(rows), "offset": offset, "items": rows[offset:offset + limit]}


@app.get("/api/adapters")
def list_adapters() -> dict:
    return {"items": _adapters()}


@app.get("/api/catalog")
def catalog() -> dict:
    """指标目录：**一行 = 引擎的一个计算项**（``metric_id``），带合同条目。

    编号、名称、层级、依赖探针、执行档位全部来自 ``core/registry.py``（指标引擎
    的清单），不在本层另立一份。同一合同条目下有多项时（M1-06 的 8 项），
    ``mid`` 会重复出现——这正是"一个条目、多个可算项"的真实结构。
    """
    try:
        from openkb_eval.core.registry import default_registry
        from openkb_eval.metrics.catalog import get_definition
    except Exception as exc:  # noqa: BLE001 - 交付包里没装 src 时应给可读错误
        raise HTTPException(status_code=503,
                            detail=f"读不到指标目录（src 未在路径内）：{exc}") from exc

    profile_text = {
        "detector": "需检测器",
        "semantic": "需裁判",
        "research": "仅研究观测",
        "feedback": "一期不做",
        "deterministic": "",
    }
    items = []
    for entry in default_registry().entries:
        definition = get_definition(entry.code)
        items.append({
            "mid": entry.requirement_id,
            "code": entry.code,
            "name": definition.name,
            "unit": definition.unit,
            "tier": entry.layer,
            "probes": list(entry.probes),
            "fields": [],
            "profile": entry.execution_profile,
            "observable": entry.execution_profile in {"detector", "semantic", "research"},
            "deferred": profile_text.get(entry.execution_profile, ""),
            "dependent_on": entry.dependency_reason,
        })
    return {"items": items, "total": len(items)}


@app.get("/api/conformance")
def conformance() -> dict:
    reports = _conformance()
    latest = None
    if reports:
        latest = _read_json(CONFORMANCE / reports[0]["file"])
    return {"items": reports, "latest": latest}


# 兼容旧调用：run_all.py 的健康检查打的是 /ui/api/overview。
# 保留这组别名，避免为了换个前端去改外部脚本。
@app.get("/ui/api/overview")
def overview_alias() -> dict:
    return overview()


@app.get("/ui/api/runs")
def runs_alias(limit: int = Query(50, ge=1, le=500)) -> dict:
    return list_runs(limit)


@app.get("/ui")
def console() -> Any:
    page = WEB / "console.html"
    if not page.is_file():
        return JSONResponse(
            {"detail": f"控制台前端缺失：{page}", "hint": "确认 OPENKB_WEB_DIR 指向 web/ 目录"},
            status_code=503,
        )
    return FileResponse(page, media_type="text/html; charset=utf-8")


@app.get("/")
def index() -> Any:
    return console()
