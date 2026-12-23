"""Real rollback-retest provider backed by the metrics runner and report store.

This adapter deliberately lives in EvalAgent.  It reads the authoritative
baseline from an existing report store (including the new 1fc5981 schema), and
for every rollback it executes ``scripts/metrics_run_adapter.py`` from the
configured dependency checkout against the real target.  The dependency files
are not modified; runner output goes to a per-request directory below
``retests_dir``.

The small SQLite ledger in ``retests_dir`` is the provider's own durable
idempotency record.  A retest operation id is stable for the lifecycle request
id, while the actual new RUN id and new batch id are read back from the fresh
report store only after the runner has completed.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import quote
import json
import os
import re
import sqlite3
import subprocess
import sys

from pydantic import ValidationError

from openkb_eval.agent_core.models import DatasetRef, MetricResultStatus
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.verification_metric import (
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)


_TERMINAL = {"completed", "partial", "failed", "no_results"}
_RUN_RE = re.compile(r"^RUN-[0-9]{8}-[0-9]{4}$")
_TASK_RE = re.compile(r"^RETEST-[0-9a-f]{20}$")


def _utc(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("完成时间缺失")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("完成时间缺少时区")
    return parsed.astimezone(timezone.utc)


def _store_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_store_uri(path), uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _load_batch(path: Path, *, batch_id: str | None = None) -> tuple[str, str, dict[str, Any]] | None:
    """Return ``(run_id, batch_id, payload)`` from a report store, read-only."""
    if not path.is_file():
        return None
    try:
        # sqlite3.Connection.__enter__ only manages a transaction; it does not
        # close the connection.  This helper creates and therefore owns it.
        with closing(_read_only(path)) as conn:
            if batch_id is None:
                row = conn.execute(
                    "SELECT b.batch_id, b.payload, r.run_id FROM eval_batches AS b "
                    "JOIN eval_batch_runs AS r ON r.batch_id = b.batch_id "
                    "ORDER BY b.rowid DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT b.batch_id, b.payload, r.run_id FROM eval_batches AS b "
                    "JOIN eval_batch_runs AS r ON r.batch_id = b.batch_id "
                    "WHERE b.batch_id = ?",
                    (batch_id,),
                ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return str(row["run_id"]), str(row["batch_id"]), payload


class ReportStoreRetestProvider:
    """Execute and query real retests; never synthesizes a metric result."""

    def __init__(
        self,
        *,
        baseline_store: str | Path,
        baseline_task_id: str,
        baseline_batch_id: str,
        baseline_system_version: str,
        current_version: Callable[[], str],
        dependency_root: str | Path,
        adapter_config: str | Path,
        base_url: str,
        qa_path: str | Path,
        dataset_id: str,
        dataset_version: str,
        target_id: str,
        adapter_id: str,
        track: str,
        metric_ids: Sequence[str],
        retests_dir: str | Path,
        token_env: str | None = None,
        runner_script: str | Path | None = None,
        python_executable: str | None = None,
        level: str = "T2",
        formal: bool = True,
        timeout_s: float = 300.0,
        prefix: str = "s4_candidates",
    ) -> None:
        self.baseline_store = Path(baseline_store).resolve()
        self.baseline_task_id = str(baseline_task_id).strip()
        self.baseline_batch_id = str(baseline_batch_id).strip()
        self.baseline_system_version = str(baseline_system_version).strip()
        if not self.baseline_task_id or not self.baseline_batch_id or not self.baseline_system_version:
            raise ValueError("真实复测需要固定的基线任务、批次与系统版本")
        if not _RUN_RE.fullmatch(self.baseline_task_id):
            raise ValueError("基线任务标识须为 report store 的真实 RUN 编号")
        self.current_version = current_version
        self.dependency_root = Path(dependency_root).resolve()
        self.runner_script = Path(
            runner_script or self.dependency_root / "scripts" / "metrics_run_adapter.py"
        ).resolve()
        self.adapter_config = Path(adapter_config).resolve()
        self.qa_path = Path(qa_path).resolve()
        self.base_url = str(base_url).rstrip("/")
        self.dataset_id = str(dataset_id)
        self.dataset_version = str(dataset_version)
        self.target_id = str(target_id)
        self.adapter_id = str(adapter_id)
        self.track = str(track)
        if self.track not in {"PUBLIC", "PRIVATE"}:
            raise ValueError("真实复测仅支持 PUBLIC/PRIVATE 轨道")
        self.metric_ids = tuple(sorted({str(code) for code in metric_ids}))
        if not self.metric_ids:
            raise ValueError("真实复测至少需要一个指标")
        self.retests_dir = Path(retests_dir).resolve()
        self.retests_dir.mkdir(parents=True, exist_ok=True)
        self.token_env = str(token_env or "").strip()
        if self.token_env and not os.environ.get(self.token_env):
            raise ValueError(f"缺少运行时令牌环境变量：{self.token_env}")
        self.python_executable = python_executable or sys.executable
        self.level = str(level)
        self.formal = bool(formal)
        self.timeout_s = float(timeout_s)
        if self.timeout_s <= 0:
            raise ValueError("真实复测超时须为正数")
        self.prefix = str(prefix).strip() or "s4_candidates"
        for label, path in (
            ("基线 report store", self.baseline_store),
            ("真实 metrics runner", self.runner_script),
            ("adapter 配置", self.adapter_config),
            ("QA 题集", self.qa_path),
        ):
            if not path.is_file():
                raise ValueError(f"{label}不存在：{path}")
        if not self.base_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("真实复测只允许访问租户本机受控探针入口")
        digest = sha256(self.qa_path.read_bytes()).hexdigest()[:16]
        if digest != self.dataset_version:
            raise ValueError("QA 题集版本与锁定的数据集版本不一致")
        self.scope = VerificationScope(
            target_id=self.target_id, adapter_id=self.adapter_id, track=self.track,
            datasets=(DatasetRef(dataset_id=self.dataset_id, dataset_version=self.dataset_version),),
            sampling_ref="all",
        )
        self.ledger_path = self.retests_dir / "retest_ledger.sqlite3"
        self._initialize_ledger()

    # --------------------------------------------------------------- ledger

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.ledger_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _initialize_ledger(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS retest_requests ("
                "request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE, "
                "request_json TEXT NOT NULL, status TEXT NOT NULL, out_dir TEXT NOT NULL, "
                "run_id TEXT, batch_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "error TEXT)"
            )

    @staticmethod
    def _fingerprint(request: VerificationRequest) -> str:
        body = request.model_dump(mode="json", exclude={"task_id"})
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _task_id(request_id: str) -> str:
        return "RETEST-" + sha256(request_id.encode("utf-8")).hexdigest()[:20]

    def _claim(self, request: VerificationRequest) -> sqlite3.Row:
        request_id = request.binding.request_id
        fingerprint = self._fingerprint(request)
        now = utcnow().isoformat()
        task_id = self._task_id(request_id)
        out_dir = self.retests_dir / "requests" / sha256(request_id.encode("utf-8")).hexdigest()[:24]
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM retest_requests WHERE request_id = ?", (request_id,),
                ).fetchone()
                if row is not None:
                    if row["fingerprint"] != fingerprint:
                        raise ProposalLifecycleError(
                            "RETEST_REQUEST_CONFLICT", "同一复测请求标识已绑定其他参数",
                        )
                    return row
                conn.execute(
                    "INSERT INTO retest_requests(request_id, fingerprint, task_id, request_json, "
                    "status, out_dir, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (request_id, fingerprint, task_id, request.model_dump_json(), "pending",
                     str(out_dir), now, now),
                )
                row = conn.execute(
                    "SELECT * FROM retest_requests WHERE request_id = ?", (request_id,),
                ).fetchone()
                return row
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def _update(self, request_id: str, **values: Any) -> None:
        values["updated_at"] = utcnow().isoformat()
        columns = ", ".join(f"{key} = ?" for key in values)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE retest_requests SET {columns} WHERE request_id = ?",
                (*values.values(), request_id),
            )

    # ------------------------------------------------------------ validation

    def _invalid(self, message: str) -> ProposalLifecycleError:
        return ProposalLifecycleError("VERIFICATION_METRIC_MISMATCH", message)

    def _check_request(self, request: VerificationRequest) -> None:
        if (
            request.scope != self.scope or request.is_mock
            or request.source_task_id != self.baseline_task_id
            or request.source_batch_id != self.baseline_batch_id
            or set(request.metric_versions) != set(self.metric_ids)
        ):
            raise self._invalid("复测范围、基线或指标与锁定的真实批次不符")
        try:
            now_version = self.current_version()
        except Exception as exc:
            raise self._invalid("无法读取当前目标的真实版本") from exc
        if now_version != request.system_version:
            raise self._invalid("当前目标版本与撤销恢复版本不一致")
        if not request.cycle.starts_at <= utcnow() < request.cycle.ends_at:
            raise ProposalLifecycleError("VERIFICATION_CYCLE_NOT_ACTIVE", "复测窗口不在有效期内")

    def _batch(
        self, run_id: str, batch_id: str, payload: dict[str, Any], *, task_id: str,
        system_version: str, request: VerificationRequest | None, store_path: Path,
    ) -> VerificationMetricBatch | None:
        status = payload.get("status")
        if status not in _TERMINAL:
            return None
        if not _RUN_RE.fullmatch(run_id):
            raise self._invalid("RUN 编号不符合 report store 格式")
        scope = payload.get("scope") or {}
        if (
            scope.get("tested_system") != self.target_id
            or scope.get("adapter_id") != self.adapter_id
            or scope.get("track") != self.track
        ):
            raise self._invalid("批次目标、适配器或轨道与锁定作用域不一致")
        measured_at = _utc(payload.get("finished_at"))
        results = payload.get("results") or []
        store_fp = sha256(str(store_path.resolve()).encode("utf-8")).hexdigest()[:16]
        converted: list[VerificationMetricResult] = []
        for code in self.metric_ids:
            matches = [
                row for row in results
                if isinstance(row, dict) and to_code(str(row.get("metric_id") or "")) == code
            ]
            if len(matches) != 1:
                raise self._invalid(f"指标 {code} 在真实批次中不唯一或缺失")
            row = matches[0]
            if (
                row.get("tested_system") != self.target_id
                or row.get("adapter_id") != self.adapter_id
                or row.get("track") != self.track
            ):
                raise self._invalid("指标结果超出锁定的目标或轨道")
            datasets = row.get("datasets") or []
            if len(datasets) != 1 or not isinstance(datasets[0], dict):
                raise self._invalid("指标结果须唯一绑定一个题库分项")
            dataset = datasets[0]
            if (
                dataset.get("dataset_id") != self.dataset_id
                or dataset.get("version") != self.dataset_version
                or dataset.get("sampling_strategy") != "all"
            ):
                raise self._invalid("指标结果的数据集版本或采样策略与锁定方案不符")
            provenance = row.get("provenance") or {}
            if provenance.get("trigger_level") != self.level:
                raise self._invalid("指标结果的触发档位与本次复测不符")
            registry_version = provenance.get("registry_version")
            scoring_version = provenance.get("scoring_version")
            if not all(isinstance(value, str) and value.strip()
                       for value in (registry_version, scoring_version)):
                raise self._invalid("指标结果缺少计算口径版本")
            if provenance.get("system_version") and provenance["system_version"] != system_version:
                raise self._invalid("指标回包中的系统版本与恢复版本不符")
            if request is not None and row.get("diagnostic_id") is not None:
                raise self._invalid("正式复测不得返回诊断关联结果")
            value = row.get("value")
            reason = row.get("reason")
            sample = row.get("sample") or {}
            coverage = row.get("coverage") or {}
            qualification = row.get("qualification") or {}
            valid = sample.get("valid_count")
            state = MetricResultStatus.MEASURABLE
            if row.get("status") in {"na", "failed"}:
                state = MetricResultStatus.N_A if row.get("status") == "na" else MetricResultStatus.FAILED
            elif (
                status != "completed" or not coverage.get("complete")
                or not isinstance(valid, int) or valid <= 0 or value is None
            ):
                state, reason = MetricResultStatus.UNCERTAIN, reason or "批次或有效样本不完整"
            elif (
                row.get("diagnostic_id") is not None
                or row.get("record_kind") != "formal"
                or qualification.get("reportable") is not True
                or str(provenance.get("material_origin") or "").startswith("synthetic")
            ):
                state, reason = MetricResultStatus.UNCERTAIN, reason or "诊断或未入档结果不能作为正式验证依据"
            interval = row.get("confidence_interval") or {}
            locator = (
                f"report-store://{quote(batch_id, safe='')}/{code}"
                f"?run={quote(run_id, safe='')}&task={quote(task_id, safe='')}"
                f"&evidence={store_fp}"
            )
            try:
                converted.append(VerificationMetricResult(
                    metric_id=code,
                    metric_version=f"{registry_version}:{scoring_version}",
                    unit=row["unit"], status=state, value=value, sample_size=valid,
                    result_ref=locator, reason=reason or None, dataset_id=self.dataset_id,
                    ci_lower=interval.get("lower"), ci_upper=interval.get("upper"),
                ))
            except ValidationError as exc:
                raise self._invalid("指标结果字段不完整或不合法") from exc
        return VerificationMetricBatch(
            task_id=task_id, batch_id=batch_id, scope=self.scope,
            measured_at=measured_at, metrics=tuple(converted),
            system_version=system_version, is_mock=False,
            retest=request.binding if request is not None else None,
        )

    # --------------------------------------------------------------- protocol

    def baseline(self, record: Any) -> VerificationMetricBatch:
        batch = self.read_baseline(self.baseline_task_id, self.baseline_batch_id)
        if batch is None:
            raise ProposalLifecycleError("METRIC_BASELINE_UNAVAILABLE", "真实 report store 中找不到基线批次")
        return batch

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None:
        if (task_id, batch_id) != (self.baseline_task_id, self.baseline_batch_id):
            raise self._invalid("只允许读取配置锁定的真实基线批次")
        loaded = _load_batch(self.baseline_store, batch_id=batch_id)
        if loaded is None:
            return None
        run_id, stored_batch_id, payload = loaded
        if run_id != task_id or stored_batch_id != batch_id:
            raise self._invalid("report store 的基线 RUN/批次映射与配置不一致")
        batch = self._batch(
            run_id, batch_id, payload, task_id=task_id,
            system_version=self.baseline_system_version, request=None, store_path=self.baseline_store,
        )
        if batch is None:
            raise self._invalid("基线批次尚未完成")
        return batch

    def submit(self, request: VerificationRequest) -> str:
        self._check_request(request)
        row = self._claim(request)
        if row["status"] == "completed":
            return str(row["task_id"])
        return self._execute_claimed(request, row)

    def lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        self._check_request(request)
        row = self._claim(request)
        if request.task_id is not None and request.task_id != row["task_id"]:
            raise self._invalid("复测任务标识与提供器账本不一致")
        if row["status"] == "completed":
            return self._completed_batch(request, row, self._load_completed(Path(row["out_dir"])))
        recovered = self._load_completed(Path(row["out_dir"]))
        if recovered is not None:
            run_id, batch_id, payload = recovered
            self._update(request.binding.request_id, status="completed", run_id=run_id,
                         batch_id=batch_id, error=None)
            with closing(self._connect()) as fresh_db:
                fresh = fresh_db.execute(
                    "SELECT * FROM retest_requests WHERE request_id = ?",
                    (request.binding.request_id,),
                ).fetchone()
            return self._completed_batch(request, fresh, recovered)
        self._execute_claimed(request, row)
        with closing(self._connect()) as fresh_db:
            fresh = fresh_db.execute(
                "SELECT * FROM retest_requests WHERE request_id = ?",
                (request.binding.request_id,),
            ).fetchone()
        return self._completed_batch(request, fresh, self._load_completed(Path(row["out_dir"])))

    # ------------------------------------------------------------- execution

    def _completed_batch(
        self, request: VerificationRequest, row: sqlite3.Row,
        loaded: tuple[str, str, dict[str, Any]] | None,
    ) -> VerificationMetricBatch:
        if row["status"] != "completed" or loaded is None:
            raise self._invalid("提供器账本已完成但找不到真实复测批次")
        run_id, batch_id, payload = loaded
        if (run_id, batch_id) != (row["run_id"], row["batch_id"]):
            raise self._invalid("提供器账本与 report store 的 RUN/批次不一致")
        batch = self._batch(
            run_id, batch_id, payload, task_id=str(row["task_id"]),
            system_version=request.system_version, request=request,
            store_path=Path(row["out_dir"]) / "report_store.db",
        )
        if batch is None:
            raise self._invalid("已登记的复测批次不是终态")
        return batch

    @staticmethod
    def _load_completed(out_dir: Path) -> tuple[str, str, dict[str, Any]] | None:
        loaded = _load_batch(out_dir / "report_store.db")
        if loaded is None:
            return None
        run_id, batch_id, payload = loaded
        if payload.get("status") != "completed" or not payload.get("finished_at"):
            return None
        return run_id, batch_id, payload

    def _execute_claimed(self, request: VerificationRequest, row: sqlite3.Row) -> str:
        request_id = request.binding.request_id
        out_dir = Path(row["out_dir"])
        recovered = self._load_completed(out_dir)
        if recovered is None:
            self._update(request_id, status="running", error=None)
            try:
                self._run_metrics_runner(out_dir)
            except TimeoutError as exc:
                self._update(request_id, status="unknown", error="runner timeout")
                raise exc
            except Exception as exc:
                self._update(request_id, status="failed", error=f"{type(exc).__name__}: {exc}"[:800])
                raise
            recovered = self._load_completed(out_dir)
            if recovered is None:
                self._update(request_id, status="failed", error="runner produced no completed batch")
                raise ProposalLifecycleError(
                    "METRIC_SUBMISSION_REJECTED", "真实指标 runner 未产出可读取的 completed 批次",
                )
        run_id, batch_id, _payload = recovered
        self._update(request_id, status="completed", run_id=run_id, batch_id=batch_id, error=None)
        return str(row["task_id"])

    def _run_metrics_runner(self, out_dir: Path) -> None:
        runs_dir = out_dir / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        store_path = out_dir / "report_store.db"
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {
                "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "WINDIR",
                "LOCALAPPDATA", "USERPROFILE", "APPDATA", "COMSPEC",
            }
        }
        token = os.environ.get(self.token_env, "") if self.token_env else ""
        env.update({
            "PYTHONPATH": str(self.dependency_root / "src"),
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            # Redirect every runner side effect (shared input, auto-agent state)
            # away from the read-only dependency checkout.
            "OPENKB_EVAL_ROOT": str(out_dir / "runner_root"),
            "OPENKB_EVAL_AGENT_SHARED_DB": str(out_dir / "agent_shared_v13.sqlite3"),
            "OPENKB_EVAL_AGENT_AUTO_STATE_DIR": str(out_dir / "agent_auto_runs"),
            # 经评测侧统一探针服务重算（非本机 FastGPT 本体 8091）：
            # metrics_run_adapter 的 fg_whitebox 分支读取该环境变量作为探针入口。
            "OPENKB_EVAL_PROBE_SERVICE_URL": self.base_url,
        })
        if token:
            env["OPENKB_EVAL_PROBE_TOKEN"] = token
        command = [
            self.python_executable, "-B", str(self.runner_script),
            "--adapter", "fg_whitebox",
            "--qa", str(self.qa_path),
            "--trigger-level", self.level, "--quiet",
            "--out", str(runs_dir), "--store", str(store_path),
            "--no-live", "--kb", self.prefix,
        ]
        if self.formal:
            command.append("--formal")
        log_path = out_dir / "runner.log"
        try:
            with log_path.open("ab") as log:
                completed = subprocess.run(
                    command, cwd=self.dependency_root, env=env,
                    stdout=log, stderr=subprocess.STDOUT, timeout=self.timeout_s,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("真实指标 runner 超时") from exc
        if completed.returncode != 0:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-700:]
            raise ProposalLifecycleError(
                "METRIC_SUBMISSION_REJECTED",
                f"真实指标 runner 退出码 {completed.returncode}：{tail.strip()}",
            )
        if not store_path.is_file():
            raise ProposalLifecycleError("METRIC_SUBMISSION_REJECTED", "真实指标 runner 未写入报告档案")


def build_version_reader(
    config: Mapping[str, Any], *, base_dir: str | Path | None = None,
) -> Callable[[], str]:
    """Build a fresh-read version callable from a ``current_version`` object.

    The returned callable reads the controlled target on every invocation, so a
    config change is reflected immediately and a successful rollback makes the
    restored digest visible again.  Relative target paths are anchored at
    ``base_dir`` when provided; without it the historical process-cwd behaviour
    of the report-store runner configuration is preserved.
    """
    if not isinstance(config, Mapping):
        raise ValueError("current_version 配置须为对象")
    kind = str(config.get("kind") or "").strip()
    target_id = config.get("target_id")
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("current_version.target_id 不能为空")
    base = Path(base_dir) if base_dir is not None else None

    def _path(key: str) -> Path:
        path = Path(str(config[key]))
        return path if path.is_absolute() or base is None else base / path

    if kind == "metric_target":
        from openkb_eval.evolve.metric_target_executor import MetricTargetExecutor
        executor = MetricTargetExecutor(_path("database_path"), target_id=target_id)
    elif kind == "judge_calibration":
        from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor
        executor = JudgeCalibrationExecutor(_path("path"), target_id=target_id)
    elif kind == "redteam_library":
        from openkb_eval.evolve.redteam_library_executor import RedTeamLibraryExecutor
        executor = RedTeamLibraryExecutor(_path("directory"), target_id=target_id)
    elif kind == "retrieval_config":
        from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor
        executor = RetrievalConfigExecutor(_path("path"), target_id=target_id)
    else:
        raise ValueError(
            "current_version.kind 须为 metric_target/judge_calibration/redteam_library/retrieval_config"
        )
    return executor.current_version


def _version_reader(config: Mapping[str, Any]) -> Callable[[], str]:
    """Backward-compatible alias for :func:`build_version_reader`."""
    return build_version_reader(config)


def build_report_store_retest_coordinator(
    store: Any, config_path: str | Path, *, actor_id: str = "executor",
) -> Any:
    """Build a coordinator from a secret-free JSON provider configuration."""
    from datetime import timedelta
    from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator

    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("真实复测配置须为 JSON 对象")
    current_version = _version_reader(cfg.get("current_version") or {})
    qa_path = Path(cfg["qa_path"])
    dataset_version = sha256(qa_path.read_bytes()).hexdigest()[:16]
    provider = ReportStoreRetestProvider(
        baseline_store=cfg["baseline_store"],
        baseline_task_id=cfg["baseline_task_id"],
        baseline_batch_id=cfg["baseline_batch_id"],
        baseline_system_version=cfg["baseline_system_version"],
        current_version=current_version,
        dependency_root=cfg["dependency_root"],
        adapter_config=cfg["adapter_config"],
        base_url=cfg["base_url"],
        qa_path=qa_path,
        dataset_id=cfg["dataset_id"],
        dataset_version=dataset_version,
        target_id=cfg["target_id"],
        adapter_id=cfg["adapter_id"],
        track=cfg["track"],
        metric_ids=tuple(cfg["metric_ids"]),
        retests_dir=cfg["retests_dir"],
        token_env=cfg.get("token_env"),
        runner_script=cfg.get("runner_script"),
        python_executable=cfg.get("python_executable"),
        level=str(cfg.get("level", "T2")),
        formal=bool(cfg.get("formal", True)),
        timeout_s=float(cfg.get("timeout_s", 300.0)),
        prefix=str(cfg.get("prefix") or cfg.get("target_id") or "s4_candidates"),
    )
    return RollbackRetestCoordinator(
        store, provider, actor_id=str(cfg.get("actor_id") or actor_id),
        window=timedelta(seconds=float(cfg.get("window_s", 3600))),
        metric_ids=tuple(cfg.get("metric_ids") or ()),
        max_polls=int(cfg.get("max_polls", 10)),
    )


__all__ = [
    "ReportStoreRetestProvider", "build_report_store_retest_coordinator",
    "build_version_reader",
]
