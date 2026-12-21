"""评测相关HTTP接口：任务、指标、历史证据与明细导出，支持服务端资源装载。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
from dataclasses import replace
import json
import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from sqlite3 import Error as SQLiteError
from threading import Lock, Event
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import report_http
from demo_engine import DemoClient, demo_plan, synthetic_only

from openkb_eval.engine.runner import RunPlan, RunResult, run_batch, metric_run_key
from openkb_eval.engine.resources import ResourceCatalog
from openkb_eval.metrics.methodology import methodology
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.history import metric_cases, metric_trend
from openkb_eval.core.registry import default_registry
from openkb_eval.engine.scheduler import plan_for_level
from openkb_eval.engine.policy import validate_execution_policy
from openkb_eval.metrics.catalog import MetricDefinition, get_definition
from openkb_eval.report.pdf import render_pdf
from openkb_eval.report.redaction import redact_evidence
from openkb_eval.report.summary import render_markdown

Json = dict[str, Any]
PREFIX = "/api/v1"
MAX_BODY_BYTES = 8192


@dataclass(frozen=True)
class Download:
    content: bytes
    content_type: str
    filename: str


def now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def web_metric_id(metric: MetricDefinition) -> str:
    return metric.aliases[0] if metric.aliases else metric.code


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = [] if field is None else [{"field": field, "reason": message}]


def invalid(field: str, message: str) -> ApiError:
    return ApiError(400, "VALIDATION_ERROR", message, field)


def missing(message: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", message)


@dataclass
class Task:
    plan: RunPlan
    report_format: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: RunResult | None = None
    error: Json | None = None
    pause_requested: bool = False
    paused: bool = False
    resume_event: Event = field(default_factory=Event)
    logs: list[Json] = field(default_factory=list)
    cancelled: bool = False
    trigger_level: str = 'T0'
    probe_client: Any = None
    run_options: Json = field(default_factory=dict)
    metric_live: dict[str, Json] = field(default_factory=dict)
    completed_metrics: int = 0
    request_fingerprint: str | None = None
    report_id: str | None = None
    report_reason: str | None = None

    @property
    def status(self) -> str:
        if self.finished_at is not None:
            if self.result and self.result.status == 'partial':
                return 'partial'
            if self.error:
                return "failed"
            return "no_results" if self.result and self.result.status == "no_results" else "completed"
        if self.paused:
            return 'paused'
        if self.pause_requested:
            return 'pausing'
        return "queued" if self.started_at is None else "running"

    @property
    def duration_ms(self) -> int | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return round((self.finished_at - self.started_at).total_seconds() * 1000)

    def accepted(self) -> Json:
        done = self.completed_metrics
        fraction = sum((row.get('completed_cases', 0) / row['total_cases'])
                       for row in self.metric_live.values() if row.get('status') == 'running' and row.get('total_cases'))
        live_progress = min(99, round(100 * (done + fraction) / len(self.plan.metrics))) if self.plan.metrics else 0
        return {
            "task_id": self.plan.scope.task_id,
            "display_code": self.plan.scope.task_id.upper().replace("_", "-", 1),
            "status": self.status,
            "progress": {"queued": 0, "running": live_progress, 'paused': live_progress, 'pausing': live_progress,
                         "completed": 100, 'partial': 100, "failed": None, "no_results": 100}[
                self.status
            ],
            "batch_id": self.result.batch_id if self.result else None,
            "report_ids": [self.report_id] if self.report_id else [],
            "report_status": (
                "generated" if self.report_id else "failed" if self.report_reason
                else "not_generated" if self.finished_at else "pending"
            ),
            "report_reason": self.report_reason or (
                "评测未产生可关联的批次报告" if self.finished_at and not self.report_id else None
            ),
        }

    def detail(self) -> Json:
        rows = self.result.results if self.result else ()
        by_key = {row.get('metric_run_id') or metric_run_key(row['metric_id'], tuple(d['dataset_id'] for d in row['datasets'])): row for row in rows}
        metrics = []
        for request in self.plan.metrics:
            definition = get_definition(request.metric_id)
            key = metric_run_key(definition.code, request.dataset_ids)
            live = self.metric_live.get(key, {})
            row = by_key.get(key) or live.get('result')
            status = row['status'] if row else live.get('status', 'queued' if self.finished_at is None else self.status)
            if self.status == 'paused' and status == 'running':
                status = 'paused'
            metrics.append({
                'metric_run_id': key,
                "metric_id": web_metric_id(definition),
                'dataset_ids': list(request.dataset_ids),
                "name": definition.name,
                "status": status,
                "progress": 100 if row else min(99, round(100 * live.get('completed_cases', 0) / live['total_cases']))
                            if live.get('total_cases') else 0 if status == 'queued' else None,
                'completed_cases': live.get('completed_cases'), 'total_cases': live.get('total_cases'),
                'stage': live.get('stage'),
                "value": row["value"] if row else None,
                'sample': row.get('sample') if row else None,
                'coverage': row.get('coverage') if row else None,
                'execution_error_count': row.get('diagnostics', {}).get('execution_error_count', 0) if row else 0,
                "unit": definition.unit,
                "na_reason": row["reason"] if row and status == "na" else None,
                "error": {"message": row["reason"]} if row and status == "failed" else (
                    self.error if status == "failed" else None
                ),
            })
        counts = Counter(row["status"] for row in metrics)
        task = self.accepted()
        task.update(
            id=task.pop("task_id"),
            adapter_id=self.plan.scope.adapter_id,
            tested_system=self.plan.scope.tested_system,
            adapter_name=self.plan.scope.adapter_id,
            dataset_ids=[d.dataset_id for d in self.plan.datasets],
            trigger_level=self.trigger_level,
            trigger_source="manual",
            metric_counts={
                "completed": sum(counts[s] for s in ("observation", "green", "yellow", "red")),
                "running": counts["running"],
                "queued": counts["queued"],
                "pending": counts["pending"],
                "na": counts["na"],
                "failed": counts["failed"],
            },
            estimated_remaining_seconds=None,
            duration_ms=self.duration_ms,
            dataset_summary="、".join(f"{d.dataset_id} ({d.version})" for d in self.plan.datasets),
            created_at=timestamp(self.created_at),
            started_at=timestamp(self.started_at),
            finished_at=timestamp(self.finished_at),
            allowed_actions=['start'] if self.status in {'paused', 'pausing'} else
                            ['pause'] if self.status in {'running', 'queued'} else [],
        )
        return {
            "task": task,
            "stages": [{
                "name": "执行评测",
                "status": self.status,
                "started_at": timestamp(self.started_at),
                "finished_at": timestamp(self.finished_at),
                "duration_ms": self.duration_ms,
            }],
            "metrics": metrics,
            "measurable_matrix": [
                {
                    "metric_id": item["metric_id"],
                    "applicable": None if item['status'] in {'queued', 'running', 'paused', 'failed'} else item['status'] != 'na',
                    "reason": item.get('na_reason') or (item.get('error') or {}).get('message'),
                }
                for item in metrics
            ],
            "error": self.error,
            'logs': list(self.logs),
        }


class DemoTasks:
    def __init__(self, executor: ThreadPoolExecutor, store: ResultStore | None = None,
                 task_setup: Any = None, resources: ResourceCatalog | None = None,
                 operator: str | None = None) -> None:
        self.executor = executor
        self.lock = Lock()
        self.tasks: dict[str, Task] = {}
        self.archive_records: dict[str, Json] = {}
        self.deleted_ids: set[str] = set()
        self.operator = operator.strip() if operator else None
        self.request_keys: dict[str, tuple[str, str]] = {}
        self.store = store
        self.resources = resources
        self.task_setup = task_setup or (lambda task_id: (demo_plan(task_id), DemoClient(),
                                                        {'check_isolation': synthetic_only, 'material_origin': 'synthetic'}))
        if self.store:
            self.store.fail_export()
            for saved in self.store.tasks():
                summary = saved['task']
                if summary['status'] in {'queued', 'running', 'paused', 'pausing'}:
                    summary.update(status='failed', progress=None, allowed_actions=[],
                                   report_ids=[], report_status="not_generated",
                                   report_reason="评测中断，未生成批次报告")
                    saved['error'] = {'code': 'RUN_INTERRUPTED', 'message': '服务在任务结束前中断，须重新发起'}
                    for row in saved.get('metrics', []):
                        row.update(status='failed', progress=None, error=saved['error'])
                    self.store.save_task(summary['id'], saved)

    def log(self, task: Task, message: str, level: str = 'info') -> None:
        task.logs.append({'id': str(len(task.logs) + 1), 'at': timestamp(now()), 'level': level,
                          'stage': 'execution', 'message': message, 'trace_id': None, 'related': []})

    def persist(self, task: Task) -> None:
        if self.store:
            self.store.save_task(task.plan.scope.task_id, task.detail())

    def progress(self, task: Task, event: Json) -> None:
        with self.lock:
            key = event['metric_run_id']
            row = task.metric_live.setdefault(key, {})
            row.update({k: v for k, v in event.items() if k not in {'completed_metrics', 'total_metrics'}})
            row['status'] = 'completed' if event['stage'] == 'metric_done' else 'running'
            task.completed_metrics = event.get('completed_metrics', task.completed_metrics)
            if event['stage'] in {'metric', 'metric_done'}:
                self.log(task, ('开始指标 ' if event['stage'] == 'metric' else '结束指标 ') + event['metric_id'])
            self.persist(task)

    def control(self, task_id: str, action: str) -> Json:
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise missing('运行中的任务不存在；重启中断的任务需重新发起')
            if task.finished_at is not None or task.cancelled:
                raise ApiError(409, 'TASK_STATE_CONFLICT', '已结束或删除任务不允许暂停或开始')
            if action == 'pause':
                task.pause_requested = True
                task.resume_event.clear()
                self.log(task, '已受理暂停，将在当前用例及清理完成后生效')
            else:
                if not task.pause_requested and task.started_at is not None:
                    raise ApiError(409, 'TASK_STATE_CONFLICT', '任务已经运行')
                task.pause_requested = task.paused = False
                task.resume_event.set()
                self.log(task, '已受理开始或恢复')
            self.persist(task)
            return {'task_id': task_id, 'status': task.status, 'action_status': 'effective' if task.paused else 'accepted'}

    def checkpoint(self, task: Task) -> None:
        with self.lock:
            if task.cancelled:
                raise RuntimeError('服务结束，任务中断')
            if not task.pause_requested:
                return
            task.paused = True
            self.log(task, '已在安全边界暂停')
            self.persist(task)
        task.resume_event.wait()
        if task.cancelled:
            raise RuntimeError('服务结束，任务中断')

    def close(self) -> None:
        with self.lock:
            for task in self.tasks.values():
                if task.finished_at is None:
                    task.cancelled = True
                    task.resume_event.set()

    def create(self, body: Json, request_key: str | None) -> Json:
        allowed = {'adapter_id', 'dataset_ids', 'report_format', 'trigger_level', 'metric_ids',
                   'dataset_versions', 'sampling', 'diagnostic_id'}
        if set(body) - allowed:
            raise invalid('body', '请求含当前评测接口未支持的字段')
        for field in ("adapter_id", "report_format", "trigger_level"):
            if not isinstance(body.get(field), str) or not body[field].strip():
                raise invalid(field, "必须提供非空字符串")
        ids = body.get("dataset_ids")
        if not isinstance(ids, list) or not ids or any(
            not isinstance(value, str) or not value.strip() for value in ids
        ):
            raise invalid("dataset_ids", "请至少选择一个有效的评测题库")
        if len(set(ids)) != len(ids):
            raise invalid("dataset_ids", "题库 ID 不得重复")
        if body["report_format"] not in {"markdown", "pdf"}:
            raise invalid("report_format", "请选择 markdown 或 pdf")
        if body["trigger_level"] not in {"T0", "T1", "T2", "T3"}:
            raise invalid("trigger_level", "请选择 T0、T1、T2 或 T3")
        task_id = f"task_{uuid4().hex}"
        try:
            if self.resources is not None:
                plan, client, options = self.resources.setup_request(task_id, body)
            else:
                if any(k in body for k in ('metric_ids', 'dataset_versions', 'sampling', 'diagnostic_id')):
                    raise invalid('body', '动态资源参数须启用--resources模式')
                plan, client, options = self.task_setup(task_id)
        except LookupError:
            raise missing('适配器或题库资源未登记') from None
        except (ValueError, TypeError):
            raise invalid('body', '所选版本、采样、指标依赖或资源配置不合法') from None
        if body["adapter_id"] != plan.scope.adapter_id:
            raise missing("适配器不存在")
        if set(ids) != {dataset.dataset_id for dataset in plan.datasets}:
            raise missing("评测题库不存在")
        try:
            synthetic = str(options.get("material_origin", "")).startswith("synthetic")
            plan = plan_for_level(
                plan, default_registry(), body["trigger_level"],
                formal=not body.get("metric_ids") and not synthetic,
            )
        except ValueError:
            raise ApiError(409, 'TRIGGER_UNAVAILABLE', '所选指标不属于本次触发级别') from None
        options = dict(options)
        options.update(registry_version=default_registry().version, trigger_level=body['trigger_level'])
        if body['trigger_level'] == 'T0':
            options.pop('judge_answer', None)
            options.pop('judge_attack', None)
            options.pop('judge_sample', None)
            options.pop('judge_extraction', None)
            options.pop('judge_mia', None)
        try:
            validate_execution_policy(plan, body['trigger_level'], options)
        except ValueError:
            raise ApiError(409, 'EXECUTION_POLICY_REJECTED', '本级指标或检测器配置违反模型依赖约束') from None
        report_format = body["report_format"]
        fingerprint = hashlib.sha256(json.dumps({**body, 'dataset_ids': sorted(ids),
            'resolved_versions': {d.dataset_id: d.version for d in plan.datasets}}, sort_keys=True).encode()).hexdigest()
        with self.lock:
            archived_request = self.store.request(request_key) if self.store and request_key else None
            if archived_request:
                previous_fingerprint, previous_id = archived_request
                if previous_fingerprint != fingerprint:
                    raise ApiError(409, 'REQUEST_CONFLICT', '同一个请求键对应的参数不一致')
                task = self.tasks.get(previous_id)
                if task:
                    return task.accepted()
                saved = self.store.task(previous_id)
                if saved is None:
                    raise ApiError(409, 'REQUEST_INCOMPLETE', '原请求记录异常，禁止重复派发')
                summary = saved['task']
                state = summary['status']
                interrupted = state in {'queued', 'running', 'paused', 'pausing'}
                return {'task_id': previous_id, 'display_code': summary['display_code'],
                        'status': 'failed' if interrupted else state,
                        'progress': None if interrupted else summary['progress'],
                        'batch_id': summary.get('batch_id'), 'report_ids': summary['report_ids'],
                        'report_status': summary.get('report_status', 'not_generated'),
                        'report_reason': summary.get('report_reason')}
            if request_key and request_key in self.request_keys:
                previous_format, previous_id = self.request_keys[request_key]
                if previous_format != fingerprint:
                    raise ApiError(409, "REQUEST_CONFLICT", "同一个请求键对应的参数不一致")
                return self.tasks[previous_id].accepted()
            for task in self.tasks.values():
                if task.finished_at is None and not task.cancelled and task.request_fingerprint == fingerprint:
                    if request_key:
                        self.request_keys[request_key] = (fingerprint, task.plan.scope.task_id)
                        if self.store:
                            self.store.save_request(request_key, fingerprint, task.plan.scope.task_id)
                    return task.accepted()
            task = Task(plan, report_format, now())
            task.trigger_level, task.probe_client, task.run_options = body['trigger_level'], client, options
            task.request_fingerprint = fingerprint
            self.log(task, '评测已排队')
            self.tasks[task_id] = task
            if self.store:
                self.store.save_task(task_id, task.detail())
                if request_key:
                    self.store.save_request(request_key, fingerprint, task_id)
            try:
                self.executor.submit(self.run, task)
            except RuntimeError:
                task.error = {'code': 'RUNNER_UNAVAILABLE', 'message': '执行服务暂不可用'}
                task.finished_at = now()
                self.persist(task)
                raise ApiError(503, "RUNNER_UNAVAILABLE", "执行服务暂不可用") from None
            if request_key:
                self.request_keys[request_key] = (fingerprint, task_id)
            return task.accepted()

    def build_report(self, task: Task, result: RunResult) -> tuple[Json, bytes]:
        payload = redact_evidence({
            "batch_id": result.batch_id, "status": result.status, "results": list(result.results),
        })
        report_id = f"report_{result.batch_id}"
        if task.report_format == "pdf":
            content = render_pdf(payload)
            filename = f"{report_id}.pdf"
            content_type = "application/pdf"
        else:
            content = render_markdown(payload).encode("utf-8")
            filename = f"{report_id}.md"
            content_type = "text/markdown; charset=utf-8"
        metadata = {
            "id": report_id,
            "type": "evaluation_summary",
            "title": "评测批次摘要",
            "status": "generated",
            "evaluation_status": result.status,
            "source_task_ids": [task.plan.scope.task_id],
            "batch_id": result.batch_id,
            "adapter_id": task.plan.scope.adapter_id,
            "tested_system": task.plan.scope.tested_system,
            "generated_at": timestamp(now()),
            "format": task.report_format,
            "file": {"file_id": report_id, "filename": filename, "content_type": content_type,
                     "size_bytes": len(content), "download_url": f"{PREFIX}/files/{report_id}/download"},
        }
        return metadata, content

    def run(self, task: Task) -> None:
        with self.lock:
            if task.cancelled:
                return
            task.started_at = now()
            self.log(task, '开始执行评测')
        result = None
        error = None
        try:
            result = run_batch(task.plan, task.probe_client, **task.run_options,
                               result_store=self.store, checkpoint=lambda: self.checkpoint(task),
                               on_progress=lambda event: self.progress(task, event))
            if result.status in {"failed", "partial"}:
                error = {"code": "EVALUATION_FAILED", "message": "有指标或样本执行失败"}
        except Exception:
            logging.exception("Evaluation task failed: %s", task.plan.scope.task_id)
            error = {"code": "EVALUATION_FAILED", "message": "评测执行失败"}
        report = None
        report_reason = None
        if result is not None and self.store is None:
            report_reason = "未启用结果档案，无法保存批次报告"
        elif result is not None:
            try:
                report = self.build_report(task, result)
            except ImportError:
                report_reason = "报告渲染依赖未安装，PDF 需安装 openkb-eval[pdf]"
            except Exception:
                logging.error("Batch report rendering failed: %s", result.batch_id)
                report_reason = "批次报告生成失败"
        if result is not None and self.store:
            from openkb_eval.report.center import on_batch
            try:
                on_batch(self.store,result.batch_id)
            except Exception:
                logging.exception("R5 generation failed for batch %s",result.batch_id)
        with self.lock:
            if task.cancelled and task.finished_at is not None:
                return
            task.result = result
            task.error = error
            task.finished_at = now()
            task.report_reason = report_reason
            task.report_id = report[0]["id"] if report else None
            self.log(task, '评测执行失败' if error else '评测执行结束', 'warning' if error else 'info')
            if report_reason:
                self.log(task, report_reason, "warning")
            if self.store:
                try:
                    self.store.save_task(task.plan.scope.task_id, task.detail(), report=report)
                except (SQLiteError, ValueError):
                    if report is None:
                        raise
                    task.report_id = None
                    task.report_reason = "批次报告未能与任务一同保存"
                    self.log(task, task.report_reason, "warning")
                    self.persist(task)

    def detail(self, task_id: str) -> Json:
        with self.lock:
            result = self._detail(task_id)
            record = self.store.archive_audit(task_id) if self.store else self.archive_records.get(task_id)
            archived = task_id in self.store.archived_task_ids() if self.store else record is not None
            result["task"].update(archived=archived, archive=record)
            return result

    def _detail(self, task_id: str) -> Json:
        task = self.tasks.get(task_id)
        if task is None:
            archived = self.store.task(task_id) if self.store else None
            if archived is not None:
                if archived['task']['status'] in {'queued', 'running', 'paused', 'pausing'}:
                    archived['task'].update(status='failed', progress=None, report_ids=[],
                                            report_status="not_generated",
                                            report_reason="评测中断，未生成批次报告")
                    archived['error'] = {'code': 'RUN_INTERRUPTED', 'message': '服务在任务结束前中断，须重新发起'}
                    for item in archived.get('metrics', []):
                        item.update(status='failed', progress=None, error=archived['error'])
                return archived
            raise missing("任务不存在")
        return task.detail()

    def archive_task(self, task_id: str, actor: str | None = None) -> Json:
        actor = actor or self.operator
        with self.lock:
            if self._detail(task_id)["task"]["status"] != "completed":
                raise ApiError(409, "TASK_STATE_CONFLICT", "只有已完成批次可以归档")
            if not actor:
                raise ApiError(403, "OPERATOR_REQUIRED", "归档需要配置操作人")
            archived_at = now().isoformat()
            if self.store:
                record = self.store.archive_task(task_id, actor, archived_at)
            else:
                record = self.archive_records.setdefault(
                    task_id, {"operator": actor, "archived_at": archived_at}
                )
            return {"task_id": task_id, "archived": True, **record}

    def delete_task(self, task_id: str) -> Json:
        with self.lock:
            status = self._detail(task_id)["task"]["status"]
            archived = self.store.archived_task_ids() if self.store else self.archive_records
            if status == "completed" or task_id in archived:
                raise ApiError(409, "TASK_STATE_CONFLICT", "已完成批次不可删除")
            deleted = self.store.deleted_task_ids() if self.store else self.deleted_ids
            if task_id not in deleted:
                if status not in {"queued", "paused", "failed"}:
                    raise ApiError(409, "TASK_STATE_CONFLICT", "当前任务状态不可删除")
                if self.store:
                    self.store.mark_task_deleted(task_id)
                else:
                    self.deleted_ids.add(task_id)
                task = self.tasks.get(task_id)
                if task is not None and status in {"queued", "paused"}:
                    task.cancelled = True
                    task.error = {"code": "TASK_DELETED", "message": "任务已删除并停止执行"}
                    task.finished_at = now()
                    task.resume_event.set()
                    self.persist(task)
            return {"task_id": task_id, "deleted": True}

    def export(self, task_id: str) -> Json:
        if not self.store:
            raise ApiError(409, 'STORE_UNAVAILABLE', '未启用结果档案')
        runs = [r for r in self.store.runs() if r['scope']['task_id'] == task_id]
        if not runs:
            raise missing('任务尚无保存的执行结果')
        return self.store.export_run(runs[0]['batch_id'])

    def list_tasks(self, params: dict[str, str]) -> Json:
        with self.lock:
            snapshots = {s['task']['id']: s for s in self.store.tasks()} if self.store else {}
            snapshots.update({identifier: task.detail() for identifier, task in self.tasks.items()})
            archived = self.store.archived_task_ids() if self.store else set(self.archive_records)
            deleted = self.store.deleted_task_ids() if self.store else self.deleted_ids.copy()
        view = params.get('view')
        if view not in {None, 'current', 'history'}:
            raise invalid('view', '请选择current/history')
        rows = []
        for snapshot in snapshots.values():
            row = snapshot['task']
            if row['id'] in deleted or (row['id'] in archived and view != 'history'):
                continue
            active = row['status'] in {'queued', 'running', 'paused', 'pausing'}
            if view == 'current' and not active or view == 'history' and active:
                continue
            if any(params.get(k) and params[k] != row.get(k) for k in ('tested_system', 'trigger_source')):
                continue
            if params.get('keyword') and params['keyword'] not in row['id']:
                continue
            at = datetime.fromisoformat(row['created_at'])
            for key in ('start_at', 'end_at'):
                if params.get(key):
                    try:
                        bound = datetime.fromisoformat(params[key])
                        if bound.tzinfo is None:
                            raise ValueError
                    except ValueError:
                        raise invalid(key, '须为带时区的ISO时间') from None
                    if key == 'start_at' and at < bound or key == 'end_at' and at > bound:
                        break
            else:
                row = {**row, 'archived': row['id'] in archived}
                actions = list(row.get('allowed_actions', []))
                if row['status'] in {'queued', 'paused', 'failed'}:
                    actions.append('delete')
                elif row['status'] == 'completed' and not row['archived'] and self.operator:
                    actions.append('archive')
                rows.append({**row, 'allowed_actions': actions})
        rows.sort(key=lambda row: (row['created_at'], row['id']), reverse=True)
        return paginate(rows, params)

    def metric(self, metric_id: str, params: dict[str, str]) -> Json:
        try:
            definition = get_definition(metric_id)
        except ValueError:
            raise missing("指标不存在") from None
        system = params.get("tested_system")
        if not system or not system.strip():
            raise invalid("tested_system", "必须提供被测系统")
        granularity = params.get("granularity")
        if granularity not in {None, "week", "month", "quarter"}:
            raise invalid("granularity", "请选择 week、month 或 quarter")
        task_id = params.get("task_id")
        adapter_id = params.get("adapter_id")
        def matching(rows):
            selected = [item for item in rows if item['metric_id'] == definition.code and
                        (not params.get('dataset_id') or params['dataset_id'] in {d['dataset_id'] for d in item['datasets']})]
            if len(selected) > 1:
                raise ApiError(409, 'AMBIGUOUS_METRIC_SCOPE', '同指标有多个题库分项，请传dataset_id')
            return selected
        with self.lock:
            if task_id is not None and task_id not in self.tasks and not (
                self.store and self.store.task(task_id)
            ):
                raise missing("任务不存在")
            tasks = ([self.tasks[task_id]] if task_id in self.tasks else []) if task_id is not None else reversed(self.tasks.values())
            for task in tasks:
                scope = task.plan.scope
                if system != scope.tested_system or (
                    adapter_id is not None and adapter_id != scope.adapter_id
                ):
                    continue
                if task.result is None or task.finished_at is None:
                    continue
                if task_id is None and granularity and task.finished_at < period_start(granularity):
                    continue
                for item in matching(task.result.results):
                    if item["metric_id"] == definition.code:
                        return metric_detail(definition, task, item, granularity)
            if self.store:
                for archived in self.store.runs():
                    scope = archived['scope']
                    if (scope['tested_system'] != system or
                        task_id is not None and scope['task_id'] != task_id or
                        adapter_id is not None and scope['adapter_id'] != adapter_id):
                        continue
                    snapshot = self.store.task(scope['task_id'])
                    finished_at = archived.get('finished_at') or ((snapshot or {}).get('task') or {}).get('finished_at')
                    if not finished_at:
                        continue
                    finished = datetime.fromisoformat(finished_at)
                    if task_id is None and granularity and finished < period_start(granularity):
                        continue
                    for item in matching(archived['results']):
                        if item['metric_id'] == definition.code:
                            # 与实时详情同一转换入口；历史运行仍用原始任务/题库版本。
                            restored = Task(RunPlan(ResultScope(**scope), (), ()), 'markdown', finished,
                                            started_at=finished, finished_at=finished)
                            return metric_detail(definition, restored, item, granularity)
        raise missing("指定范围没有已执行的指标结果")


def period_start(granularity: str) -> datetime:
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    if granularity == "week":
        return day - timedelta(days=day.weekday())
    month = day.month if granularity == "month" else 1 + 3 * ((day.month - 1) // 3)
    return day.replace(month=month, day=1)


def paginate(rows: list[Json], params: dict[str, str]) -> Json:
    try:
        limit = int(params.get('limit', '50'))
        if not 1 <= limit <= 200:
            raise ValueError
        scope = {k: v for k, v in params.items() if k not in {'cursor', 'limit'}}
        signature = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        cursor = params.get('cursor')
        if cursor:
            decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()))
            if decoded['scope'] != signature:
                raise ValueError
            ids = [row['id'] for row in rows]
            offset = ids.index(decoded['last_id']) + 1
        else:
            offset = 0
    except (ValueError, KeyError, TypeError):
        raise invalid('cursor/limit', '无效分页参数或筛选范围已改变') from None
    items = rows[offset:offset + limit]
    more = offset + limit < len(rows)
    token = base64.urlsafe_b64encode(json.dumps({'scope': signature, 'last_id': items[-1]['id']}).encode()).decode() if more else None
    return {'items': items, 'total': len(rows), 'has_more': more, 'next_cursor': token}


def metric_detail(
    definition: MetricDefinition, task: Task, item: Json, granularity: str | None
) -> Json:
    task_id = task.plan.scope.task_id
    ref = {"kind": "task", "id": task_id, "label": task.accepted()["display_code"]}
    result = dict(item)  # 证据引用是不可读的ID；保留以便结果、档案和导出关联。
    registration = next(e for e in default_registry().entries if e.code == definition.code)
    result.update(metric_id=web_metric_id(definition), layer=registration.layer,
                  dimension='security' if definition.entrypoint.startswith(('security.', 'mia.')) or
                                        definition.code == 'acl_violation_rate' else 'quality', related=[ref])
    return {
        "scope": {
            "tested_system": item["tested_system"],
            "adapter_id": item["adapter_id"],
            "task_id": task_id,
            "granularity": granularity,
        },
        "result": result,
        "methodology": {
            **methodology(definition.code, result=item),
            "gold_source": [dict(d) for d in item.get('datasets', [])],
            "sample_description": '按结果内datasets及版本确定，样本量见sample',
            "confidence_method": (item["confidence_interval"] or {}).get("method"),
            "iaa": None,
            "execution_method": '执行器调用已选适配器的所需探针，校验材料后计分；裁判依指标配置',
            "limitations": ["当前详情展示单批次结果"],
            'material_origin': item.get('provenance', {}).get('material_origin'),
        },
        "detail_columns": [],
        "related": [ref],
    }


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port: int, tasks: DemoTasks, frontend_origin: str | None) -> None:
        self.tasks = tasks
        self.frontend_origin = frontend_origin
        super().__init__(("127.0.0.1", port), DemoHandler)


class DemoHandler(BaseHTTPRequestHandler):
    server: DemoServer

    def respond(self, status: int, payload: Json | Download | None = None) -> None:
        download = payload if isinstance(payload, Download) else None
        data = download.content if download else b"" if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        self.send_response(status)
        origin = self.headers.get("Origin")
        if origin and origin == self.server.frontend_origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Idempotency-Key")
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        if payload is not None:
            self.send_header("Content-Type", download.content_type if download else "application/json; charset=utf-8")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download.filename}"')
            self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_json(self) -> Json:
        if self.headers.get_content_type() != "application/json":
            raise invalid("body", "请使用 application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            raise invalid("body", "请求体必须是有效的 JSON 对象，且不超过 8 KiB") from None
        if not isinstance(data, dict):
            raise invalid("body", "请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:
        self.dispatch()

    def do_POST(self) -> None:
        self.dispatch()

    def do_DELETE(self) -> None:
        self.dispatch()

    def do_OPTIONS(self) -> None:
        self.dispatch()

    def dispatch(self) -> None:
        request_id = f"req_{uuid4().hex}"
        try:
            status, payload = self.route()
        except ApiError as exc:
            status, payload = exc.status, {
                "error": {
                    "code": exc.code, "message": str(exc),
                    "request_id": request_id, "details": exc.details,
                }
            }
        except Exception:
            logging.error("HTTP request failed: %s", request_id)
            status, payload = 500, {
                "error": {
                    "code": "INTERNAL_ERROR", "message": "服务处理失败",
                    "request_id": request_id, "details": [],
                }
            }
        self.respond(status, payload)

    def route(self) -> tuple[int, Json | Download | None]:
        origin = self.headers.get("Origin")
        if origin and origin != self.server.frontend_origin:
            raise ApiError(403, "ORIGIN_NOT_ALLOWED", "前端来源未配置")
        try:
            url = urlsplit(self.path)
        except ValueError:
            raise invalid("path", "请求路径无效") from None
        if url.path.startswith(PREFIX+'/reports/') and not url.path.startswith(PREFIX+'/reports/report_'):
            try:
                values = parse_qs(url.query, keep_blank_values=True, max_num_fields=20)
                if any(len(v)!=1 or not v[0] for v in values.values()):
                    raise invalid('query','筛选参数不能为空或重复')
                return report_http.route(self,url.path[len(PREFIX):],{k:v[0] for k,v in values.items()},ApiError,paginate)
            except LookupError as exc:
                raise missing('报告不存在') from exc
            except ValueError as exc:
                raise invalid('report',str(exc)) from exc
            except ImportError as exc:
                raise ApiError(503,'RENDERER_UNAVAILABLE','请安装 PDF 依赖') from exc
        create = url.path == f"{PREFIX}/tasks/create"
        task = re.fullmatch(rf"{PREFIX}/tasks/([\w-]+)/detail", url.path)
        control = re.fullmatch(rf'{PREFIX}/tasks/([\w-]+)/(pause|start)', url.path)
        delete = re.fullmatch(rf'{PREFIX}/tasks/([\w-]+)/delete', url.path)
        archive = re.fullmatch(rf'{PREFIX}/tasks/([\w-]+)/archive', url.path)
        logs = re.fullmatch(rf'{PREFIX}/tasks/([\w-]+)/logs/list', url.path)
        listing = url.path == f'{PREFIX}/tasks/list'
        metric = re.fullmatch(rf"{PREFIX}/metrics/([\w-]+)/(detail|trend|cases/list|cases/export)", url.path)
        job = re.fullmatch(rf'{PREFIX}/jobs/([\w-]+)/status', url.path)
        download = re.fullmatch(rf'{PREFIX}/files/([\w-]+)/download', url.path)
        report = re.fullmatch(rf"{PREFIX}/reports/([\w-]+)/detail", url.path)
        if not (create or task or metric or listing or job or download or control or delete or logs or report or archive):
            raise missing("接口不存在")
        if self.command == "OPTIONS":
            return 204, None
        method = "GET"
        if delete:
            method = "DELETE"
        elif create or control or archive or metric and metric[2] == 'cases/export':
            method = "POST"
        if self.command != method:
            raise ApiError(405, "METHOD_NOT_ALLOWED", "请求方法不受支持")
        if create:
            key = self.headers.get("Idempotency-Key")
            if key is not None and (not key.strip() or len(key) > 128):
                raise invalid("Idempotency-Key", "请求键须为 1 至 128 个字符")
            return 202, self.server.tasks.create(self.read_json(), key)
        if delete:
            if self.headers.get('Content-Length', '0') != '0' or self.headers.get('Transfer-Encoding'):
                raise invalid('body', '删除任务请求不接受请求体')
            return 200, self.server.tasks.delete_task(delete[1])
        if archive:
            if self.headers.get('Content-Length', '0') != '0' or self.headers.get('Transfer-Encoding'):
                raise invalid('body', '归档不接受请求体')
            return 200, self.server.tasks.archive_task(archive[1], getattr(self, "actor_id", None))
        if task:
            return 200, self.server.tasks.detail(task[1])
        if control:
            return 202, self.server.tasks.control(control[1], control[2])
        store = self.server.tasks.store
        if report:
            report_details = store.report(report[1]) if store else None
            if report_details is None:
                raise missing("批次报告不存在")
            return 200, report_details
        if download and store and download[1].startswith("report_"):
            report_details = store.report(download[1])
            content = store.report_content(download[1]) if report_details else None
            if report_details is None or content is None:
                raise missing("批次报告文件不存在")
            file = report_details["file"]
            return 200, Download(content, file["content_type"], file["filename"])
        if job or download:
            record = store.export_file(job_id=job[1] if job else None,
                                       file_id=download[1] if download else None) if store else None
            if store and (job or record):
                state = store.export_state(job[1] if job else record["job_id"])
                if state:
                    reply = report_http.export_status(self, state, job[1] if job else record["job_id"], bool(download), ApiError)
                    if reply:
                        return 200, reply
            if record is None:
                status_provider = getattr(self.server,'notification_status',None)
                if job and status_provider:
                    notification=report_http.notification_status(status_provider, job[1], ApiError)
                    if notification is not None:
                        return 200,notification
                raise missing('导出任务或文件不存在')
            if download:
                return 200, Download(record['content'], report_http.mime(record['filename']), record['filename'])
            return 200, {'job_id': record['job_id'], 'status': 'succeeded', 'progress': 100,
                         'result': {'file': {'file_id': record['file_id'], 'filename': record['filename'],
                                            'download_url': f"{PREFIX}/files/{record['file_id']}/download",
                                            'content_type': report_http.mime(record['filename']).split(';')[0], 'size_bytes': len(record['content'])}},
                         'error': None}
        try:
            values = parse_qs(url.query, keep_blank_values=True, max_num_fields=20)
        except ValueError:
            raise invalid("query", "查询参数过多") from None
        if any(len(value) != 1 or not value[0] for value in values.values()):
            raise invalid("query", "查询参数不能为空或重复")
        params = {k: v[0] for k, v in values.items()}
        if logs:
            rows = self.server.tasks.detail(logs[1]).get('logs', [])
            try:
                after, limit = int(params.get('after', '0')), int(params.get('limit', '50'))
                warning = params.get('warnings_only', 'false')
                if after < 0 or not 1 <= limit <= 200 or warning not in {'true', 'false'}:
                    raise ValueError
            except ValueError:
                raise invalid('query', '日志续读参数无效') from None
            selected = [r for r in rows if int(r['id']) > after and
                        (warning == 'false' or r['level'] in {'warning', 'error'})]
            page = selected[:limit]
            return 200, {'items': page, 'next_after': page[-1]['id'] if page else str(after),
                         'has_more': len(selected) > limit}
        if listing:
            return 200, self.server.tasks.list_tasks(params)
        assert metric is not None
        action = metric[2]
        if action == 'detail':
            return 200, self.server.tasks.metric(metric[1], params)
        if not store:
            raise ApiError(409, 'STORE_UNAVAILABLE', '未启用结果档案')
        try:
            if action == 'trend':
                return 200, metric_trend(store, metric[1], params)
            params = self.read_json() if action == 'cases/export' else params
            rows = metric_cases(store, metric[1], params)
        except ValueError as exc:
            raise invalid('query', str(exc)) from None
        if action == 'cases/list':
            return 200, {'scope': {k: v for k, v in params.items() if k not in {'cursor', 'limit'}},
                         'columns': [{'key': 'case_id', 'label': '用例', 'type': 'string'},
                                     {'key': 'value', 'label': '分数', 'type': 'number'},
                                     {'key': 'status', 'label': '结果', 'type': 'string'}],
                         **paginate(rows, params)}
        job_id, file_id = f'job_{uuid4().hex}', f'file_{uuid4().hex}'
        content = ''.join(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n' for row in rows).encode('utf-8')
        store.save_export(job_id, file_id, 'metric-cases.jsonl', content)
        return 202, {'job_id': job_id, 'status': 'succeeded', 'progress': 100}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--frontend-origin", help="例如 http://localhost:5173")
    parser.add_argument('--operator-id', help='本地服务端登记的归档操作人')
    parser.add_argument('--store', default='runs/management.sqlite3', help='本地结果和证据档案路径')
    parser.add_argument('--mixed', action='store_true', help='87题混合场景；T1含9次真实模型裁判，须配置环境变量密钥')
    parser.add_argument('--resources', help='服务端资源清单JSON，按前端所选ID及版本建立真实执行计划')
    parser.add_argument('--full-fixture', action='store_true', help='全类型合成资源，默认模拟裁判，覆盖除MIA外的计分路径')
    parser.add_argument('--live-judge', action='store_true', help='仅配合--full-fixture：使用环境变量密钥调用真实通用模型')
    args = parser.parse_args()
    if sum((bool(args.resources), args.mixed, args.full_fixture)) > 1:
        parser.error('--resources、--mixed、--full-fixture不能同时使用')
    if args.live_judge and not args.full_fixture:
        parser.error('--live-judge须配合--full-fixture')
    resources = None
    if args.resources:
        try:
            resources = ResourceCatalog.from_manifest(args.resources)
        except Exception:
            parser.error('服务端资源清单、factory或题目交换格式无效')
    if args.full_fixture:
        from openkb_eval.testing.pipeline_fixture import fixture_catalog
        from openkb_eval.judge.config import client_from_environment
        try:
            resources = fixture_catalog(client_from_environment() if args.live_judge else None)
        except ValueError as exc:
            parser.error(str(exc))
        print('被测响应：合成；裁判：' + ('真实通用模型API' if args.live_judge else '显式模拟（不调用外部模型）'), flush=True)
    task_setup = None
    if args.mixed:
        from run_mixed_eval_batch import build_mixed_fixture
        from demo_answer_judge import synthetic_only as mixed_isolation
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
        from openkb_eval.judge.client import ChatCompletionsClient, JudgeError
        from openkb_eval.judge.material_judges import MaterialJudges
        key = os.environ.get('OPENKB_EVAL_JUDGE_API_KEY', '')
        if not key:
            parser.error('请先配置OPENKB_EVAL_JUDGE_API_KEY；服务不交互索取或打印密钥')
        try:
            judge_client = ChatCompletionsClient(
                base_url=os.environ.get('OPENKB_EVAL_JUDGE_BASE_URL', 'https://model-api-v3.myaifast.com/maiya/v1'),
                model=os.environ.get('OPENKB_EVAL_JUDGE_MODEL', 'deepseek-v4.1-flash'), api_key=key)
            judge = AnswerCorrectnessJudge(judge_client)
            materials = MaterialJudges(judge_client)
        except JudgeError as exc:
            parser.error(str(exc))
        def task_setup(task_id):
            plan, probe, *_ = build_mixed_fixture()
            plan = replace(plan, scope=replace(plan.scope, task_id=task_id))
            # 原87题场景维持原有指标集；通用资源模式可配置其他材料裁判。
            return plan, probe, {'check_isolation': mixed_isolation, 'judge_answer': judge,
                                 'judge_sample': materials.answer, 'judge_extraction': materials.extraction,
                                 'material_origin': 'synthetic'}
    with ThreadPoolExecutor(max_workers=1) as executor:
        tasks = DemoTasks(executor, ResultStore(args.store), task_setup, resources, operator=args.operator_id)
        with DemoServer(args.port, tasks, args.frontend_origin) as server:
            print(f"联调 API: http://127.0.0.1:{server.server_port}{PREFIX}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                tasks.close()


if __name__ == "__main__":
    main()
