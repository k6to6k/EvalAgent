"""通用 Eval Provider：把任意已适配知识库系统接入 EvalAgent 的三接口。

边界：
- 不在本模块写目标系统分支；目标差异只来自 profile 中的 adapter/dataset/report
  路径；
- Metric 接口只读取 ``eval/report_store.db`` 中已有评测结果，不重算指标、不造值；
- Dataset 目录从评测数据集文件推导；本模块不代理或执行探针。Agent 直接复用
  ``adapters/fg-whitebox/adapter.yaml``。

启动：
    python -m openkb_eval.eval_provider --profile config/eval_provider.fastgpt.yaml --port 8900

Agent 三接口：
    GET  /api/v1/datasets/catalog
    POST /api/v1/tasks/create
    GET  /api/v1/tasks/{task_id}/detail
    GET  /api/v1/metrics/{metric_id}/detail
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sqlite3
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from openkb_eval.evolve.metric_ids import KNOWN_METRICS, to_code

REPO_ROOT = Path(__file__).resolve().parents[2]
_METRIC_GROUPS = {
    "retrieval_qa": {
        "QA-D1", "QA-D2", "QA-D3", "QA-D7",
    },
}
_SECURITY_DATASETS = {"SEC-D1", "SEC-D2", "SEC-D3", "SEC-D4", "SEC-D5"}


@dataclass(frozen=True)
class EvalProviderProfile:
    target_id: str
    adapter_id: str
    track: str
    dataset_dir: Path
    report_store: Path
    dataset_file: str = "qa.jsonl"

    @property
    def dataset_path(self) -> Path:
        return self.dataset_dir / self.dataset_file

    @property
    def dataset_version(self) -> str:
        return hashlib.sha256(self.dataset_path.read_bytes()).hexdigest()[:16]


@dataclass
class _ProviderTask:
    task_id: str
    request_body: dict[str, Any]
    metric_id: str
    dataset_id: str
    dataset_version: str
    trigger_level: str
    batch_id: str
    result: dict[str, Any]
    source_batch_id: str = ""


def _resolve_path(raw: str | Path) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else REPO_ROOT / path


def load_profile(path: str | Path) -> EvalProviderProfile:
    profile_path = Path(path)
    if not profile_path.is_absolute():
        profile_path = REPO_ROOT / profile_path
    config = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
    if not isinstance(config, dict):
        raise ValueError("Eval Provider profile 必须是 YAML 对象")
    target_id = str(config.get("target_id") or "").strip()
    adapter_id = str(config.get("adapter_id") or "").strip()
    track = str(config.get("track") or "").strip().upper()
    dataset_dir = config.get("dataset_dir")
    report_store = config.get("report_store")
    if not target_id or not adapter_id or track not in {"PUBLIC", "PRIVATE"}:
        raise ValueError("profile 需要 target_id、adapter_id 和 PUBLIC/PRIVATE track")
    if not dataset_dir or not report_store:
        raise ValueError("profile 需要 dataset_dir 和 report_store")
    return EvalProviderProfile(
        target_id=target_id,
        adapter_id=adapter_id,
        track=track,
        dataset_dir=_resolve_path(dataset_dir),
        report_store=_resolve_path(report_store),
        dataset_file=str(config.get("dataset_file") or "qa.jsonl"),
    )


def _request_id(request: Request) -> str:
    return str(request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex}")


def _error(code: str, message: str, request_id: str, status: int = 400,
           details: list[dict[str, Any]] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
                "details": details or [],
            }
        },
    )


def _dataset_group(dataset_id: str) -> str:
    if dataset_id in _METRIC_GROUPS["retrieval_qa"]:
        return "retrieval_qa"
    if dataset_id in _SECURITY_DATASETS or dataset_id.startswith("SEC-"):
        return "security"
    return "quality"


def _track_fallback(dataset_id: str) -> str:
    return "PRIVATE" if dataset_id in _SECURITY_DATASETS else "PUBLIC"


class EvalProvider:
    """Profile 驱动的通用 provider；所有目标差异来自输入数据。"""

    def __init__(self, profile: EvalProviderProfile) -> None:
        self.profile = profile
        self.dataset_path = profile.dataset_path
        if not self.dataset_path.is_file():
            raise FileNotFoundError(f"dataset file not found: {self.dataset_path}")
        if not profile.report_store.is_file():
            raise FileNotFoundError(f"report store not found: {profile.report_store}")
        self.dataset_version = profile.dataset_version
        self.dataset_rows = [
            json.loads(line)
            for line in self.dataset_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.rows_by_dataset: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.dataset_rows:
            dataset_id = str(row.get("dataset_id") or "").strip()
            if dataset_id:
                self.rows_by_dataset[dataset_id].append(row)
        self._tasks: dict[str, _ProviderTask] = {}
        self._task_by_request: dict[str, str] = {}
        self._lock = threading.Lock()
        self._tracks = self._infer_tracks()

    # ---------------------------------------------------------------- catalog

    def _infer_tracks(self) -> dict[str, str]:
        tracks: dict[str, str] = {}
        for payload in self._iter_batches():
            for result in payload.get("results") or []:
                dataset_entries = result.get("datasets") or []
                if not isinstance(dataset_entries, list):
                    continue
                for entry in dataset_entries:
                    if not isinstance(entry, dict):
                        continue
                    dataset_id = str(entry.get("dataset_id") or "")
                    track = str(result.get("track") or "")
                    if dataset_id and track in {"PUBLIC", "PRIVATE"}:
                        tracks.setdefault(dataset_id, track)
        return tracks

    def _catalog_items(self) -> list[dict[str, Any]]:
        fields = sorted({
            key for rows in self.rows_by_dataset.values() for row in rows for key in row
        })
        items: list[dict[str, Any]] = []
        for dataset_id, rows in sorted(self.rows_by_dataset.items()):
            count = len(rows)
            track = self._tracks.get(dataset_id, _track_fallback(dataset_id))
            items.append({
                "dataset_id": dataset_id,
                "version": self.dataset_version,
                "name": f"{self.profile.dataset_file} / {dataset_id}",
                "track": track,
                "group": _dataset_group(dataset_id),
                "version_locked": True,
                "case_schema_ref": "openkb-eval/case/generic@1",
                "case_schema_provisioned": False,
                "case_schema_fields": fields,
                "sampling_constraints": {
                    "max_sample_size": max(count, 1),
                    "strategies": ["all", "first", "random"],
                    "require_role": "operator",
                },
                "access_boundary": {
                    "gold_visible_to": ["admin", "operator"],
                    "raw_sample_channel": "execution-chain-only",
                },
                "case_count": count,
            })
        return items

    def catalog(self, request: Request) -> JSONResponse:
        group = request.query_params.get("group")
        track = request.query_params.get("track")
        items = [
            item for item in self._catalog_items()
            if (not group or item["group"] == group)
            and (not track or item["track"] == track)
        ]
        return JSONResponse({
            "code": 0,
            "message": "ok",
            "data": {"items": items},
            "request_id": _request_id(request),
        })

    # ---------------------------------------------------------------- report data

    def _iter_batches(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.profile.report_store) as db:
            rows = db.execute(
                "SELECT batch_id, payload FROM eval_batches ORDER BY rowid DESC"
            ).fetchall()
        result = []
        for batch_id, raw in rows:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            payload["batch_id"] = str(payload.get("batch_id") or batch_id)
            result.append(payload)
        return result

    def _find_result(
        self, *, metric_id: str, dataset_id: str, dataset_version: str,
        trigger_level: str, sampling: dict[str, Any],
        source_batch_id: str | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        if sampling.get("strategy") != "all":
            return None
        if sampling.keys() - {"strategy"}:
            return None
        if dataset_id not in self.rows_by_dataset:
            return None
        for payload in self._iter_batches():
            candidate_batch_id = str(payload.get("batch_id") or "")
            if source_batch_id and candidate_batch_id != source_batch_id:
                continue
            for result in payload.get("results") or []:
                if not isinstance(result, dict):
                    continue
                if to_code(str(result.get("metric_id") or "")) != metric_id:
                    continue
                if result.get("adapter_id") != self.profile.adapter_id:
                    continue
                if result.get("tested_system") != self.profile.target_id:
                    continue
                if result.get("track") != self.profile.track:
                    continue
                datasets = result.get("datasets")
                if not isinstance(datasets, list) or len(datasets) != 1:
                    continue
                dataset = datasets[0] if isinstance(datasets[0], dict) else {}
                if (
                    dataset.get("dataset_id") != dataset_id
                    or dataset.get("version") != dataset_version
                    or dataset.get("sampling_strategy") != "all"
                    or dataset.get("selected_count") != len(self.rows_by_dataset[dataset_id])
                ):
                    continue
                provenance = result.get("provenance") or {}
                if provenance.get("trigger_level") != trigger_level:
                    continue
                return candidate_batch_id, result
        return None

    # ---------------------------------------------------------------- metric tasks

    def create_task(self, request: Request, body: dict[str, Any]) -> JSONResponse:
        request_id = _request_id(request)
        if not isinstance(body, dict):
            return _error("PROVIDER_REQUEST_INVALID", "请求体必须是 JSON 对象", request_id)

        adapter_id = str(body.get("adapter_id") or "")
        dataset_ids = body.get("dataset_ids")
        metric_ids = body.get("metric_ids") or []
        trigger = str(body.get("trigger_level") or "")
        diagnostic_id = str(body.get("diagnostic_id") or "").strip()
        requested_batch = body.get("source_batch_id")
        if requested_batch is not None and not isinstance(requested_batch, str):
            return _error("PROVIDER_SCOPE_INVALID", "source_batch_id 必须是字符串", request_id)
        requested_batch = str(requested_batch or "").strip() or None
        if requested_batch is not None and (
            len(requested_batch) > 128
            or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
                   for ch in requested_batch)
        ):
            return _error("PROVIDER_SCOPE_INVALID", "source_batch_id 格式无效", request_id)
        if adapter_id != self.profile.adapter_id:
            return _error(
                "PROVIDER_ADAPTER_MISMATCH",
                f"profile 只服务 adapter {self.profile.adapter_id}",
                request_id,
            )
        if not isinstance(dataset_ids, list) or len(dataset_ids) != 1:
            return _error("PROVIDER_SCOPE_INVALID", "一次只接受一个 dataset", request_id)
        dataset_id = str(dataset_ids[0] or "")
        versions = body.get("dataset_versions")
        versions = versions if isinstance(versions, dict) else {}
        dataset_version = str(
            versions.get(dataset_id) or self.dataset_version
        )
        if dataset_version != self.dataset_version:
            return _error(
                "PROVIDER_DATASET_VERSION_MISMATCH",
                "请求的数据集版本不是当前 profile 的数据集版本",
                request_id,
            )
        if len(metric_ids) != 1:
            return _error("PROVIDER_SCOPE_INVALID", "一次只接受一个 metric", request_id)
        metric_id = to_code(str(metric_ids[0] or ""))
        if metric_id not in KNOWN_METRICS:
            return _error("PROVIDER_METRIC_UNKNOWN", "未知指标标识", request_id)
        if trigger not in {"T0", "T1", "T2", "T3"}:
            return _error("PROVIDER_TRIGGER_INVALID", "trigger_level 无效", request_id)
        if not diagnostic_id:
            return _error("PROVIDER_DIAGNOSTIC_REQUIRED", "需要 diagnostic_id", request_id)

        sampling = body.get("sampling")
        if sampling is None:
            sampling = {"strategy": "all"}
        if not isinstance(sampling, dict) or sampling.get("strategy") != "all":
            return _error(
                "PROVIDER_SAMPLING_UNSUPPORTED",
                "当前 provider 只服务已存在的全量（sampling.strategy=all）正式结果",
                request_id,
            )

        found = self._find_result(
            metric_id=metric_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            trigger_level=trigger,
            sampling=sampling,
            source_batch_id=requested_batch,
        )
        if found is None:
            return _error(
                "PROVIDER_RESULT_NOT_FOUND",
                "report store 中没有匹配该 adapter/target/track/trigger/dataset/metric"
                + (f"/source_batch_id={requested_batch}" if requested_batch else "")
                + " 的结果",
                request_id, 404,
            )
        batch_id, stored = found
        # Same request body (including diagnostic_id) is idempotent; different
        # diagnostics get separate task ids but share the immutable stored result.
        idem = request.headers.get("Idempotency-Key") or ""
        cache_key = f"{idem}:{json.dumps(body, sort_keys=True, ensure_ascii=False)}"
        with self._lock:
            if cache_key in self._task_by_request:
                task = self._tasks[self._task_by_request[cache_key]]
            else:
                task_id = f"PROV-{uuid.uuid4().hex}"
                result = copy.deepcopy(stored)
                result["task_id"] = task_id
                result["diagnostic_id"] = diagnostic_id
                result.setdefault("source_batch_id", batch_id)
                provenance = dict(result.get("provenance") or {})
                if not str(provenance.get("material_origin") or "").strip():
                    provenance["material_origin"] = "registered_resources"
                result["provenance"] = provenance
                result.setdefault("diagnostics", {})
                result.setdefault("scoring_evidence_refs", [])
                task = _ProviderTask(
                    task_id=task_id,
                    request_body=copy.deepcopy(body),
                    metric_id=metric_id,
                    dataset_id=dataset_id,
                    dataset_version=dataset_version,
                    trigger_level=trigger,
                    batch_id=batch_id,
                    result=result,
                    source_batch_id=batch_id,
                )
                self._tasks[task_id] = task
                self._task_by_request[cache_key] = task_id
        return JSONResponse(
            status_code=202,
            content={
                "task_id": task.task_id,
                "status": "completed",
                "progress": 100,
                "report_ids": [],
                "report_status": "available",
            },
        )

    def task_detail(self, task_id: str) -> JSONResponse:
        task = self._tasks.get(task_id)
        if task is None:
            return _error("PROVIDER_TASK_NOT_FOUND", "任务不存在或已过期", task_id, 404)
        metric = task.result
        return JSONResponse({
            "task": {
                "id": task.task_id,
                "adapter_id": self.profile.adapter_id,
                "tested_system": self.profile.target_id,
                "dataset_ids": [task.dataset_id],
                "trigger_level": task.trigger_level,
                "status": "completed",
                "progress": 100,
                "source_batch_id": task.source_batch_id,
            },
            "metrics": [{
                "metric_id": task.metric_id,
                "metric_run_id": metric.get("metric_run_id"),
                "source_batch_id": task.batch_id,
                "dataset_ids": [task.dataset_id],
            }],
        })

    def metric_detail(self, metric_identifier: str, request: Request) -> JSONResponse:
        metric_id = to_code(metric_identifier)
        query = request.query_params
        task_id = str(query.get("task_id") or "")
        task = self._tasks.get(task_id)
        if task is None:
            return _error("PROVIDER_TASK_NOT_FOUND", "需要先创建任务", _request_id(request), 404)
        if task.metric_id != metric_id:
            return _error("PROVIDER_METRIC_MISMATCH", "指标与任务不一致", _request_id(request))
        if str(query.get("tested_system") or "") != self.profile.target_id:
            return _error("PROVIDER_TARGET_MISMATCH", "目标系统与 profile 不一致", _request_id(request))
        if query.get("adapter_id") and str(query["adapter_id"]) != self.profile.adapter_id:
            return _error("PROVIDER_ADAPTER_MISMATCH", "适配器与 profile 不一致", _request_id(request))
        if query.get("dataset_id") and str(query["dataset_id"]) != task.dataset_id:
            return _error("PROVIDER_DATASET_MISMATCH", "数据集与任务不一致", _request_id(request))
        return JSONResponse({"result": task.result})

    def metric_cases(self, metric_identifier: str) -> JSONResponse:
        to_code(metric_identifier)
        # The generic provider exposes aggregate stored results; per-case
        # details remain in the report store's evidence and are not synthesized.
        return JSONResponse({"items": [], "has_more": False})

def create_app(profile: EvalProviderProfile) -> FastAPI:
    provider = EvalProvider(profile)
    app = FastAPI(title="OpenKB-Eval Generic Eval Provider", version="1.0.0")
    app.state.provider = provider

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "provider": "openkb-eval-generic",
            "target_id": profile.target_id,
            "adapter_id": profile.adapter_id,
            "track": profile.track,
            "dataset_version": provider.dataset_version,
        }

    @app.get("/api/v1/datasets/catalog")
    async def catalog(request: Request) -> JSONResponse:
        return provider.catalog(request)

    @app.post("/api/v1/tasks/create")
    async def create_task(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON must use Agent error shape
            return _error("PROVIDER_REQUEST_INVALID", "请求体不是合法 JSON", _request_id(request))
        return provider.create_task(request, body)

    @app.get("/api/v1/tasks/{task_id}/detail")
    async def task_detail(task_id: str) -> JSONResponse:
        return provider.task_detail(task_id)

    @app.get("/api/v1/metrics/{metric_id}/detail")
    async def metric_detail(metric_id: str, request: Request) -> JSONResponse:
        return provider.metric_detail(metric_id, request)

    @app.get("/api/v1/metrics/{metric_id}/cases/list")
    async def metric_cases(metric_id: str) -> JSONResponse:
        return provider.metric_cases(metric_id)

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="通用 Eval Provider（EvalAgent 三接口）")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8900)
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    app = create_app(profile)
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["EvalProvider", "EvalProviderProfile", "create_app", "load_profile", "main"]
