"""报告中心的本地控制台 API 与 /reports 页面。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from .pipeline.evidence import ResultStore, default_report_store_path
from .report import center
from .report import export as exporter
from .report.gate import build_gate

ROOT = Path(os.environ.get("OPENKB_EVAL_ROOT") or Path(__file__).resolve().parents[2])
WEB = Path(os.environ.get("OPENKB_WEB_DIR") or (ROOT / "web"))
router = APIRouter()


class GenerateBody(BaseModel):
    kind: str
    batch: str
    extra: dict[str, Any] | None = None


class GateBody(BaseModel):
    batch: str
    level: str | None = None
    targets: dict[str, Any] | None = None
    baseline_batch: str | None = None
    required_codes: list[str] | None = None
    max_regression: float = 0.0
    change: str | None = None
    command: str | None = None


class DeriveBody(BaseModel):
    source: str
    confirmed: list[str]
    review: dict[str, Any] | None = None


def _store_path() -> Path:
    path = Path(default_report_store_path())
    return path if path.is_absolute() else ROOT / path


def _store() -> ResultStore:
    path = _store_path()
    if not path.is_file():
        raise HTTPException(
            404,
            f"报告档案不存在：{path}。先运行一次评测（默认写 eval/report_store.db）。",
        )
    return ResultStore(path)


def _trouble(exc: Exception) -> HTTPException:
    if isinstance(exc, center.NoAnomaly):
        return HTTPException(409, str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (ValueError, TypeError, OSError)):
        return HTTPException(400, str(exc))
    raise exc


@router.get("/ui/api/reports/overview")
def report_overview(tested_system: str = "") -> dict[str, Any]:
    store = _store()
    params: dict[str, Any] = {}
    if tested_system:
        params["tested_system"] = tested_system
    try:
        docs = center.reports(store, params)
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    cards = []
    for kind, title in center.TITLES.items():
        selected = [doc for doc in docs if doc["type"] == kind]
        cards.append(dict(
            type=kind,
            title=title,
            count=len(selected),
            latest=center.brief(selected[0]) if selected else None,
        ))
    return dict(cards=cards)


@router.get("/ui/api/report-batches")
def report_batches() -> dict[str, Any]:
    store = _store()
    run_ids = store.batch_run_ids() if hasattr(store, "batch_run_ids") else {}
    items = []
    for run in store.runs():
        scope = run.get("scope") or {}
        items.append(dict(
            batch_id=run.get("batch_id"),
            run_id=run_ids.get(run.get("batch_id")),
            task_id=scope.get("task_id"),
            track=scope.get("track"),
            adapter_id=scope.get("adapter_id"),
            tested_system=scope.get("tested_system"),
            status=run.get("status"),
            started_at=run.get("started_at"),
            finished_at=run.get("finished_at"),
            results=len(run.get("results") or []),
            evidence=len(run.get("evidence") or []),
        ))
    items.sort(key=lambda item: item.get("finished_at") or "", reverse=True)
    return dict(items=items)


@router.post("/ui/api/reports/generate")
def report_generate(body: GenerateBody) -> dict[str, Any]:
    store = _store()
    try:
        doc = center.generate(store, body.kind, body.batch, body.extra or {})
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    return dict(
        id=doc["id"], type=doc["type"], status=doc.get("status"),
        summary=doc.get("summary"), metric_rows=len(doc.get("metric_rows") or []),
    )


@router.post("/ui/api/reports/gate")
def report_gate(body: GateBody) -> dict[str, Any]:
    store = _store()
    try:
        gate, baseline = build_gate(
            store, body.batch,
            required_codes=set(body.required_codes) if body.required_codes else None,
            level=body.level,
            targets=body.targets or {},
            baseline_batch=body.baseline_batch or None,
            max_regression=body.max_regression,
        )
        command = body.command or (
            f"python -m openkb_eval report center gate --batch {body.batch}"
        )
        doc = center.gate_report(
            store, body.batch, gate, int(gate.get("exit_code", 1)), baseline,
            body.change or None, command,
        )
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    return dict(
        id=doc["id"], type=doc["type"], summary=doc.get("summary"),
        gate_status=gate.get("status"), exit_code=gate.get("exit_code"),
        blocks=len((doc.get("gate") or {}).get("blocking_reasons") or []),
    )


@router.post("/ui/api/reports/derive")
def report_derive(body: DeriveBody) -> dict[str, Any]:
    store = _store()
    try:
        doc = center.derive(store, body.source, body.confirmed, body.review)
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    return dict(
        id=doc["id"], type=doc["type"], status=doc.get("status"),
        summary=doc.get("summary"), source_report_id=body.source,
    )


@router.get("/ui/api/reports")
def report_list(
    report_type: str = Query("", alias="type"),
    tested_system: str = "",
) -> dict[str, Any]:
    store = _store()
    params: dict[str, Any] = {}
    if report_type:
        params["type"] = report_type
    if tested_system:
        params["tested_system"] = tested_system
    try:
        docs = center.reports(store, params)
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    return dict(items=[center.brief(doc) for doc in docs])


@router.get("/ui/api/reports/{rid}/export")
def report_download(rid: str, format: str = "markdown") -> Response:
    store = _store()
    try:
        doc = center.read(store, rid)
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc
    if format == "markdown":
        raw, media, suffix = (
            exporter.render(doc, "markdown"), "text/markdown; charset=utf-8", ".md"
        )
    elif format == "json":
        raw = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
        media, suffix = "application/json", ".json"
    elif format == "pdf":
        try:
            raw = exporter.render(doc, "pdf")
        except ImportError as exc:
            raise HTTPException(400, f"PDF 导出需要可选依赖：{exc}") from exc
        media, suffix = "application/pdf", ".pdf"
    else:
        raise HTTPException(400, "仅支持 markdown、json 或 pdf")
    return Response(
        content=raw,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{doc["id"]}{suffix}"'},
    )


@router.get("/ui/api/reports/{rid}")
def report_detail(rid: str) -> dict[str, Any]:
    store = _store()
    try:
        return center.read(store, rid)
    except Exception as exc:  # noqa: BLE001 - 给控制台可读的错误
        raise _trouble(exc) from exc


@router.get("/reports", include_in_schema=False)
def reports_page() -> FileResponse:
    page = WEB / "reports.html"
    if not page.is_file():
        raise HTTPException(404, "报告中心页面尚未安装")
    return FileResponse(page, media_type="text/html; charset=utf-8")
