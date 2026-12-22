"""第四次交付的指标管理 HTTP 接入，供 Action 执行已登记的 QA 诊断。"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib.resources import files
from math import isfinite
from pathlib import Path
from typing import Any, Literal, NoReturn
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx
from jsonschema import Draft202012Validator, ValidationError

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import DatasetRef, MetricResultStatus, RecipeStep, TriggerLevel
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.catalog import MetricCatalog
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.dataset_catalog import DatasetCatalogItem, DatasetCatalogSnapshot
from openkb_eval.evolve.metric_ids import KNOWN_METRICS, METRIC_ID_MAP, describe, to_code
from openkb_eval.evolve.tools.handoff_metric import (
    MetricServiceError,
    MetricTaskContinuation,
    MetricTaskPolicy,
    MetricTaskReceipt,
    MetricTaskRunner,
    MetricTaskState,
    MetricTaskStatus,
    metric_task_identity,
)
from openkb_eval.evolve.tools.mock_tools import METRIC_RUN_SPEC

_QA_METRICS = {
    "recall_in_domain",
    "recall_cross_domain",
    "recall_multi_hop",
    "recall_summary",
    "ndcg",
}
_ACTIVE = {"queued", "running", "paused", "pausing"}
_TERMINAL = {"completed", "partial", "failed", "no_results"}
_UNAVAILABLE = {"na": MetricResultStatus.N_A, "failed": MetricResultStatus.FAILED}


def _fail(message: str, code: str = "METRIC_PROTOCOL_INVALID", **detail: Any) -> NoReturn:
    raise ToolCallFailed(
        message,
        probe=METRIC_RUN_SPEC.name,
        error_code=code,
        detail={"is_mock": True, "retryable": False, **detail},
    )


@lru_cache(maxsize=5)
def _schema(name: str) -> Draft202012Validator:
    path = files("openkb_eval.evolve").joinpath("metric_schemas").joinpath(f"{name}.json")
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def _validate(name: str, data: Any, **detail: Any) -> None:
    try:
        _schema(name).validate(data)
    except ValidationError as error:
        field = error.json_path
        if error.validator == "required" and isinstance(error.instance, dict):
            missing = next(key for key in error.validator_value if key not in error.instance)
            field = f"{field}.{missing}"
        _fail(
            f"指标 {name} Schema 校验失败",
            schema=name,
            field=field,
            schema_rule=error.validator,
            **detail,
        )


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"非 JSON 数值常量：{value}")


def _json_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("指标数值超出有限表示范围")
    return number


def _request(
    client: httpx.Client,
    method: str,
    path: str,
    timeout_s: float,
    *,
    expected: int = 200,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        response = client.request(
            method, path, timeout=timeout_s, follow_redirects=False, **kwargs,
        )
    except httpx.TimeoutException as exc:
        raise TimeoutError from exc
    except httpx.TransportError as exc:
        raise ConnectionError from exc
    try:
        payload = json.loads(
            response.content, parse_constant=_reject_json_constant, parse_float=_json_float,
        )
    except ValueError:
        payload = None
    status = response.status_code
    if status != expected:
        # 网关 5xx 可以没有应用层错误包，仅按 HTTP 状态重试。
        if 500 <= status <= 599 and not _schema("error").is_valid(payload):
            raise MetricServiceError(status)
        _validate("error", payload, http_status=status)
        error = payload["error"]
        raise MetricServiceError(
            status, provider_code=error["code"], provider_request_id=error["request_id"],
        )
    if not isinstance(payload, dict):
        _fail("指标 HTTP 回包必须为 JSON 对象", http_status=status)
    return payload


def _fetch_result(
    client: httpx.Client, path: str, query: dict[str, str], timeout_s: float,
) -> dict[str, Any]:
    _validate("query", query)
    row = _request(client, "GET", path, timeout_s, params=query).get("result")
    _validate("result", row)
    return row


@dataclass(frozen=True)
class _MetricResultRef:
    metric_id: str
    tested_system: str
    task_id: str
    adapter_id: str
    dataset_id: str
    batch_id: str
    dataset_version: str

    @property
    def path(self) -> str:
        return f"metrics/{self.metric_id}/detail"

    @property
    def query(self) -> dict[str, str]:
        return {
            "tested_system": self.tested_system, "task_id": self.task_id,
            "adapter_id": self.adapter_id, "dataset_id": self.dataset_id,
        }

    @property
    def locator(self) -> str:
        pins = urlencode({"batch_id": self.batch_id, "dataset_version": self.dataset_version})
        return f"{self.path}?{urlencode(self.query)}#{pins}"

    @classmethod
    def parse(cls, locator: str) -> _MetricResultRef:
        if not isinstance(locator, str):
            _fail("指标结果引用须为字符串")
        try:
            url = urlsplit(locator)
            _, metric_id, _ = url.path.split("/")
            query = dict(parse_qsl(url.query, strict_parsing=True, max_num_fields=4))
            pins = dict(parse_qsl(url.fragment, strict_parsing=True, max_num_fields=2))
            ref = cls(metric_id=metric_id, **query, **pins)
        except (TypeError, ValueError):
            _fail("指标结果引用格式不合法")
        if (
            ref.metric_id not in _QA_METRICS or ref.locator != locator
            or not ref.batch_id.strip()
            or ref.dataset_version.strip().lower() in {"", "*", "latest"}
        ):
            _fail("指标结果引用超出已配置的管理端或缺少精确作用域")
        return ref

    @classmethod
    def from_result(cls, row: dict[str, Any]) -> _MetricResultRef:
        datasets = row["datasets"]
        metric_id = to_code(row["metric_id"])
        if len(datasets) != 1:
            _fail("指标详情须绑定一个题库分项")
        dataset = datasets[0]
        if row["metric_run_id"] != f"{metric_id}:{dataset['dataset_id']}":
            _fail("指标分项标识与指标及题库不一致", field="$.result.metric_run_id")
        return cls(
            metric_id, row["tested_system"], row["task_id"], row["adapter_id"],
            dataset["dataset_id"], row["batch_id"], dataset["version"],
        )


def read_metric_result(
    client: httpx.Client, result_ref: str, *, timeout_s: float = 10,
) -> dict[str, Any]:
    """通过已配置的管理端回查归档结果，并核对任务、指标、题库版本及批次。"""
    ref = _MetricResultRef.parse(result_ref)
    row = _fetch_result(client, ref.path, ref.query, timeout_s)
    if _MetricResultRef.from_result(row) != ref:
        _fail("回读指标的任务、题库或批次与归档引用不一致")
    return row


@dataclass(frozen=True)
class _Evaluation:
    adapter_id: str
    tested_system: str
    track: str
    metric_id: str
    dataset: DatasetRef
    level: str
    sampling: dict[str, Any]
    actual_strategy: str
    selected_count: int | None

    def create_body(self, diagnostic_id: str) -> dict[str, Any]:
        dataset_id = self.dataset.dataset_id
        return {
            "adapter_id": self.adapter_id,
            "dataset_ids": [dataset_id],
            "dataset_versions": {dataset_id: self.dataset.dataset_version},
            "metric_ids": [self.metric_id],
            "sampling": self.sampling,
            "diagnostic_id": diagnostic_id,
            "trigger_level": self.level,
            "report_format": "markdown",
        }


def _task_receipt(
    accepted: Any, body: dict[str, Any], **detail: Any,
) -> MetricTaskReceipt:
    _validate("accepted", accepted, **detail)
    if accepted["task_id"] in {".", ".."}:
        _fail("指标任务标识无法作为路径段使用", field="$.task_id", **detail)
    return MetricTaskReceipt(
        task_id=accepted["task_id"],
        status=accepted["status"],
        progress=accepted["progress"],
        report_ids=tuple(accepted["report_ids"]),
        report_status=accepted["report_status"],
        request_body=body,
    )


def create_metric_http_client(
    base_url: str,
    *,
    bearer_token: str | None = None,
    default_headers: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """构造管理端 HTTP 客户端；认证头只由宿主按环境变量注入，不落日志。"""
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("Metric base_url 不能为空")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise ValueError("Metric HTTP 超时必须为正数")
    url = httpx.URL(base_url.strip())
    if (url.scheme not in ("http", "https") or not url.host
            or url.userinfo or url.query or url.fragment):
        raise ValueError("Metric base_url 必须是无凭据、查询与片段的 HTTP(S) 服务入口")
    headers: dict[str, str] = dict(default_headers or {})
    if bearer_token is not None:
        if (not isinstance(bearer_token, str) or not bearer_token
                or not bearer_token.isascii()
                or any(ord(c) <= 32 or ord(c) == 127 for c in bearer_token)):
            raise ValueError("Metric Bearer 凭据无效")
        headers["Authorization"] = f"Bearer {bearer_token}"
    return httpx.Client(
        base_url=str(url).rstrip("/") + "/",
        headers=headers,
        timeout=timeout_s,
        transport=transport,
        follow_redirects=False,
        trust_env=False,
    )


@dataclass(frozen=True)
class VerificationTransport:
    """复测仅使用管理端的任务创建、详情和已发布指标查询。"""

    client: httpx.Client
    timeout_s: float = 10

    @property
    def direct_loopback(self) -> bool:
        return (
            self.client.base_url.host in {"127.0.0.1", "::1"}
            and not self.client.follow_redirects and not self.client.trust_env
        )

    def create(self, body: dict[str, Any], key: str) -> str:
        _validate("create", body)
        accepted = _request(
            self.client, "POST", "tasks/create", self.timeout_s, expected=202,
            headers={"Idempotency-Key": key}, json=body,
        )
        return _task_receipt(accepted, body).task_id

    def detail(self, task_id: str) -> dict[str, Any]:
        return _request(self.client, "GET", f"tasks/{quote(task_id, safe='')}/detail", self.timeout_s)

    def result(self, code: str, query: dict[str, str]) -> dict[str, Any]:
        return _fetch_result(self.client, f"metrics/{code}/detail", query, self.timeout_s)


class _HttpMetricTask:
    """一次步骤的管理端请求与按作用域绑定的结果。"""

    def __init__(
        self,
        client: httpx.Client,
        scope: _Evaluation,
        monotonic: Callable[[], float],
        *,
        diagnostic_id: str | None = None,
    ) -> None:
        self.client = client
        self.scope = scope
        self.monotonic = monotonic
        self.diagnostic_id = diagnostic_id
        self.row: dict[str, Any] | None = None

    def create(
        self,
        request: Mapping[str, Any],
        *,
        headers: Mapping[str, str],
        timeout_s: float,
        judge_timeout_s: float,
    ) -> MetricTaskReceipt:
        body = self.scope.create_body(request["diagnostic_id"])
        _validate("create", body)
        self.diagnostic_id = body["diagnostic_id"]
        accepted = _request(
            self.client, "POST", "tasks/create", timeout_s,
            expected=202, headers=headers, json=body,
        )
        return _task_receipt(accepted, body, http_status=202)

    def poll(self, task_id: str, *, timeout_s: float) -> MetricTaskStatus:
        start = self.monotonic()
        detail = _request(self.client, "GET", f"tasks/{quote(task_id, safe='')}/detail", timeout_s)
        scope = self.scope
        task = detail.get("task")
        if not isinstance(task, dict) or (
            task.get("id"),
            task.get("adapter_id"),
            task.get("tested_system"),
        ) != (
            task_id,
            scope.adapter_id,
            scope.tested_system,
        ):
            _fail("任务详情中的任务或资源与本次请求不一致", field="$.task")
        if task.get("dataset_ids") != [scope.dataset.dataset_id]:
            _fail("任务详情中的题库与本次请求不一致", field="$.task.dataset_ids")
        if task.get("trigger_level") != scope.level:
            _fail("任务触发级别与请求不一致", "METRIC_TRIGGER_MISMATCH")
        status = task.get("status")
        if not isinstance(status, str) or status not in _ACTIVE | _TERMINAL:
            _fail("指标服务返回未知任务状态", field="$.task.status")
        if status in _ACTIVE:
            return MetricTaskStatus(task_id, MetricTaskState.RUNNING, provider_status=status)
        remaining = timeout_s - (self.monotonic() - start)
        if remaining <= 0:
            _fail("评测任务超过总时限", "METRIC_TIMEOUT", provider_task_status=status)
        try:
            return self._poll_terminal(task_id, status, detail, remaining)
        except ToolCallFailed as exc:
            exc.detail.setdefault("provider_task_status", status)
            raise

    def _poll_terminal(
        self,
        task_id: str,
        status: str,
        detail: dict[str, Any],
        timeout_s: float,
    ) -> MetricTaskStatus:
        scope = self.scope
        query = {
            "tested_system": scope.tested_system,
            "task_id": task_id,
            "adapter_id": scope.adapter_id,
            "dataset_id": scope.dataset.dataset_id,
        }
        try:
            row = _fetch_result(self.client, f"metrics/{scope.metric_id}/detail", query, timeout_s)
        except MetricServiceError as exc:
            if status == "failed" and exc.http_status == 404:
                error = detail.get("error")
                reason = error.get("message") if isinstance(error, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                return MetricTaskStatus(
                    task_id,
                    MetricTaskState.FAILED,
                    provider_status=status,
                    reason=reason if isinstance(reason, str) else "",
                    provider_error_code=code if isinstance(code, str) else None,
                )
            raise

        self._bind_result(row, task_id, detail.get("metrics"))
        self.row = self._normalize(row, status)
        return MetricTaskStatus(
            task_id, MetricTaskState.COMPLETED, row["batch_id"], provider_status=status
        )

    def _bind_result(self, row: dict[str, Any], task_id: str, task_metrics: Any) -> None:
        scope = self.scope
        dataset_id = scope.dataset.dataset_id
        expected_run_id = f"{scope.metric_id}:{dataset_id}"
        if row["metric_run_id"] != expected_run_id:
            _fail("指标分项标识与本次请求的规范指标及题库不一致", field="$.result.metric_run_id")
        ids = (
            [
                item.get("metric_run_id")
                for item in task_metrics
                if isinstance(item, dict)
                and isinstance(item.get("metric_id"), str)
                and to_code(item["metric_id"]) == scope.metric_id
                and item.get("dataset_ids") == [dataset_id]
            ]
            if isinstance(task_metrics, list)
            else []
        )
        datasets = row["datasets"]
        if (
            ids != [expected_run_id]
            or to_code(row["metric_id"]) != scope.metric_id
            or row["task_id"] != task_id
            or row["diagnostic_id"] != self.diagnostic_id
            or row["adapter_id"] != scope.adapter_id
            or row["tested_system"] != scope.tested_system
            or row["track"] != scope.track
            or len(datasets) != 1
            or datasets[0]["dataset_id"] != dataset_id
            or datasets[0]["version"] != scope.dataset.dataset_version
        ):
            _fail("指标详情的诊断、任务、指标或题库作用域不一致")
        dataset = datasets[0]
        if (dataset["sampling_strategy"], dataset["selected_count"]) != (
            scope.actual_strategy,
            scope.selected_count,
        ):
            _fail("指标服务回传的实际采样与请求不一致", "METRIC_SAMPLING_MISMATCH")
        if row["provenance"].get("trigger_level") != scope.level:
            _fail("指标结果的触发级别与请求不一致", "METRIC_TRIGGER_MISMATCH")

    def _normalize(self, row: dict[str, Any], task_status: str) -> dict[str, Any]:
        state = _UNAVAILABLE.get(row["status"], MetricResultStatus.MEASURABLE)
        value, reason, valid = row["value"], row["reason"], row["sample"]["valid_count"]
        interval = row["confidence_interval"]
        if interval is not None and interval["lower"] > interval["upper"]:
            _fail("指标置信区间上下界颠倒", field="$.confidence_interval")
        # 按统计资格归档，diagnostic_id 只做任务关联。上游合格的测量也可用于本轮诊断，
        # 但必须绑定原请求，完整保留上游资格并隔离为不可报告结果。
        provider_kind, qualification = row["record_kind"], row["qualification"]
        if provider_kind == "formal":
            provenance = row["provenance"]
            if (
                not self.diagnostic_id or row["diagnostic_id"] != self.diagnostic_id
                or qualification["reportable"] is not True or not row["coverage"]["complete"]
                or task_status != "completed" or state is not MetricResultStatus.MEASURABLE
                or not all(
                    isinstance(provenance.get(key), str) and provenance[key].strip()
                    for key in ("registry_version", "scoring_version", "material_origin")
                )
                or provenance["material_origin"].startswith("synthetic")
            ):
                _fail("上游正式结果缺少可核验的诊断关联或来源", "METRIC_QUALIFICATION_MISMATCH")
        elif provider_kind != "diagnostic" or qualification["reportable"]:
            _fail("诊断结果的归档类别与资格不符", "METRIC_QUALIFICATION_MISMATCH")
        if state is MetricResultStatus.MEASURABLE:
            if value is None or valid <= 0 or task_status in {"failed", "no_results"}:
                _fail("可测指标的数值、有效样本或任务状态不一致")
            if task_status == "partial":
                state = MetricResultStatus.UNCERTAIN
                coverage = row["coverage"]
                reason = (
                    f"评测任务部分完成，计入 {coverage['counted_count']}/"
                    f"{coverage['selected_count']}，指标点估计待复核"
                )
        elif value is not None or not isinstance(reason, str) or not reason.strip():
            _fail("不可用指标携带数值或缺少原因")
        scope = self.scope
        payload = {
            **row,
            "provider_status": row["status"],
            "provider_reason": row["reason"],
            "provider_metric_id": row["metric_id"],
            "provider_record_kind": provider_kind,
            "provider_qualification": qualification,
            "record_kind": "diagnostic",
            "qualification": (
                qualification if provider_kind == "diagnostic"
                else {"reportable": False, "reason": "仅供本轮诊断使用"}
            ),
            "metric_id": scope.metric_id,
            "status": state.value,
            "reason": reason,
            "score": value,
            "sample_count": valid,
            "dataset_version": f"{scope.dataset.dataset_id}@{scope.dataset.dataset_version}",
            "ci_lower": interval["lower"] if interval is not None else None,
            "ci_upper": interval["upper"] if interval is not None else None,
        }
        payload.pop("result_ref", None)
        if state is MetricResultStatus.MEASURABLE:
            payload["result_ref"] = _MetricResultRef.from_result(row).locator
        return payload

    def result(self, task_id: str, batch_id: str, *, timeout_s: float) -> dict[str, Any]:
        if self.row is None or (self.row["task_id"], self.row["batch_id"]) != (task_id, batch_id):
            _fail("不能读取未绑定的指标批次")
        return self.row


class HttpDiagnosticMetricRunTool:
    """注册到 Action 的 metric.run。

    client 基址指向指标管理 API 根路径。真实运行装配时传入 is_mock=False。
    本机离线回放可同时启用 offline_replay，在模拟运行中使用实际的 HTTP 结果回查。
    """

    spec = METRIC_RUN_SPEC

    def __init__(
        self,
        client: httpx.Client,
        *,
        adapter_id: str,
        tested_system: str,
        track: Literal["PUBLIC", "PRIVATE"],
        level: TriggerLevel,
        metric_catalog: MetricCatalog,
        sampling: Mapping[str, Any],
        is_mock: bool = True,
        offline_replay: bool = False,
        policy: MetricTaskPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if type(is_mock) is not bool:
            raise ValueError("Metric 客户端的 is_mock 必须为布尔值")
        if type(offline_replay) is not bool:
            raise ValueError("Metric 客户端的 offline_replay 必须为布尔值")
        if offline_replay and (
            is_mock or client.base_url.host not in {"127.0.0.1", "::1"}
            or client.follow_redirects or client.trust_env
        ):
            raise ValueError("离线 HTTP 评测须使用实模式环回客户端，禁用重定向及环境代理")
        self.client = client
        self.adapter_id = adapter_id
        self.tested_system = tested_system
        self.track = track
        self.level = level
        self.metric_catalog = metric_catalog
        self.sampling = dict(sampling)
        self.is_mock = is_mock
        self.offline_replay = offline_replay
        self.policy = policy
        self.monotonic = monotonic
        self.sleep = sleep

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        self._fail("metric.run 需要规划和诊断上下文", "METRIC_CONTEXT_REQUIRED")

    def _fail(self, message: str, code: str) -> NoReturn:
        _fail(message, code, is_mock=self.is_mock)

    def _can_sample(self, item: DatasetCatalogItem) -> bool:
        """题库是否支持本次轨道、采样策略与数量。"""
        strategy = self.sampling.get("strategy")
        count = item.case_count if strategy == "all" else self.sampling.get("count")
        return (
            item.track == self.track
            and strategy in item.sampling_constraints.strategies
            and type(count) is int and 0 < count
            <= min(item.case_count, item.sampling_constraints.max_sample_size)
        )

    def bind_catalog(self, snapshot: DatasetCatalogSnapshot) -> dict[str, Any]:
        """按本轮目录设置 metric.run 的指标枚举；校验与修正重试共用该规格。"""
        available: dict[str, list[str]] = {}
        for code in sorted(_QA_METRICS):
            if (
                not self.metric_catalog.is_available(code)
                or self.level.value not in self.metric_catalog.trigger_levels_of(code)
            ):
                continue
            datasets = [
                item.dataset_id for item in snapshot.items
                if item.dataset_id in KNOWN_METRICS[code].datasets and self._can_sample(item)
            ]
            if datasets:
                available[code] = datasets
        self.spec = METRIC_RUN_SPEC.model_copy(deep=True)
        allowed = available
        self.spec.params_schema["properties"]["metric_id"]["enum"] = sorted(
            name for name, code in METRIC_ID_MAP.items() if code in allowed
        )
        return {
            "trigger_level": self.level.value,
            "datasets_by_metric": available,
            "sampling": {key: self.sampling[key] for key in ("strategy", "count", "seed")
                         if key in self.sampling},
        }

    def plan_errors(self, ctx: RunContext) -> tuple[str, ...]:
        """在发出网络请求前，逐步复用范围校验复核整份计划的 metric 步骤。"""
        errors = []
        for step in ctx.recipe.steps:
            if step.tool == self.spec.name:
                try:
                    self._scope(ctx, step.params)
                except ToolCallFailed as exc:
                    errors.append(f"step {step.step_id}: {exc.error_code} {exc.message}")
        return tuple(errors)

    def _scope(
        self, ctx: RunContext, params: dict[str, Any], *, check_availability: bool = True,
    ) -> _Evaluation:
        if ctx.is_mock is not (self.is_mock or self.offline_replay):
            self._fail("Metric 客户端来源与运行上下文不一致", "METRIC_SCOPE_REQUIRED")
        raw_metric_id = params.get("metric_id")
        definition = describe(raw_metric_id) if isinstance(raw_metric_id, str) else None
        if (
            definition is None
            or definition.code not in _QA_METRICS
            or ctx.recipe is None
            or ctx.target_id != self.tested_system
        ):
            self._fail("Metric 请求须绑定本轮计划的 QA 诊断及目标系统", "METRIC_SCOPE_REQUIRED")
        metric_id = definition.code
        level = self.level.value
        if params.get("trigger_level", level) != level or check_availability and (
            not self.metric_catalog.is_available(metric_id)
            or level not in self.metric_catalog.trigger_levels_of(metric_id)
        ):
            self._fail("指标目录不支持所选触发级别", "METRIC_TRIGGER_UNSUPPORTED")
        requested = params.get("dataset_version")
        slots = [
            ref
            for ref in ctx.recipe.dataset_refs
            if ref.dataset_id in definition.datasets
            and requested in (None, ref.dataset_version, f"{ref.dataset_id}@{ref.dataset_version}")
        ]
        if len(slots) != 1 or slots[0].dataset_version.strip().lower() in {"latest", "*", ""}:
            self._fail("须绑定一个已规划题库的确切版本", "METRIC_SCOPE_REQUIRED")
        dataset = slots[0]
        sampling = dict(self.sampling)
        strategy = sampling.get("strategy")
        snapshot = ctx.dataset_catalog_snapshot
        if snapshot is None:
            code = "METRIC_SAMPLING_UNSUPPORTED" if strategy == "all" else "METRIC_SCOPE_REQUIRED"
            self._fail("指标任务需要题库目录快照", code)
        item = snapshot.find(dataset.dataset_id)
        if (
            item is None
            or item.dataset_version != dataset.dataset_version
            or item.track != self.track
        ):
            self._fail("题库版本或轨道与目录快照不一致", "METRIC_SCOPE_REQUIRED")
        if not self._can_sample(item):
            self._fail("题库不支持本次采样策略或数量", "METRIC_SAMPLING_UNSUPPORTED")
        if strategy == "all":
            expected_strategy, selected_count = "all", item.case_count
        else:
            selected_count = sampling.get("count")
            seed = sampling.get("seed", 0)
            expected_strategy = f"{strategy}:count={selected_count}:seed={seed}"
        intent = ctx.recipe.sampling_intent
        if intent.stratification or intent.sample_size not in (None, selected_count):
            self._fail("采样意图无法映射为本次显式采样配置", "METRIC_SAMPLING_UNSUPPORTED")
        return _Evaluation(
            self.adapter_id,
            self.tested_system,
            self.track,
            metric_id,
            dataset,
            level,
            sampling,
            expected_strategy,
            selected_count,
        )

    def _runner(
        self, scope: _Evaluation, *, diagnostic_id: str | None = None,
    ) -> MetricTaskRunner:
        service = _HttpMetricTask(self.client, scope, self.monotonic, diagnostic_id=diagnostic_id)
        return MetricTaskRunner(
            service, is_mock=self.is_mock, policy=self.policy,
            monotonic=self.monotonic, sleep=self.sleep,
        )

    def case_rows(
        self, payload: Mapping[str, Any], *, limit: int = 200,
    ) -> list[dict[str, Any]]:
        """按已取回的指标结果拉取逐题明细（M05），供 v1.3 ``case_result`` 投影。

        作用域全部取自指标结果本身（被测系统/任务/适配器/题库），不另行拼装；
        分页按 ``next_cursor`` 续读，上限 ``limit`` 条，避免明细过大拖住整轮。
        """
        task_id = payload.get("task_id")
        datasets = payload.get("datasets")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ToolCallFailed(
                "逐题明细需要指标任务标识", probe=self.spec.name,
                error_code="METRIC_SCOPE_REQUIRED", detail={"retryable": False},
            )
        if not isinstance(datasets, list) or len(datasets) != 1 or not isinstance(datasets[0], dict):
            raise ToolCallFailed(
                "逐题明细需要唯一的题库分项", probe=self.spec.name,
                error_code="METRIC_SCOPE_REQUIRED", detail={"retryable": False},
            )
        dataset_id = datasets[0].get("dataset_id")
        metric_code = to_code(str(payload.get("metric_id") or ""))
        if not isinstance(dataset_id, str) or not dataset_id.strip() or not metric_code:
            raise ToolCallFailed(
                "逐题明细缺少指标或题库标识", probe=self.spec.name,
                error_code="METRIC_SCOPE_REQUIRED", detail={"retryable": False},
            )
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(rows) < limit:
            query: dict[str, str] = {
                "tested_system": str(payload.get("tested_system") or self.tested_system),
                "task_id": task_id,
                "adapter_id": str(payload.get("adapter_id") or self.adapter_id),
                "dataset_id": dataset_id,
                "result": "all",
                "limit": str(min(200, limit - len(rows))),
            }
            if cursor:
                query["cursor"] = cursor
            body = _request(
                self.client, "GET", f"metrics/{metric_code}/cases/list",
                self.policy.total_timeout_s if self.policy else 10.0, params=query,
            )
            items = body.get("items")
            if not isinstance(items, list):
                raise ToolCallFailed(
                    "逐题明细回包缺少 items", probe=self.spec.name,
                    error_code="METRIC_PROTOCOL_INVALID", detail={"retryable": False},
                )
            rows.extend(item for item in items if isinstance(item, dict))
            next_cursor = body.get("next_cursor")
            if not body.get("has_more") or not isinstance(next_cursor, str) or not next_cursor.strip():
                break
            cursor = next_cursor
        return rows[:limit]

    def invoke_for_step(
        self,
        ctx: RunContext,
        step: RecipeStep,
        params: dict[str, Any],
    ) -> ToolOutput:
        scope = self._scope(ctx, params)
        output = self._runner(scope).invoke_for_step(ctx, step, {**params, "metric_id": scope.metric_id})
        return self._with_case_summary(output)

    def _with_case_summary(self, output: ToolOutput) -> ToolOutput:
        """把逐题明细的确定性统计补进 evidence 摘要（P1）。

        逐题数据只落 ``case_result`` 表 LLM 是看不到的（归因读的是证据摘要）。
        这里用 ``cases/list`` 的逐题行做确定性统计（非 LLM 编造）并拼进 summary。
        取不到就原样返回，不影响主结果。
        """
        if not output.ok or not isinstance(output.payload, dict):
            return output
        try:
            rows = self.case_rows(output.payload, limit=200)
        except Exception:
            return output
        if not rows:
            return output

        def _state(item: Mapping[str, Any]) -> str:
            return str(item.get("result") or item.get("status") or "").lower()

        total = len(rows)
        passed = sum(1 for r in rows if _state(r) in ("pass", "passed"))
        failed = sum(1 for r in rows if _state(r) in ("fail", "failed"))
        zero_hit = sum(
            1 for r in rows
            if isinstance(r.get("hit_count"), (int, float))
            and not isinstance(r.get("hit_count"), bool) and int(r["hit_count"]) == 0
        )
        gold = sum(
            1 for r in rows
            if isinstance(r.get("gold_count"), (int, float))
            and not isinstance(r.get("gold_count"), bool) and int(r["gold_count"]) > 0
        )
        summary = (
            f"{output.summary}；逐题 {total} 题：{passed} pass / {failed} fail；"
            f"{zero_hit} 题 hit_count=0（gold_count>0 的 {gold} 题）"
        )
        return replace(output, summary=summary)

    def resume_for_step(
        self, ctx: RunContext, step: RecipeStep, observation: Mapping[str, Any],
    ) -> ToolOutput:
        """以原运行上下文和已受理记录续查任务，供运行控制器调用。"""
        if step.tool != self.spec.name or not isinstance(observation, Mapping):
            self._fail("指标续查需要原步骤的受理记录", "METRIC_RESUME_INVALID")
        diagnostic_id, request_key = metric_task_identity(ctx, step, is_mock=self.is_mock)
        scope = self._scope(ctx, step.params, check_availability=False)
        body = observation.get("metric_request")
        # 旧回执来自 Mock 运行，缺少来源字段时沿用 Mock 标记。
        if (
            observation.get("diagnostic_id") != diagnostic_id
            or observation.get("idempotency_key") != request_key
            or observation.get("is_mock", True) is not self.is_mock
            or not _schema("create").is_valid(body)
            or body != scope.create_body(diagnostic_id)
        ):
            self._fail("指标续查记录与原步骤或请求作用域不一致", "METRIC_RESUME_INVALID")
        receipt = _task_receipt(observation.get("request_receipt"), body, is_mock=self.is_mock)
        batch_id = observation.get("batch_id")
        retry_count = observation.get("request_retry_count", 0)
        if (
            observation.get("task_id") != receipt.task_id
            or receipt.task_id == diagnostic_id
            or (batch_id is not None and (
                not isinstance(batch_id, str) or not batch_id.strip()
                or batch_id in (receipt.task_id, diagnostic_id)
            ))
            or type(retry_count) is not int or not 0 <= retry_count <= 3
        ):
            self._fail("指标续查的任务、批次或重试记录无效", "METRIC_RESUME_INVALID")
        output = self._runner(scope, diagnostic_id=diagnostic_id).invoke_for_step(
            ctx, step, {**step.params, "metric_id": scope.metric_id},
            continuation=MetricTaskContinuation(receipt, batch_id, retry_count),
        )
        return self._with_case_summary(output)


def _retest_config_base_dir(config_path: Path) -> Path:
    """Anchor relative target paths at the config's project root.

    Configs conventionally live in ``<root>/config/*.json``, so relative target
    paths such as ``results/wiki_retrieval_config.json`` resolve against the
    parent of that ``config`` directory rather than the process working
    directory.  A config placed elsewhere anchors at its own directory.
    """
    directory = config_path.resolve().parent
    if directory.name == "config":
        return directory.parent
    return directory


def _current_version_reader(
    cfg: Mapping[str, Any], config_path: Path,
) -> Callable[[], str]:
    """Resolve old static versions and new target-backed version readers."""
    raw = cfg.get("current_version", "v2")
    if isinstance(raw, str):
        return lambda: raw
    if isinstance(raw, Mapping):
        from openkb_eval.evolve.report_store_retest import build_version_reader

        return build_version_reader(raw, base_dir=_retest_config_base_dir(config_path))
    raise ValueError("current_version 须为固定字符串或版本读取器对象")


def build_http_retest_coordinator(store: Any, config_path: Any, *,
                                  actor_id: str = "executor") -> Any:
    """Build the HTTP verification coordinator (kept in the declared transport module).

    Old configurations keep the static ``baseline_version``/``current_version``
    strings.  New configurations may make ``current_version`` a target-backed
    object (for example ``{"kind": "retrieval_config", ...}``) so it follows
    the real target after apply and rollback; ``baseline_version`` must remain
    the fixed digest of the original baseline config.  Building the coordinator
    only constructs a client and closures: no request is sent until a revoke
    (or an explicit manual retest) actually invokes the provider.
    """
    from datetime import timedelta
    import os

    from openkb_eval.evolve.rollback_retest import (
        HttpRollbackRetestProvider,
        RollbackRetestCoordinator,
        parse_gain_settings,
    )
    from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric
    from openkb_eval.evolve.verification_metric import VerificationScope

    config_path = Path(config_path)
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("真实复测配置须为 JSON 对象")
    gain_policy, gain_period, gain_actor_id = parse_gain_settings(cfg)
    baseline_version = cfg.get("baseline_version", "v1")
    if not isinstance(baseline_version, str) or not baseline_version.strip():
        raise ValueError("baseline_version 须为配置中固定的非空摘要字符串")
    current_version = _current_version_reader(cfg, config_path)
    token = os.environ.get(str(cfg.get("token_env") or ""), "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = httpx.Client(
        base_url=str(cfg["base_url"]).rstrip("/") + "/",
        timeout=float(cfg.get("timeout_s", 10)), headers=headers,
        follow_redirects=False, trust_env=False,
    )
    transport = VerificationTransport(client=client, timeout_s=float(cfg.get("timeout_s", 10)))
    scope = VerificationScope(
        target_id=cfg["target_id"], adapter_id=cfg["adapter_id"], track=cfg["track"],
        datasets=(DatasetRef(
            dataset_id=cfg["dataset_id"], dataset_version=cfg["dataset_version"],
        ),),
        sampling_ref=str(cfg.get("sampling_ref", "all")),
    )
    metric_ids = tuple(cfg["metric_ids"])
    metric = HttpVerificationMetric(
        transport, scope=scope, metric_ids=metric_ids,
        level=TriggerLevel(str(cfg.get("level", "T2"))),
        baseline_version=lambda _task, _batch: baseline_version,
        current_version=current_version,
        offline_replay=bool(cfg.get("offline_replay", False)),
    )
    provider = HttpRollbackRetestProvider(
        metric, baseline_task_id=cfg["baseline_task_id"],
        baseline_batch_id=cfg["baseline_batch_id"],
    )
    return RollbackRetestCoordinator(
        store, provider, actor_id=actor_id,
        window=timedelta(seconds=float(cfg.get("window_s", 3600))),
        metric_ids=metric_ids, max_polls=int(cfg.get("max_polls", 10)),
        gain_policy=gain_policy, gain_period=gain_period, gain_actor_id=gain_actor_id,
    )


def read_http_baseline_for_qualification(
    cfg: Mapping[str, Any], config_path: Path,
) -> dict[str, Any]:
    """Read one existing HTTP baseline through the declared metric transport.

    Pre-implementation baseline checks must not open their own network client;
    they reuse the same ``HttpVerificationMetric.read_baseline`` path as the
    real retest provider.  The returned batch is unmodified.
    """
    from datetime import timedelta
    import os

    from openkb_eval.evolve.rollback_retest import HttpRollbackRetestProvider
    from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric
    from openkb_eval.evolve.verification_metric import VerificationScope

    baseline_version = str(cfg.get("baseline_version") or "").strip()
    if not baseline_version:
        raise ValueError("baseline_version 必须为配置中冻结的非空摘要")
    current_version = _current_version_reader(cfg, config_path)
    token = os.environ.get(str(cfg.get("token_env") or ""), "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = httpx.Client(
        base_url=str(cfg["base_url"]).rstrip("/") + "/",
        timeout=float(cfg.get("timeout_s", 10)), headers=headers,
        follow_redirects=False, trust_env=False,
    )
    try:
        transport = VerificationTransport(client=client, timeout_s=float(cfg.get("timeout_s", 10)))
        scope = VerificationScope(
            target_id=cfg["target_id"], adapter_id=cfg["adapter_id"], track=cfg["track"],
            datasets=(DatasetRef(
                dataset_id=cfg["dataset_id"], dataset_version=cfg["dataset_version"],
            ),),
            sampling_ref=str(cfg.get("sampling_ref", "all")),
        )
        metric_ids = tuple(cfg["metric_ids"])
        metric = HttpVerificationMetric(
            transport, scope=scope, metric_ids=metric_ids,
            level=TriggerLevel(str(cfg.get("level", "T2"))),
            baseline_version=lambda _task, _batch: baseline_version,
            current_version=current_version,
            offline_replay=False,
        )
        provider = HttpRollbackRetestProvider(
            metric, baseline_task_id=str(cfg["baseline_task_id"]),
            baseline_batch_id=str(cfg["baseline_batch_id"]),
        )
        batch = provider.read_baseline(str(cfg["baseline_task_id"]), str(cfg["baseline_batch_id"]))
        return {
            "batch": batch,
            "baseline_version": baseline_version,
            "current_version": current_version,
        }
    finally:
        client.close()
