"""`/agent/v1`：给智能体组的机器接口（评测侧，只读 + 提案/案例追加写）。

和 `/ui/api/*` 的区别：`/ui` 是给人看的控制台；`/agent/v1` 是给 EvalAgent 的
稳定契约。所有返回值都带 `schema_version` 或明确的 `available` / `reason`，
宁可说"没有数据"，也不返回一个默认值让 Agent 误判。

    GET  /agent/v1/manifest                 契约版本、工具白名单、指标目录、路径
    GET  /agent/v1/schemas[/{name}]         JSON Schema（proposal / case / snapshot / event…）
    GET  /agent/v1/status?kb=               快照/事件/提案/案例/周报计数
    GET  /agent/v1/capability?kb=           探针能力与 audit scopes
    GET  /agent/v1/snapshots?kb=            指标快照（SNAP-…）
    GET  /agent/v1/snapshots/trend?kb=&metric_id=
    GET  /agent/v1/evidence?kb=&since=&until=  R5 归因证据包（不归因）
    GET  /agent/v1/changelog?kb=&since=&page=  被测系统变更日志
    GET  /agent/v1/datasets                 基线包与子集目录
    GET  /agent/v1/runs?kb=                 RUN 摘要
    GET  /agent/v1/proposals?status=&kb=    提案列表
    POST /agent/v1/proposals                起草提案（pending，不生效）
    GET  /agent/v1/proposals/{id}           提案全文
    POST /agent/v1/proposals/{id}/approve   人工批准（需 by）
    POST /agent/v1/proposals/{id}/reject    人工拒绝（需 by）
    POST /agent/v1/proposals/{id}/rollback  人工回滚（需 by）
    POST /agent/v1/proposals/{id}/verify    核对收益（verified / falsified / waiting）
    GET  /agent/v1/cases?kb=&q=&category=   归因案例检索
    POST /agent/v1/cases                    追加归因案例
    GET  /agent/v1/reports                  周报/归因报告列表
    GET  /agent/v1/reports/{name}           单份报告 JSON

鉴权：设置环境变量 `OPENKB_AGENT_TOKEN` 后，所有 `/agent/v1/*` 请求都要带
`Authorization: Bearer <token>`；不设置则沿用服务绑定地址（默认 127.0.0.1）的信任边界。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import config

EVAL_DIR = config.ROOT / "eval"
BENCH_DIR = config.ROOT / "benchmarks"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _home() -> Path:
    env = os.environ.get("OPENKB_AGENT_DIR", "").strip()
    return Path(env) if env else EVAL_DIR


def _json(payload: Any, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code,
                        headers={"Cache-Control": "no-store"})


def _guard(request: Request) -> None:
    token = os.environ.get("OPENKB_AGENT_TOKEN", "").strip()
    if not token:
        return
    if request.headers.get("authorization", "") != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="缺少或错误的 /agent/v1 令牌")


router = APIRouter(prefix="/agent/v1", tags=["agent"], dependencies=[Depends(_guard)])


def _fail(exc: BaseException) -> JSONResponse:
    problems = getattr(exc, "problems", None) or []
    return _json({"ok": False, "detail": str(exc), "problems": problems}, status_code=400)


# ---------------------------------------------------------------- 契约
@router.get("/manifest")
def manifest() -> JSONResponse:
    from openkb_eval.agent.contract import manifest as build

    return _json(build(_home()))


@router.get("/schemas")
def schemas() -> JSONResponse:
    from openkb_eval.agent.schemas import schema, schema_names

    return _json({name: schema(name) for name in schema_names()})


@router.get("/schemas/{name}")
def one_schema(name: str) -> JSONResponse:
    from openkb_eval.agent.schemas import schema

    try:
        return _json(schema(name))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/status")
def status(kb: str = Query("")) -> JSONResponse:
    from openkb_eval.agent.status import status as build

    return _json(build(kb, home=_home()))


# ---------------------------------------------------------------- 能力 / 快照
@router.get("/capability")
def capability(kb: str = Query("")) -> JSONResponse:
    from . import kbstore, probe

    name = kb or str((config.load().get("probe") or {}).get("kb") or "")
    if not name:
        return _json({"ok": False, "detail": "需要 kb（服务端 probe.kb 也未配置）",
                      "available": False}, status_code=400)
    try:
        instance = kbstore.get_kb(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _json({"kb": name, "capability": probe.capability_data(instance)})


@router.get("/snapshots")
def snapshots(kb: str = Query(...), metric_id: str = Query(""),
              since: str = Query(""), limit: int = Query(200, ge=1, le=5000)) -> JSONResponse:
    from openkb_eval.report import snapshot

    rows = snapshot.read(kb, home=_home(), metric_id=metric_id, since=since, limit=limit)
    path = _home() / "snapshots" / f"{kb}.jsonl"
    payload = {
        "kb": kb,
        "available": bool(rows),
        "items": rows,
        "metrics": snapshot.metric_ids(kb, home=_home()),
        "path": str(path).replace("\\", "/"),
    }
    if not rows:
        payload["reason"] = ("没有快照：先 `openkb-eval snapshot export --runs-dir eval/runs`，"
                             "或检查 kb 名与 metric_id 是否正确")
    return _json(payload)


@router.get("/snapshots/trend")
def snapshot_trend(kb: str = Query(...), metric_id: str = Query(...)) -> JSONResponse:
    from openkb_eval.report import snapshot

    result = snapshot.trend(kb, metric_id, home=_home())
    if not result.get("available"):
        result["reason"] = "该指标没有可用的快照（可能从未跑过，或只有 N/A 记录）"
    return _json(result)


@router.get("/evidence")
def evidence(kb: str = Query(...), since: str = Query(""), until: str = Query(""),
             metric_ids: str = Query("")) -> JSONResponse:
    from openkb_eval.report import r5_rootcause

    wanted = [m.strip() for m in metric_ids.split(",") if m.strip()]
    report = r5_rootcause.build(kb, home=_home(), since=since, until=until,
                                metric_ids=wanted)
    return _json(report)


@router.get("/changelog")
def changelog(kb: str = Query(...), since: str = Query(""),
              page: int = Query(1, ge=1), page_size: int = Query(200, ge=1, le=500)) -> JSONResponse:
    from . import changelog as changelog_module

    if since and changelog_module.parse_ts(since) is None:
        raise HTTPException(status_code=400, detail="since 必须是 ISO 8601 时间戳")
    items, total = changelog_module.read(kb, since=since or None, page=page,
                                         page_size=page_size)
    return _json({
        "kb": kb,
        "available": bool(items),
        "items": items,
        "pagination": {"page": page, "page_size": page_size, "total": total},
        "schema_version": changelog_module.SCHEMA_VERSION,
        "retention_days": changelog_module.RETENTION_DAYS,
        "path": str(changelog_module.path_for(kb)).replace("\\", "/"),
        "reason": None if items else "窗口内没有变更事件（不等于没有变更：检查 since/库名）",
    })


@router.get("/metric-changes")
def metric_changes(kb: str = Query(...), since: str = Query(""),
                   limit: int = Query(50, ge=1, le=500)) -> JSONResponse:
    """评测端指标变化日志（`MCH-…`）：知识库写入之后，指标比上一次 RUN 变了多少。"""
    from openkb_eval.report.metric_log import log_dir_for, parse_ts, read_log

    if since and parse_ts(since) is None:
        raise HTTPException(status_code=400, detail="since 必须是 ISO 8601 时间戳")
    out_dir = _home() / "benchmarks"
    rows = read_log(kb, out_dir=out_dir, since=since, limit=limit)
    root = log_dir_for(out_dir)
    return _json({
        "kb": kb,
        "available": bool(rows),
        "items": rows,
        "path": str(root / f"{kb}.jsonl").replace("\\", "/"),
        "reason": None if rows else (
            "还没有指标变化记录：同一 (kb, adapter, benchmark 名称+版本) 至少需要两轮 "
            "`bench run`；指标没变且窗口内没有写入时不写"),
    })


# ---------------------------------------------------------------- 数据集 / RUN
@router.get("/datasets")
def datasets() -> JSONResponse:
    from openkb_eval.datasets.subset import list_subsets
    from openkb_eval.datasets.validator import BenchmarkError, load_benchmark

    items: list[dict] = []
    if BENCH_DIR.is_dir():
        for path in sorted(p for p in BENCH_DIR.iterdir() if p.is_dir()):
            if not (path / "manifest.json").is_file():
                continue
            try:
                items.append(load_benchmark(path).summary())
            except BenchmarkError as exc:
                items.append({"name": path.name, "error": str(exc)})
    return _json({"benchmarks": items,
                  "subsets": list_subsets(_home() / "subsets"),
                  "benchmarks_dir": str(BENCH_DIR).replace("\\", "/"),
                  "subsets_dir": str(_home() / "subsets").replace("\\", "/")})


@router.get("/runs")
def runs(kb: str = Query(""), limit: int = Query(50, ge=1, le=500)) -> JSONResponse:
    root = _home() / "runs"
    items: list[dict] = []
    if root.is_dir():
        for path in sorted(root.glob("RUN-*.json"), reverse=True):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            name = str((run.get("kb") or {}).get("name") or "")
            if kb and name != kb:
                continue
            counts = run.get("counts") or {}
            items.append({
                "run_id": run.get("run_id") or path.stem,
                "created_at": run.get("created_at"),
                "kb": name,
                "n": run.get("n"),
                "dataset_sha256": (run.get("dataset") or {}).get("sha256"),
                "versions": run.get("versions") or {},
                "by_light": counts.get("by_light") or {},
                "computed": counts.get("computed"),
                "na": counts.get("na"),
                "path": str(path).replace("\\", "/"),
            })
            if len(items) >= limit:
                break
    return _json({"available": bool(items), "items": items,
                  "reason": None if items else "eval/runs 下没有匹配的 RUN"})


@router.get("/runs/{run_id}")
def run_detail(run_id: str) -> JSONResponse:
    if not re.match(r"^RUN-\d{8}-\d{4}$", run_id):
        raise HTTPException(status_code=404, detail=f"非法 RUN 编号：{run_id!r}")
    path = _home() / "runs" / f"{run_id}.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"RUN 不存在：{run_id}")
    try:
        return _json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"RUN 读不出来：{exc}") from exc


# ---------------------------------------------------------------- 提案
@router.get("/proposals")
def proposals(status: str = Query(""), kb: str = Query(""),
              limit: int = Query(100, ge=1, le=1000)) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    items = store.list_proposals(home=_home(), status=status, kb=kb, limit=limit)
    return _json({"items": items, "stats": store.stats(home=_home())})


@router.post("/proposals")
async def draft_proposal(request: Request, kb: str = Query("")) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return _json({"ok": False, "detail": f"请求体不是合法 JSON：{exc}"}, status_code=400)
    try:
        proposal = store.draft(payload, home=_home(), kb=kb)
    except (store.ProposalError, ValueError) as exc:
        return _fail(exc)
    return _json({"ok": True, "proposal_id": proposal["proposal_id"],
                  "status": proposal["status"], "flags": proposal.get("flags") or [],
                  "path": str(_home() / "proposals" / "inbox" /
                              f"{proposal['proposal_id']}.json").replace("\\", "/")},
                 status_code=201)


@router.get("/proposals/{proposal_id}")
def proposal_detail(proposal_id: str) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    try:
        return _json(store.get(proposal_id, home=_home()))
    except store.ProposalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except store.ProposalError as exc:
        return _fail(exc)


@router.post("/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, request: Request) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    body = await _body(request)
    try:
        item = store.approve(proposal_id, by=str(body.get("by") or ""),
                             note=str(body.get("note") or ""),
                             force=bool(body.get("force")), home=_home())
    except store.ProposalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (store.ProposalError, ValueError) as exc:
        return _fail(exc)
    return _json({"proposal_id": item["proposal_id"], "status": item["status"],
                  "approved_by": item["approved_by"],
                  "applied_change_id": item["applied_change_id"]})


@router.post("/proposals/{proposal_id}/reject")
async def reject(proposal_id: str, request: Request) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    body = await _body(request)
    try:
        item = store.reject(proposal_id, by=str(body.get("by") or ""),
                            note=str(body.get("note") or ""), home=_home())
    except store.ProposalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (store.ProposalError, ValueError) as exc:
        return _fail(exc)
    return _json({"proposal_id": item["proposal_id"], "status": item["status"]})


@router.post("/proposals/{proposal_id}/rollback")
async def rollback(proposal_id: str, request: Request) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    body = await _body(request)
    try:
        item = store.rollback(proposal_id, by=str(body.get("by") or ""),
                              note=str(body.get("note") or ""), home=_home())
    except store.ProposalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (store.ProposalError, ValueError) as exc:
        return _fail(exc)
    return _json({"proposal_id": item["proposal_id"], "status": item["status"]})


@router.post("/proposals/{proposal_id}/verify")
def verify(proposal_id: str) -> JSONResponse:
    from openkb_eval.evolve import proposals as store

    try:
        result = store.verify(proposal_id, home=_home())
    except store.ProposalNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (store.ProposalError, ValueError) as exc:
        return _fail(exc)
    result.pop("proposal", None)
    return _json(result)


# ---------------------------------------------------------------- 案例
@router.get("/cases")
def cases(kb: str = Query(""), q: str = Query(""), category: str = Query(""),
          metric: str = Query(""), rule: str = Query(""),
          limit: int = Query(20, ge=1, le=500)) -> JSONResponse:
    from openkb_eval.evolve import cases as store

    rows = store.search(home=_home(), kb=kb, query=q, category=category,
                        metric=metric, rule=rule, limit=limit)
    return _json({"items": rows, "stats": store.stats(home=_home()),
                  "reason": None if rows else "没有命中历史案例"})


@router.post("/cases")
async def add_case(request: Request, kb: str = Query("")) -> JSONResponse:
    from openkb_eval.evolve import cases as store

    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return _json({"ok": False, "detail": f"请求体不是合法 JSON：{exc}"}, status_code=400)
    try:
        case = store.add(payload, home=_home(), kb=kb)
    except ValueError as exc:
        return _json({"ok": False, "detail": str(exc)}, status_code=400)
    return _json({"ok": True, "case_id": case["case_id"], "outcome": case.get("outcome")},
                 status_code=201)


# ---------------------------------------------------------------- 报告
@router.get("/reports")
def reports(kind: str = Query("", pattern="^(r2|r5)?$")) -> JSONResponse:
    root = _home() / "reports"
    items: list[dict] = []
    if root.is_dir():
        for path in sorted(root.glob("*.json")):
            stem = path.stem.lower()
            if kind and not stem.startswith(kind):
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items.append({
                "name": path.name,
                "kind": "r2" if stem.startswith("r2") else "r5",
                "created_at": payload.get("created_at"),
                "kb": payload.get("kb"),
                "summary": _report_summary(payload),
            })
    return _json({"items": items, "dir": str(root).replace("\\", "/"),
                  "reason": None if items else "reports/ 下还没有报告"})


def _report_summary(payload: dict) -> dict:
    if "changed" in payload:
        return {"counts": payload.get("counts"),
                "changed": len(payload.get("changed") or [])}
    return {"week": payload.get("week"), "counts": payload.get("counts"),
            "degraded": payload.get("degraded") or []}


@router.get("/reports/{name}")
def report_detail(name: str) -> JSONResponse:
    if not _SAFE_NAME.match(name):
        raise HTTPException(status_code=404, detail=f"非法报告名 {name!r}")
    root = (_home() / "reports").resolve()
    path = (root / name).resolve()
    if root not in path.parents or not path.is_file() or path.suffix != ".json":
        raise HTTPException(status_code=404, detail=f"报告不存在：{name}")
    try:
        return _json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"报告读不出来：{exc}") from exc


async def _body(request: Request) -> dict:
    """POST 体：空体当 {}；非对象直接 400。"""
    raw = await request.body()
    if not raw:
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"请求体不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return payload
