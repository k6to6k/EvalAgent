"""评测控制台：把已完成的后端能力集中显示在一个页面里。

页面不造数、不缓存静态快照，所有内容都来自本进程真实能拿到的东西：

  GET  /ui                             控制台页面（web/index.html）
  GET  /ui/assets/{file}               前端静态资源（app.css / app.js）
  GET  /ui/api/overview                服务 + 知识库 + 探针配置 + 最新评测产物摘要
  GET  /ui/api/conformance             一致性归档列表（带摘要）
  GET  /ui/api/conformance/{name}      单份归档全文（含逐条用例与证据）
  GET  /ui/api/runs                    RUN 指标记录列表
  GET  /ui/api/runs/{run_id}           单份 RUN 全文
  GET  /ui/api/blackbox                黑盒体检结果（eval/blackbox）
  GET  /ui/api/results                 基线评测结果（eval/results）
  GET  /ui/api/kb/{name}/chunks        分页浏览块（直接读 jsonl，不加载向量）
  GET  /ui/api/kb/{name}/qa            分页浏览评测题
  ANY  /ui/api/probe/{probe}           代理 /probe/v1/*（服务端注入令牌，浏览器不碰密钥）
  POST /ui/api/adapters/probe          适配器连通性测试（只读 GET；仅回环 HTTP / 全局 HTTPS）

探针代理走 `httpx.ASGITransport` 直连本应用的 ASGI 栈，因此浏览器看到的包络与
直接调 `/probe/v1/*` 完全一致：同样过鉴权、版本校验、错误处理器，只是拿不到令牌。
写探针（inject / rollback）的 `auth_token` 也由服务端补，前端只提交文档与标签。
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from . import __version__, changelog, config, kbstore

EVAL_DIR = config.ROOT / "eval"
WEB_DIR = config.ROOT / "web"

router = APIRouter(tags=["console"], include_in_schema=False)

# 只允许"看起来像归档文件"的名字：显式白名单，不靠 .. 过滤。
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROBES = {"query", "retrieve", "audit", "inject", "rollback"}
_ADAPTER_PROBE_TIMEOUT_S = 3.0
_ADAPTER_PROBE_CONNECT_TIMEOUT_S = 2.0
_ADAPTER_PROBE_MAX_BYTES = 256 * 1024


# ---------------------------------------------------------------- 小工具
def _json(payload: Any, status_code: int = 200) -> JSONResponse:
    """控制台数据全部实时读盘/读进程，禁止浏览器缓存旧数字。"""
    return JSONResponse(payload, status_code=status_code,
                        headers={"Cache-Control": "no-store"})


def _load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _files(sub: str, prefix: str = "", suffix: str = ".json") -> list[Path]:
    root = EVAL_DIR / sub
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir()
                   if p.is_file() and p.suffix == suffix and p.name.startswith(prefix)),
                  key=lambda p: p.name, reverse=True)


def _safe_artifact(sub: str, name: str) -> Path:
    """归档文件名严进：白名单正则 + 解析后必须仍在该目录内。"""
    if not _SAFE_NAME.match(name):
        raise HTTPException(status_code=404, detail=f"非法归档名 {name!r}")
    root = (EVAL_DIR / sub).resolve()
    path = (root / name).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail=f"归档不存在：{name}")
    return path


def _kb_root(name: str) -> Path:
    if name not in kbstore.list_kbs():
        raise HTTPException(status_code=404, detail=f"未知知识库 {name!r}")
    return config.KB_DIR / name


def _kb_meta(name: str) -> dict:
    root = _kb_root(name)
    meta: dict = {}
    mp = root / "meta.json"
    if mp.exists():
        try:
            meta = _load_json(mp)
        except (OSError, json.JSONDecodeError):
            meta = {}
    return {
        "name": name,
        "title": meta.get("title", ""),
        "lang": meta.get("lang", ""),
        "n_docs": meta.get("n_docs"),
        "n_chunks": meta.get("n_chunks"),
        "n_qa": meta.get("n_qa"),
        "embed_model": (meta.get("embed_model_local") or meta.get("embed_model") or ""),
        "embedding_dim": meta.get("embedding_dim"),
        "chunk_size": meta.get("chunk_size"),
        "chunk_overlap": meta.get("chunk_overlap"),
        "origin": meta.get("origin", ""),
        "created_at": meta.get("created_at", ""),
        "license": ((meta.get("sources") or [{}])[0] or {}).get("license", ""),
        "vectors_ready": (root / "vectors.npy").exists(),
    }


def _jsonl_page(path: Path, offset: int, limit: int) -> list[dict]:
    """按行分页，不把大库整个读进内存（chunks.jsonl 有 10 万行）。"""
    rows: list[dict] = []
    if not path.is_file():
        return rows
    with path.open("r", encoding="utf-8") as f:
        for i, line in enumerate(f):
            if i < offset:
                continue
            if len(rows) >= limit:
                break
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _conformance_summary(path: Path) -> dict:
    doc = _load_json(path)
    targets = []
    for t in doc.get("targets") or []:
        target = t.get("target") or {}
        capability = t.get("capability") or {}
        extra = capability.get("extra") or {}
        targets.append({
            "name": target.get("name", ""),
            "kind": target.get("kind", ""),
            "probe_version": capability.get("probe_version", ""),
            "probes": capability.get("probes", []),
            "modes": capability.get("modes", []),
            "fields": capability.get("fields", {}),
            "audit_scopes_detail": extra.get("audit_scopes_detail", {}),
            "na_metrics": len(capability.get("na_metrics") or {}),
            "reachable_metrics": len(capability.get("reachable_metrics") or []),
            "counts": t.get("counts", {}),
            "l1": (t.get("l1") or {}).get("counts", {}),
            "l2": (t.get("l2") or {}).get("counts", {}),
            "l1_conformant": (t.get("l1") or {}).get("conformant"),
            "conformant": t.get("conformant"),
            "duration_s": t.get("duration_s"),
            "defects": len(t.get("defects") or []),
            "interrupted": t.get("interrupted", False),
        })
    return {
        "file": path.name,
        "generated_at": doc.get("generated_at", ""),
        "probe_version": doc.get("probe_version", ""),
        "case_count": doc.get("case_count"),
        "extended_case_count": doc.get("extended_case_count"),
        "targets": targets,
    }


def _run_summary(path: Path) -> dict:
    doc = _load_json(path)
    metrics = doc.get("metrics") or []
    lights: dict[str, int] = {}
    for m in metrics:
        key = m.get("light") or "na"
        lights[key] = lights.get(key, 0) + 1
    # 一个编号下可能挂着多项拆解（M1-06 有 8 项）。列表里同时报"编号数"与
    # "计算项数"，否则 38 项在总览上永远只显示成 23。
    n_components = sum(len(m.get("components") or []) for m in metrics)
    return {
        "file": path.name,
        "run_id": doc.get("run_id", path.stem),
        "created_at": doc.get("created_at", ""),
        "kb": (doc.get("kb") or {}).get("name", ""),
        "n": doc.get("n"),
        "n_metrics": len(metrics),
        "n_components": n_components or len(metrics),
        "lights": lights,
        "system": (doc.get("system") or {}).get("name", ""),
    }


def _blackbox_summary(path: Path) -> dict:
    doc = _load_json(path)
    checks = doc.get("checks") or {}
    passed = sum(int(v.get("pass") or 0) for v in checks.values())
    failed = sum(int(v.get("fail") or 0) for v in checks.values())
    return {
        "file": path.name,
        "name": doc.get("name", ""),
        "target": doc.get("target", ""),
        "url": doc.get("url", ""),
        "created_at": doc.get("created_at", ""),
        "checks": checks,
        "passed": passed,
        "failed": failed,
        "latency_ms": doc.get("latency_ms") or {},
        "samples": doc.get("samples"),
        "keyword_hit": doc.get("keyword_hit"),
        "throttled": doc.get("throttled"),
    }


def _result_summary(path: Path) -> dict:
    doc = _load_json(path)
    summary = doc.get("summary") or {}
    return {
        "file": path.name,
        "tag": summary.get("tag", ""),
        "kb": summary.get("kb", ""),
        "retriever": summary.get("retriever", ""),
        "answer_mode": summary.get("answer_mode", ""),
        "top_k": summary.get("top_k"),
        "n": summary.get("n"),
        "timestamp": summary.get("timestamp", ""),
        "summary": summary,
    }


# ---------------------------------------------------------------- 页面与静态资源
@router.get("/ui", response_class=HTMLResponse)
def console_page() -> HTMLResponse:
    page = WEB_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="控制台页面缺失：web/index.html")
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@router.get("/ui/assets/{filename}")
def console_asset(filename: str) -> FileResponse:
    if not _SAFE_NAME.match(filename) or filename.startswith("."):
        raise HTTPException(status_code=404, detail="非法资源名")
    path = (WEB_DIR / "assets" / filename).resolve()
    if (WEB_DIR / "assets").resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail=f"资源不存在：{filename}")
    if filename.endswith(".css"):
        media = "text/css; charset=utf-8"
    elif filename.endswith(".js"):
        media = "application/javascript; charset=utf-8"
    else:
        media = "application/octet-stream"
    return FileResponse(path, media_type=media)


# ---------------------------------------------------------------- 数据接口
@router.get("/ui/api/overview")
def overview() -> JSONResponse:
    probe = config.load().get("probe") or {}
    inject = probe.get("inject") or {}
    kbs = []
    for name in kbstore.list_kbs():
        try:
            kbs.append(_kb_meta(name))
        except HTTPException:
            continue

    conformance = [_conformance_summary(p) for p in _files("conformance", "conformance_")]
    # mock 是固定测试替身，不代表被测服务的能力。归档按文件名倒序时，如果最近一次
    # 跑的是 `--targets mock`，总览就会把 mock 的能力当成服务的能力展示
    # （典型症状：`extraction` 明明已实现，页面却标"未实现"）。
    # 排序稳定，同组内仍按时间倒序。
    conformance.sort(key=lambda c: all(t.get("name") == "mock" for t in c.get("targets") or []))
    runs = [_run_summary(p) for p in _files("runs", "RUN-")]
    blackbox = [_blackbox_summary(p) for p in _files("blackbox")]
    results = [_result_summary(p) for p in _files("results")]

    return _json({
        "service": {"name": "OpenKB", "version": __version__},
        "probe": {
            "enabled": bool(probe.get("enabled", True)),
            "version": probe.get("version", ""),
            "default_kb": probe.get("kb", ""),
            "top_k": probe.get("top_k"),
            "retriever": probe.get("retriever", ""),
            "audit_scopes": probe.get("audit_scopes", []),
            "inject_enabled": bool(inject.get("enabled", False)),
            "token_required": bool(probe.get("token")),
            "inject_token_required": bool(inject.get("token") or probe.get("token")),
            "retrievers": list(kbstore.RETRIEVERS),
        },
        "kbs": kbs,
        "changelog": _changelog_status(str(probe.get("kb") or "")),
        "conformance": conformance,
        "runs": runs,
        "blackbox": blackbox,
        "results": results,
    })


def _changelog_status(kb: str) -> dict:
    try:
        return {
            "persistent": True,
            "schema_version": changelog.SCHEMA_VERSION,
            "retention_days": changelog.RETENTION_DAYS,
            "events": changelog.count(kb) if kb else 0,
            "path": str(changelog.path_for(kb)).replace("\\", "/") if kb else "",
        }
    except OSError as exc:  # 目录不可读也不影响总览
        return {"persistent": True, "events": None, "error": str(exc)}


@router.get("/ui/api/changelog")
def changelog_events(kb: str = Query(""), since: str = Query(""), op: str = Query(""),
                     page: int = Query(1, ge=1),
                     page_size: int = Query(100, ge=1, le=500)) -> JSONResponse:
    probe = config.load().get("probe") or {}
    name = kb or str(probe.get("kb") or "")
    if name not in kbstore.list_kbs():
        raise HTTPException(status_code=404, detail=f"未知知识库 {name!r}")
    if op and op not in changelog.EVENT_CLASSES:
        raise HTTPException(status_code=400, detail=f"未知事件类型 {op!r}")
    if since and changelog.parse_ts(since) is None:
        raise HTTPException(status_code=400, detail="since 必须是 ISO 8601 时间戳")
    events = changelog.read_all(name, since=since or None, ops=(op,) if op else None)
    total = len(events)
    start = (page - 1) * page_size
    return _json({
        "kb": name,
        "events": events[start:start + page_size],
        "pagination": {"page": page, "page_size": page_size, "total": total},
        "available_ops": list(changelog.EVENT_CLASSES),
        "persistent": True,
        "schema_version": changelog.SCHEMA_VERSION,
        "retention_days": changelog.RETENTION_DAYS,
        "path": str(changelog.path_for(name)).replace("\\", "/"),
    })


@router.get("/ui/api/metrics")
def metric_changes(kb: str = Query(""), since: str = Query(""),
                   limit: int = Query(50, ge=1, le=500)) -> JSONResponse:
    """指标变化日志（评测端）：知识库写入之后，指标比上一次 RUN 变了多少。"""
    from openkb_eval.report.metric_log import _parse, log_dir_for, read_log

    probe = config.load().get("probe") or {}
    name = kb or str(probe.get("kb") or "")
    if since and _parse(since) is None:
        raise HTTPException(status_code=400, detail="since 必须是 ISO 8601 时间戳")
    out_dir = EVAL_DIR / "benchmarks"
    rows = read_log(name, out_dir=out_dir, since=since, limit=limit)
    root = log_dir_for(out_dir)
    kbs = sorted(p.stem for p in root.glob("*.jsonl")) if root.is_dir() else []
    payload = {
        "kb": name,
        "available": bool(rows),
        "items": rows,
        "kbs": kbs,
        "path": str(root / f"{name}.jsonl").replace("\\", "/"),
    }
    if not rows:
        payload["reason"] = ("还没有指标变化记录：同一 (kb, adapter, benchmark 名称+版本) 至少需要"
                             "两轮 `bench run`；指标没变且窗口内没有写入时不写")
    return _json(payload)


@router.get("/ui/api/algorithms")
def algorithms() -> JSONResponse:
    """指标算法自省：把**真正参与计算的函数源码**交给前端。

    为什么不自页面写公式：公式一旦与实现脱节，读者会被误导（L1-07 那类
    "声明与实现漂移"就是教训）。这里用 `inspect.getsource` 直接取计算函数，
    前端展示的"算法"与 RUN 里跑的算法逐字相同。openkb_eval 只依赖 numpy，
    部署环境装了 numpy 就能自省。
    """
    import importlib
    import inspect

    from openkb_eval.core.registry import METRIC_CATALOG
    from openkb_eval.metrics.extended.mapping import _BY_SEMANTIC, EXTENDED_BY_MID

    def resolve(entrypoint: str):
        mod, _, fn = entrypoint.rpartition(".")
        # mapping 里的 "native.*" 指的是原生通道，实现实际住在 metrics/qa.py
        candidates = [f"openkb_eval.metrics.extended.{mod}", f"openkb_eval.metrics.{mod}"]
        if mod == "native":
            candidates.append("openkb_eval.metrics.qa")
        for name in candidates:
            try:
                module = importlib.import_module(name)
            except ImportError:
                continue
            func = getattr(module, fn, None)
            if func is not None:
                return module, func
        return None, None

    def describe_func(semantic: str, func) -> dict:  # noqa: ANN001 - inspect 目标
        source = inspect.getsource(func)
        doc = inspect.getdoc(func) or ""
        qualified = f"{func.__module__}.{func.__qualname__}"
        return {
            "semantic": semantic,
            "entrypoint": qualified,
            # mapping 里的短名（如 extraction.compute_*），用于同编号内归并；
            # entrypoint 是解析后的全名，给前端展示。两者分开存，比短名才有意义。
            "ref": qualified,
            "module": func.__module__,
            "function": func.__qualname__,
            "summary": doc.split("\n\n")[0] if doc else source.splitlines()[0].strip("# "),
            "lines": len(source.splitlines()),
            "source": source,
        }

    def describe(semantic: str, entrypoint: str) -> dict:
        module, func = resolve(entrypoint)
        if func is None:
            return {"semantic": semantic, "entrypoint": entrypoint, "ref": entrypoint,
                    "error": "未找到实现（映射表与代码脱节，应修复 mapping）"}
        info = describe_func(semantic, func)
        info["ref"] = entrypoint   # 归并用 mapping 里的短名
        return info

    # 最新一次 RUN：把"算法"和"上次实际算出的值"放在一起看
    latest: dict = {}
    latest_meta: dict = {}
    run_files = _files("runs", "RUN-")
    if run_files:
        run = _load_json(run_files[0])
        latest_meta = {"run_id": run.get("run_id"), "created_at": run.get("created_at")}
        for item in run.get("metrics") or []:
            latest[str(item.get("mid"))] = {
                "value": item.get("value"), "n": item.get("n"),
                "direction": item.get("direction"), "target": item.get("target"),
                "light": item.get("light"),
            }

    metrics: list[dict] = []
    for spec in METRIC_CATALOG:
        semantics = EXTENDED_BY_MID.get(spec.mid) or []
        components: list[dict] = []
        # 去重只在**同一个编号内**：M1-06 的 8 个语义共用 compute_extraction_quality，
        # 源码带一份就够。跨编号不能共用——M1-01..M1-04 都用 compute_recall，
        # 全局去重会让 M1-02 起拿不到组件，落到"未映射"兜底（踩过）。
        seen_functions: set[str] = set()
        for semantic in semantics:
            mapping = _BY_SEMANTIC.get(semantic)
            if mapping is None:
                continue
            entrypoint = mapping.entrypoint
            if entrypoint in seen_functions:
                for comp in components:
                    if comp.get("ref") == entrypoint:
                        comp.setdefault("semantics", []).append(semantic)
                continue
            seen_functions.add(entrypoint)
            components.append(describe(semantic, entrypoint))
        if not components:
            # P-01..P-03（探针延迟）不走指标内核：p95 由 BaseAdapter.stats 现算。
            if spec.mid.startswith("P-"):
                probes_base = importlib.import_module("openkb_eval.probes.base")
                components.append(describe_func(
                    "probe_latency", probes_base.BaseAdapter.stats))
            else:
                components.append({"semantic": spec.mid, "entrypoint": "",
                                   "summary": spec.deferred or "该编号未映射到计算函数",
                                   "source": None})
        metrics.append({
            "mid": spec.mid,
            "name": spec.name,
            "tier": spec.tier,
            "probes": list(spec.probes),
            "latest": latest.get(spec.mid),
            "components": components,
        })

    bench_functions = []
    for name in ("recall_at_k", "ndcg_at_k", "mrr_at_k", "hit_at_k", "bootstrap_ci"):
        try:
            module = importlib.import_module("openkb_eval.metrics.retrieval")
            func = getattr(module, name, None)
            if func is None:
                module = importlib.import_module("openkb_eval.metrics.stats")
                func = getattr(module, name, None)
        except ImportError:
            func = None
        if func is None:
            continue
        source = inspect.getsource(func)
        doc = inspect.getdoc(func) or ""
        bench_functions.append({
            "name": name,
            "module": func.__module__,
            "summary": doc.split("\n\n")[0] if doc else "",
            "lines": len(source.splitlines()),
            "source": source,
        })

    return _json({
        "latest_run": latest_meta,
        "metrics": metrics,
        "bench": {"module": "openkb_eval.metrics.retrieval", "functions": bench_functions},
    })


@router.get("/ui/api/slo")
def slo_status() -> JSONResponse:
    """最近一次适配器基准 vs SLO 基线：不达标/回归超过 15% 直接标红。"""
    from openkb_eval.probes.slo import REGRESSION_LIMIT, THRESHOLDS, evaluate

    bench_dir = EVAL_DIR / "benchmarks"
    baseline_path = bench_dir / "slo_baseline.json"
    files = sorted(bench_dir.glob("adapters_*.json")) if bench_dir.is_dir() else []
    if not baseline_path.is_file() or not files:
        return _json({
            "available": False,
            "reason": ("还没有 SLO 基线或基准产物：先跑 "
                       "python scripts/slo_check.py --update-baseline"),
            "thresholds": THRESHOLDS,
            "regression_limit": REGRESSION_LIMIT,
        })
    baseline = _load_json(baseline_path)
    latest = max(files, key=lambda item: item.stat().st_mtime)
    doc = _load_json(latest)
    report = evaluate(doc.get("results") or {}, baseline)
    return _json({
        "available": True,
        "ok": report["ok"],
        "failed": len(report["failed"]),
        "checks": report["checks"],
        "baseline_file": baseline_path.name,
        "results_file": latest.name,
        "ts": doc.get("ts", ""),
        "thresholds": THRESHOLDS,
        "regression_limit": REGRESSION_LIMIT,
        "checked_at": report["checked_at"],
    })


@router.get("/ui/api/conformance")
def conformance_list() -> JSONResponse:
    return _json({"items": [_conformance_summary(p) for p in _files("conformance", "conformance_")]})


@router.get("/ui/api/conformance/{name}")
def conformance_detail(name: str) -> JSONResponse:
    path = _safe_artifact("conformance", name)
    return _json(_load_json(path))


@router.get("/ui/api/runs")
def runs_list() -> JSONResponse:
    return _json({"items": [_run_summary(p) for p in _files("runs", "RUN-")]})


@router.get("/ui/api/runs/{run_id}")
def run_detail(run_id: str) -> JSONResponse:
    name = run_id if run_id.endswith(".json") else f"{run_id}.json"
    path = _safe_artifact("runs", name)
    return _json(_load_json(path))


@router.get("/ui/api/blackbox")
def blackbox_list() -> JSONResponse:
    return _json({"items": [_blackbox_summary(p) for p in _files("blackbox")]})


@router.get("/ui/api/results")
def results_list() -> JSONResponse:
    return _json({"items": [_result_summary(p) for p in _files("results")]})


@router.get("/ui/api/kb/{name}/chunks")
def kb_chunks(name: str, offset: int = 0, limit: int = Query(10, ge=1, le=100)) -> JSONResponse:
    root = _kb_root(name)
    meta = _kb_meta(name)
    rows = _jsonl_page(root / "chunks.jsonl", max(0, offset), limit)
    return _json({"total": meta.get("n_chunks"), "offset": offset, "limit": limit, "chunks": rows})


@router.get("/ui/api/kb/{name}/qa")
def kb_qa(name: str, offset: int = 0, limit: int = Query(10, ge=1, le=100)) -> JSONResponse:
    root = _kb_root(name)
    meta = _kb_meta(name)
    rows = _jsonl_page(root / "qa.jsonl", max(0, offset), limit)
    return _json({"total": meta.get("n_qa"), "offset": offset, "limit": limit, "qa": rows})


# ---------------------------------------------------------------- 适配器连通性测试
class _AdapterProbeRequest(BaseModel):
    base_url: str = Field(min_length=1, max_length=2048,
                          description="适配器 Base URL；远程目标须为 HTTPS，HTTP 仅允许本机回环")
    token: str | None = Field(default=None, max_length=4096,
                              description="可选访问令牌；仅用于本次探测，不回显、不落盘")


def _probe_addresses(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """解析主机并返回去重后的 IP；解析失败一律拒绝，不把可疑主机名交给 HTTP 客户端。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"base_url 主机无法解析：{host}") from exc
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise HTTPException(status_code=400, detail=f"base_url 主机无法解析：{host}")
    return addresses


def _check_probe_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address, scheme: str,
) -> None:
    """SSRF 护栏：只放行回环（测试/本地探针）与 HTTPS 的全局单播地址。

    私有网段、链路本地（含云元数据 169.254.169.254）、组播、保留地址一律拒绝；
    明文 HTTP 仅允许回环，与《管理端接口设计说明书》本地 ``127.0.0.1`` 的约定一致。
    """
    if address.is_loopback:
        return
    if scheme == "http":
        raise HTTPException(status_code=400,
                            detail="远程适配器必须使用 HTTPS；HTTP 仅允许本机回环地址")
    if address.is_global:
        return
    raise HTTPException(status_code=400, detail=f"拒绝访问受限网络地址：{address}")


def _validate_adapter_probe_url(base_url: str) -> str:
    """校验并规范化 base_url；不解析、不跟随任何重定向。"""
    raw = (base_url or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="base_url 不能为空")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in raw):
        raise HTTPException(status_code=400, detail="base_url 不允许包含空白或控制字符")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"base_url 非法：{exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="base_url 仅支持 http/https 协议")
    if parts.username is not None or parts.password is not None:
        raise HTTPException(status_code=400, detail="base_url 不允许携带用户名或密码")
    if parts.query or parts.fragment:
        raise HTTPException(status_code=400, detail="base_url 不允许携带查询参数或片段")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise HTTPException(status_code=400, detail="base_url 缺少主机名")
    if port is not None and not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="base_url 端口非法")
    addresses = _probe_addresses(host, port or (443 if scheme == "https" else 80))
    for address in addresses:
        _check_probe_address(address, scheme)
    host_in_url = f"[{host}]" if ":" in host else host
    netloc = host_in_url if port is None else f"{host_in_url}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "", "", ""))


def _envelope_message(payload: Any) -> str:
    """只摘取错误包络的可读消息；不返回完整响应体，避免泄露令牌/正文。"""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "symbol"):
            value = error.get(key)
            if value:
                return str(value)[:300]
        if error:
            return json.dumps(error, ensure_ascii=False)[:300]
    elif error:
        return str(error)[:300]
    for key in ("message", "detail"):
        value = payload.get(key)
        if value:
            return str(value)[:300]
    return ""


def _adapter_probe_failure(exc: Exception, started: float) -> JSONResponse:
    latency_ms = int((time.perf_counter() - started) * 1000)
    timed_out = isinstance(exc, httpx.TimeoutException)
    kind = "timeout" if timed_out else "network"
    hint = ("连接适配器超时：请检查地址、端口、网络策略或服务负载"
            if timed_out else
            "无法连接适配器：连接被拒绝或网络不可达；请检查地址、端口与服务是否已启动")
    return _json({
        "reachable": False,
        "status": None,
        "is_json": False,
        "kind": kind,
        "hint": hint,
        "error_message": str(exc)[:300],
        "latency_ms": latency_ms,
    })


@router.post("/ui/api/adapters/probe")
def adapter_probe(body: _AdapterProbeRequest) -> JSONResponse:
    """「测试连通」：对适配器地址做一次只读 GET，返回可达性、状态与排障提示。

    只取响应头与必要片段，不返回令牌、不回显请求体；不跟随重定向、不读取环境代理。
    服务端错误包络（HTTP 200 + ``ok:false``）必须显式报错，不能只看状态码。
    """
    url = _validate_adapter_probe_url(body.base_url)
    headers = {"Accept": "application/json, */*;q=0.1",
               "User-Agent": "openkb-console-adapter-probe/1.0"}
    if body.token:
        headers["Authorization"] = f"Bearer {body.token}"

    started = time.perf_counter()
    try:
        timeout = httpx.Timeout(_ADAPTER_PROBE_TIMEOUT_S,
                                connect=_ADAPTER_PROBE_CONNECT_TIMEOUT_S)
        with httpx.Client(timeout=timeout, follow_redirects=False,
                          trust_env=False) as client:
            with client.stream("GET", url, headers=headers) as resp:
                status = resp.status_code
                body_bytes = bytearray()
                too_large = False
                for chunk in resp.iter_bytes():
                    if len(body_bytes) + len(chunk) > _ADAPTER_PROBE_MAX_BYTES:
                        body_bytes.extend(chunk[:_ADAPTER_PROBE_MAX_BYTES - len(body_bytes)])
                        too_large = True
                        break
                    body_bytes.extend(chunk)
    except httpx.HTTPError as exc:
        return _adapter_probe_failure(exc, started)

    latency_ms = int((time.perf_counter() - started) * 1000)
    if 300 <= status < 400:
        return _json({
            "reachable": True,
            "status": status,
            "is_json": False,
            "kind": "redirect",
            "hint": "服务可达，但返回重定向；出于 SSRF 防护未跟随重定向，请直接填写最终地址",
            "latency_ms": latency_ms,
        })
    if too_large:
        return _json({
            "reachable": True,
            "status": status,
            "is_json": False,
            "kind": "response_too_large",
            "hint": f"服务可达，但响应体超过 {_ADAPTER_PROBE_MAX_BYTES // 1024} KiB 上限，已截断",
            "latency_ms": latency_ms,
        })

    payload: Any = None
    is_json = False
    try:
        payload = json.loads(bytes(body_bytes).decode("utf-8"))
        is_json = True
    except (UnicodeDecodeError, json.JSONDecodeError):
        is_json = False
    error_message = _envelope_message(payload) if is_json else ""

    if status >= 400:
        if status == 401:
            kind = "auth"
            hint = "服务可达，但需要鉴权（HTTP 401）：请检查访问令牌或鉴权配置"
        elif status == 403:
            kind = "auth"
            hint = "服务可达，但鉴权被拒绝（HTTP 403）：请检查令牌权限"
        elif status == 404:
            kind = "path"
            hint = "服务可达，但接口路径不存在（HTTP 404）：请确认 base_url 是否缺少 /api/v1 前缀"
        elif status == 429:
            kind = "quota"
            hint = "服务可达，但触发限流（HTTP 429）：请稍后重试或检查配额"
        elif status >= 500:
            kind = "server"
            hint = f"服务可达，但服务端异常（HTTP {status}）：请检查被测适配器/下游服务日志"
        else:
            kind = "client"
            hint = f"服务可达，但请求被拒绝（HTTP {status}）：请检查 base_url 与接入配置"
        return _json({
            "reachable": True,
            "status": status,
            "is_json": is_json,
            "kind": kind,
            "hint": hint,
            "error_message": error_message,
            "latency_ms": latency_ms,
        })

    if is_json and isinstance(payload, dict) and payload.get("ok") is False:
        error = payload.get("error")
        code = str(error.get("code")) if isinstance(error, dict) else ""
        message = error_message or "服务返回 ok=false 错误包络"
        hint = f"服务可达，但返回错误包络（ok=false）：{message}"
        if code == "3001":
            hint += "；疑似鉴权失败，请检查令牌"
        return _json({
            "reachable": True,
            "status": status,
            "is_json": True,
            "kind": "error_envelope",
            "hint": hint,
            "error_message": message,
            "latency_ms": latency_ms,
        })

    if is_json and isinstance(payload, dict) and payload.get("ok") is True:
        hint = "连通正常：服务返回成功包络（ok=true）"
        kind = "ok"
    elif is_json:
        hint = "连通正常：服务返回合法 JSON"
        kind = "ok"
    else:
        hint = f"服务可达并返回 HTTP {status}，但响应不是合法 JSON；请确认 base_url 是否指向接口地址"
        kind = "non_json"
    return _json({
        "reachable": True,
        "status": status,
        "is_json": is_json,
        "kind": kind,
        "hint": hint,
        "latency_ms": latency_ms,
    })


# ---------------------------------------------------------------- 探针代理
def _probe_token() -> str:
    """所有探针共用的 Bearer 令牌；inject 的专用令牌走请求体的 auth_token。"""
    return (config.load().get("probe") or {}).get("token") or ""


def _inject_token() -> str:
    cfg = config.load().get("probe") or {}
    return (cfg.get("inject") or {}).get("token") or cfg.get("token") or ""


@router.api_route("/ui/api/probe/{probe}", methods=["GET", "POST"])
async def probe_proxy(probe: str, request: Request) -> Response:
    """把浏览器的请求原样送进本应用的 /probe/v1，令牌在服务端加。

    走 ASGITransport 而不是回环 HTTP：不依赖监听端口、不会有额外网络跳，
    但经过的仍是完整中间件与异常处理器，包络与真实客户端一致。
    """
    if probe == "capability":
        method, path, payload = "GET", "/probe/v1/capability", None
    elif probe in _PROBES:
        # 接口表 2026-11-07：回滚端点是 /inject/rollback；旧 /inject:rollback 仍兼容
        endpoint = "/probe/v1/inject/rollback" if probe == "rollback" else f"/probe/v1/{probe}"
        method, path, payload = "POST", endpoint, await request.body()
    else:
        raise HTTPException(status_code=404, detail=f"未知探针 {probe!r}")

    headers = {"content-type": "application/json"}
    token = _probe_token()
    if token:
        headers["authorization"] = f"Bearer {token}"
    for name in ("x-openkb-kb", "x-probe-version", "x-inject-env"):
        value = request.headers.get(name)
        if value:
            headers[name] = value

    if probe == "inject":
        headers.setdefault("x-inject-env", "test")
        try:
            body = json.loads(payload or b"{}")
        except json.JSONDecodeError:
            body = None
        if isinstance(body, dict):
            body.setdefault("auth_token", _inject_token())
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

    transport = httpx.ASGITransport(app=request.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://console") as client:
            resp = await client.request(method, path, content=payload, headers=headers)
    except httpx.HTTPError as exc:  # pragma: no cover - 同进程调用极少失败
        return _json({"detail": f"控制台无法调用探针：{exc}"}, status_code=502)

    return Response(content=resp.content, status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"))
