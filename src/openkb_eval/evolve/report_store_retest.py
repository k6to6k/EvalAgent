"""Real rollback-retest provider backed by the metrics runner and report store.

This adapter deliberately lives in EvalAgent.  It reads the authoritative
baseline from an existing report store (including the new 1fc5981 schema), and
for every rollback it executes ``scripts/metrics_run_adapter.py`` from the
configured dependency checkout against the real target.  The dependency files
are not modified; runner output goes to a per-request directory below
``retests_dir``.

The small SQLite ledger in ``retests_dir`` is the provider's own durable
idempotency record and execution lease.  A retest operation id is stable for
the lifecycle request id, while the actual new RUN id and new batch id are read
back from the fresh report store only after the runner has completed.

Concurrency contract: exactly one *live* executor may run the runner for a
request.  Execution is claimed under ``BEGIN IMMEDIATE`` with a conditional
``UPDATE`` that also takes over a stale ``running`` lease.  The owner
heartbeats its lease while the runner is alive; other callers wait for the
owner or for a completed artifact.  A completed ``report_store.db`` in the
request directory is always recovered before any new execution is attempted,
so a crash after the runner committed but before the ledger was updated can
never cause a second run.  Attempts are bounded by ``max_attempts`` so a
permanently failing runner cannot be resubmitted without limit.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
import threading
import time
import uuid

from pydantic import ValidationError

from openkb_eval.agent_core.models import DatasetRef, MetricResultStatus
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.retest_runner_compat import (
    ReportBatch,
    RunnerCapabilities,
    backfill_unknown_target,
    probe_runner_capabilities,
    scan_report_store,
)
from openkb_eval.evolve.verification_metric import (
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)


_TERMINAL = {"completed", "partial", "failed", "no_results"}
_USABLE_BATCH_STATUSES = frozenset({"completed", "partial"})
_RUN_RE = re.compile(r"^RUN-[0-9]{8}-[0-9]{4}$")
_TASK_RE = re.compile(r"^RETEST-[0-9a-f]{20}$")
_CLAIMABLE_STATUSES = frozenset({"pending", "unknown", "failed", "running"})
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|%([A-Za-z_][A-Za-z0-9_]*)%")
_CONFIG_PATH_FIELDS = (
    "baseline_store", "dependency_root", "adapter_config", "qa_path",
    "retests_dir", "measurements_dir", "shared_db_path",
    "runner_script", "python_executable",
)
_VERSION_PATH_FIELDS = ("path", "database_path", "directory")
_RUNNER_IDENTITY_MODES = frozenset({"auto", "flags", "backfill"})


# ------------------------------------------------------- configuration paths


def expand_config_env(
    value: Any, *, field: str, environ: Mapping[str, str] | None = None,
) -> Any:
    """Expand ``${NAME}`` / ``%NAME%`` references in a config string.

    Missing or blank variables fail loudly with the field and variable name;
    an unresolved placeholder is never passed through as a literal path.
    Non-string values are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    env = os.environ if environ is None else environ

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        resolved = env.get(name)
        if resolved is None or not str(resolved).strip():
            raise ValueError(
                f"复测配置项 {field} 引用了未设置或为空的环境变量 {name}"
            )
        return str(resolved)

    return _ENV_REF_RE.sub(_replace, value)


def retest_config_base_dir(config_path: str | Path) -> Path:
    """Project root for relative paths in a retest JSON config.

    Configs conventionally live in ``<root>/config/*.json``; relative paths
    such as ``results/retests`` or ``scripts/metrics_run_adapter.py`` are
    anchored at ``<root>`` regardless of the process working directory.  A
    config placed elsewhere anchors at its own directory.
    """
    directory = Path(config_path).resolve().parent
    return directory.parent if directory.name == "config" else directory


def _resolve_config_path(
    value: Any, *, field: str, base_dir: Path, environ: Mapping[str, str] | None = None,
    executable: bool = False,
) -> str | None:
    """Expand env references and anchor a relative path at ``base_dir``."""
    expanded = expand_config_env(value, field=field, environ=environ)
    if expanded is None:
        return None
    text = str(expanded).strip()
    if not text:
        return None
    if executable and not Path(text).is_absolute() and not any(
        separator in text for separator in ("/", "\\")
    ):
        # A bare command name (e.g. "python") is resolved via PATH, not as a
        # file below the repository root.
        return text
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return str(path.resolve())


def resolve_retest_config_paths(
    cfg: Mapping[str, Any],
    *,
    config_path: str | Path | None = None,
    base_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return a copy of a retest config with path fields expanded/anchored.

    Paths are resolved against ``base_dir`` when supplied, else the project
    root derived from ``config_path`` (``<root>/config/x.json`` -> ``<root>``),
    else the current working directory.  The helper is intentionally pure so
    other consumers (baseline precheck, release tooling, tests) can share the
    exact same path semantics before reading ``baseline_store``/``qa_path``.
    """
    if not isinstance(cfg, Mapping):
        raise ValueError("真实复测配置须为 JSON 对象")
    if base_dir is not None:
        base = Path(base_dir).resolve()
    elif config_path is not None:
        base = retest_config_base_dir(config_path)
    else:
        base = Path.cwd()
    resolved = dict(cfg)
    for key in _CONFIG_PATH_FIELDS:
        if key not in resolved:
            continue
        value = resolved[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            resolved[key] = None if value is None else ""
            continue
        resolved[key] = _resolve_config_path(
            value, field=key, base_dir=base, environ=environ,
            executable=(key == "python_executable"),
        )
    current = resolved.get("current_version")
    if isinstance(current, Mapping):
        current = dict(current)
        for key in _VERSION_PATH_FIELDS:
            if key in current and current[key] not in (None, ""):
                current[key] = _resolve_config_path(
                    current[key], field=f"current_version.{key}",
                    base_dir=base, environ=environ,
                )
        resolved["current_version"] = current
    return resolved


@dataclass(frozen=True)
class _RetestLease:
    """Result of one atomic claim attempt.

    ``owner`` is non-null only when this caller must execute the runner.
    ``exhausted`` means the bounded attempts are spent and no completed
    artifact exists; callers must not execute again.
    """

    row: sqlite3.Row
    owner: str | None = None
    exhausted: bool = False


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
        current_version_is_live: bool = True,
        dependency_root: str | Path,
        adapter_config: str | Path | None = None,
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
        runner_identity: str = "auto",
        base_dir: str | Path | None = None,
        level: str = "T2",
        formal: bool = True,
        timeout_s: float = 300.0,
        prefix: str = "s4_candidates",
        transport: str = "httpjson",
        kb: str | None = None,
        allow_remote: bool = False,
        require_system_version: bool | None = None,
        runner_metric_ids: Sequence[str] = (),
        task_id_prefix: str = "RETEST",
        lease_seconds: float | None = None,
        wait_seconds: float = 30.0,
        poll_interval_s: float = 0.05,
        max_attempts: int = 3,
        allow_unreportable: bool = False,
    ) -> None:
        base = Path(base_dir).resolve() if base_dir is not None else None

        def _arg(value: Any, field: str) -> Path:
            expanded = expand_config_env(value, field=field)
            path = Path(str(expanded)).expanduser()
            if base is not None and not path.is_absolute():
                path = base / path
            return path.resolve()

        self.baseline_store = _arg(baseline_store, "baseline_store")
        self.baseline_task_id = str(baseline_task_id).strip()
        self.baseline_batch_id = str(baseline_batch_id).strip()
        self.baseline_system_version = str(baseline_system_version).strip()
        if not self.baseline_task_id or not self.baseline_batch_id or not self.baseline_system_version:
            raise ValueError("真实复测需要固定的基线任务、批次与系统版本")
        if not _RUN_RE.fullmatch(self.baseline_task_id):
            raise ValueError("基线任务标识须为 report store 的真实 RUN 编号")
        self.current_version = current_version
        self.current_version_is_live = bool(current_version_is_live)
        self.dependency_root = _arg(dependency_root, "dependency_root")
        if runner_script is None or not str(runner_script).strip():
            self.runner_script = (
                self.dependency_root / "scripts" / "metrics_run_adapter.py"
            ).resolve()
        else:
            self.runner_script = _arg(runner_script, "runner_script")
        self.transport = str(transport or "httpjson").strip().lower()
        if self.transport not in {"httpjson", "probe", "fg_whitebox", "eval_provider_http"}:
            raise ValueError("复测传输须为 httpjson / probe / fg_whitebox / eval_provider_http")
        self.adapter_config = (
            _arg(adapter_config, "adapter_config")
            if adapter_config is not None and str(adapter_config).strip() else None
        )
        if self.transport == "httpjson" and self.adapter_config is None:
            raise ValueError("httpjson 复测需要 adapter 配置")
        self.kb = str(kb).strip() if kb is not None else ""
        self.qa_path = _arg(qa_path, "qa_path")
        self.base_url = str(base_url).rstrip("/")
        self.dataset_id = str(dataset_id)
        self.dataset_version = str(dataset_version)
        self.target_id = str(target_id)
        self.adapter_id = str(adapter_id)
        if not self.target_id.strip() or self.target_id.strip().lower() == "unknown":
            raise ValueError(
                "真实复测需要明确的 target_id，不能为 unknown（诊断批次不能冒充正式目标）"
            )
        if not self.adapter_id.strip() or self.adapter_id.strip().lower() == "unknown":
            raise ValueError("真实复测需要明确的 adapter_id，不能为 unknown")
        self.track = str(track)
        if self.track not in {"PUBLIC", "PRIVATE"}:
            raise ValueError("真实复测仅支持 PUBLIC/PRIVATE 轨道")
        self.metric_ids = tuple(sorted({str(code) for code in metric_ids}))
        if not self.metric_ids:
            raise ValueError("真实复测至少需要一个指标")
        self.retests_dir = _arg(retests_dir, "retests_dir")
        self.retests_dir.mkdir(parents=True, exist_ok=True)
        self.token_env = str(token_env or "").strip()
        if self.token_env and not os.environ.get(self.token_env):
            raise ValueError(f"缺少运行时令牌环境变量：{self.token_env}")
        if self.transport == "probe" and not self.token_env:
            raise ValueError("probe 复测需要 token_env（用于 8110 Bearer 鉴权）")
        self.allow_remote = bool(allow_remote)
        self.formal = bool(formal)
        # A formal rollback retest may not trust a locally supplied version
        # when the runner omitted it from the returned report row.  The
        # current target version already comes from a fresh read in
        # _check_request; require the per-row provenance to bind to it.
        # None preserves the historical contract: a formal provider requires
        # the target version in per-row provenance.  A caller may explicitly
        # pass False for a locked-scope observation that records the version
        # as unavailable (never for gain confirmation).
        self.require_system_version = (
            bool(self.formal) if require_system_version is None
            else bool(require_system_version)
        )
        self.runner_metric_ids = tuple(
            dict.fromkeys(str(code).strip() for code in runner_metric_ids if str(code).strip())
        )
        self.task_id_prefix = str(task_id_prefix or "RETEST").strip() or "RETEST"
        self.runner_identity = str(runner_identity or "auto").strip().lower()
        if self.runner_identity not in _RUNNER_IDENTITY_MODES:
            raise ValueError("runner_identity 须为 auto / flags / backfill")
        self._runner_caps_cache: RunnerCapabilities | None = None
        if python_executable is None or not str(python_executable).strip():
            self.python_executable = sys.executable
        else:
            executable = str(
                expand_config_env(python_executable, field="python_executable")
            ).strip()
            executable_path = Path(executable).expanduser()
            if executable_path.is_absolute():
                self.python_executable = str(executable_path)
            elif base is not None and any(sep in executable for sep in ("/", "\\")):
                self.python_executable = str((base / executable_path).resolve())
            else:
                self.python_executable = executable
        self.level = str(level)
        self.timeout_s = float(timeout_s)
        if self.timeout_s <= 0:
            raise ValueError("真实复测超时须为正数")
        # The lease must outlive a single runner invocation by a wide margin;
        # the owner also heartbeats it while the runner is alive, so only a
        # dead/frozen process lets the lease expire and be taken over.
        self.lease_seconds = (
            float(lease_seconds) if lease_seconds is not None
            else max(self.timeout_s * 2.0, 60.0)
        )
        if self.lease_seconds <= 0:
            raise ValueError("真实复测执行租约须为正数")
        self.wait_seconds = float(wait_seconds)
        if self.wait_seconds < 0:
            raise ValueError("真实复测并发等待时长不能为负数")
        self._submit_local = threading.local()
        self.poll_interval_s = float(poll_interval_s)
        if self.poll_interval_s <= 0:
            raise ValueError("真实复测并发轮询间隔须为正数")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("真实复测最大执行次数须为正整数")
        self.max_attempts = max_attempts
        # Explicit, default-off mechanism-only switch: a complete, non-synthetic
        # diagnostic batch (for example the known 21-question Wiki baseline)
        # may be used for an *isolated wiring proof*, never for formal acceptance.
        # With the default false, the historical fail-closed reportability gate
        # is unchanged.
        if allow_unreportable and formal:
            raise ValueError(
                "allow_unreportable=true 仅允许 formal=false 的本地机制验证；"
                "正式模式不得放行不可报告数据"
            )
        self.allow_unreportable = bool(allow_unreportable)
        self.prefix = str(prefix).strip() or "s4_candidates"
        required_paths = [
            ("基线 report store", self.baseline_store),
            ("QA 题集", self.qa_path),
        ]
        if self.transport != "eval_provider_http":
            required_paths.append(("真实 metrics runner", self.runner_script))
        if self.transport == "httpjson":
            required_paths.append(("adapter 配置", self.adapter_config))
        for label, path in required_paths:
            if path is None:
                raise ValueError(f"{label}未配置")
            if not path.is_file():
                raise ValueError(f"{label}不存在：{path}")
        loopback = self.base_url.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:"))
        if not loopback and not self.allow_remote:
            raise ValueError(
                "真实复测默认只允许本机受控探针入口；如已获授权使用远端 8110，"
                "请在复测配置显式设置 allow_remote=true 并核验地址/凭据"
            )
        digest = sha256(self.qa_path.read_bytes()).hexdigest()[:16]
        if digest != self.dataset_version:
            raise ValueError("QA 题集版本与锁定的数据集版本不一致")
        from openkb_eval.evolve.qa_baseline_mapping import assess_qa_baseline_mapping

        qa_mapping = assess_qa_baseline_mapping(
            self.qa_path, self.baseline_store,
            dataset_id=self.dataset_id, task_id=self.baseline_task_id,
            batch_id=self.baseline_batch_id, require_gold=False,
            require_evidence=False,
        )
        if not qa_mapping.get("ok"):
            raise ValueError(
                "QA 题集与基线证据/语料不匹配，禁止进入复测计分："
                + ", ".join(qa_mapping.get("reasons") or ["unknown"])
            )
        self.qa_mapping = qa_mapping
        if self.target_id == "fastgpt":
            from openkb_eval.evolve.fastgpt_comparability import FASTGPT_QA_VERSION

            if self.dataset_version != FASTGPT_QA_VERSION:
                raise ValueError(
                    f"FastGPT 复测题卷必须是冻结的 CRLF 版本 {FASTGPT_QA_VERSION}；"
                    f"当前 {self.dataset_version} 不可用于正式复测计分"
                )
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

    _LEDGER_EXTRA_COLUMNS = (
        ("lease_owner", "TEXT"),
        ("lease_expires_at", "REAL"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("started_at", "TEXT"),
        ("finished_at", "TEXT"),
        # Recovery / audit trail: a later success must not erase the earlier
        # failure record.  ``error`` stays the most recent failure (for
        # backward-compatible readback); ``error_history`` keeps every
        # superseded failure and the recovery event as JSON.
        ("batch_status", "TEXT"),
        ("recovered_from", "TEXT"),
        ("recovery_count", "INTEGER NOT NULL DEFAULT 0"),
        ("error_history", "TEXT"),
    )

    @contextmanager
    def _immediate(self):
        """Yield a connection inside ``BEGIN IMMEDIATE`` and own its commit."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize_ledger(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS retest_requests ("
                "request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE, "
                "request_json TEXT NOT NULL, status TEXT NOT NULL, out_dir TEXT NOT NULL, "
                "run_id TEXT, batch_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "error TEXT)"
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(retest_requests)").fetchall()
            }
            for name, ddl in self._LEDGER_EXTRA_COLUMNS:
                if name not in columns:
                    conn.execute(f"ALTER TABLE retest_requests ADD COLUMN {name} {ddl}")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _fingerprint(request: VerificationRequest) -> str:
        body = request.model_dump(mode="json", exclude={"task_id"})
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(raw.encode("utf-8")).hexdigest()

    def _task_id(self, request_id: str) -> str:
        prefix = str(getattr(self, "task_id_prefix", "RETEST") or "RETEST")
        return f"{prefix}-" + sha256(request_id.encode("utf-8")).hexdigest()[:20]

    def _out_dir(self, request_id: str) -> Path:
        return self.retests_dir / "requests" / sha256(request_id.encode("utf-8")).hexdigest()[:24]

    def report_store_path_for(self, request_id: str) -> Path:
        """Deterministic per-request report store path (never the shared root)."""
        return self._out_dir(request_id) / "report_store.db"

    def ledger_identity(self, request_id: str) -> dict[str, Any] | None:
        """Return the immutable ledger binding for one request (read-only)."""
        if not self.ledger_path.is_file():
            return None
        try:
            with closing(self._connect()) as conn:
                row = self._row(conn, request_id)
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return {
            "request_id": str(row["request_id"]),
            "task_id": str(row["task_id"]),
            "run_id": str(row["run_id"] or "") or None,
            "batch_id": str(row["batch_id"] or "") or None,
            "status": str(row["status"] or ""),
            "out_dir": str(row["out_dir"] or ""),
        }

    @staticmethod
    def _row(conn: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM retest_requests WHERE request_id = ?", (request_id,),
        ).fetchone()

    @staticmethod
    def _history_entries(raw: Any) -> list[dict[str, Any]]:
        if not raw:
            return []
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(loaded, list):
            return []
        return [item for item in loaded if isinstance(item, dict)]

    @classmethod
    def _history_append(cls, raw: Any, entry: Mapping[str, Any]) -> str:
        entries = cls._history_entries(raw)
        entries.append(dict(entry))
        return json.dumps(entries, ensure_ascii=False)

    def _exhausted_error(self, row: sqlite3.Row) -> ProposalLifecycleError:
        return ProposalLifecycleError(
            "METRIC_SUBMISSION_REJECTED",
            f"真实复测执行已达最大尝试次数（{self.max_attempts} 次，状态 {row['status']}）"
            "且未产出可归档的目标批次（completed，或目标指标完整的 partial）；"
            "不再自动重复提交，需人工核查",
        )

    def _recover_completed_locked(
        self, conn: sqlite3.Connection, request: VerificationRequest,
    ) -> sqlite3.Row | None:
        """Promote the ledger from a completed on-disk batch before any claim.

        Must be called while ``BEGIN IMMEDIATE`` is held.  The completed
        ``report_store.db`` is authoritative: if the runner committed its batch
        before a timeout/crash/ledger update, recovery must never execute the
        runner again.  Returns the current row, or ``None`` when the request
        has never been registered.
        """
        request_id = request.binding.request_id
        existing = self._row(conn, request_id)
        if existing is not None and existing["fingerprint"] != self._fingerprint(request):
            raise ProposalLifecycleError(
                "RETEST_REQUEST_CONFLICT", "同一复测请求标识已绑定其他参数",
            )
        out_dir = Path(existing["out_dir"]) if existing is not None else self._out_dir(request_id)
        task_id = str(existing["task_id"]) if existing is not None else self._task_id(request_id)
        if (
            existing is not None and existing["status"] == "completed"
            and existing["run_id"] and existing["batch_id"]
        ):
            # Exact replay: the ledger's RUN/batch is immutable.  A later
            # appended batch (even a valid same-scope one) must not alter the
            # completed request's readback.
            run_id, batch_id, payload = self._exact_batch(
                out_dir, request, run_id=str(existing["run_id"]),
                batch_id=str(existing["batch_id"]), task_id=task_id,
            )
            batch_status = str(payload.get("status") or "")
            if existing["batch_status"] is None:
                conn.execute(
                    "UPDATE retest_requests SET batch_status=?, updated_at=? "
                    "WHERE request_id=? AND status='completed' AND batch_status IS NULL",
                    (batch_status, utcnow().isoformat(), request_id),
                )
                return self._row(conn, request_id)
            return existing
        recovered, reasons, ambiguous = self._select_completed_detail(
            out_dir, request, task_id=task_id,
        )
        if ambiguous:
            # Several usable batches exist for a request whose ledger lost the
            # identity (or never got it).  Choosing "newest" would silently
            # bind an arbitrary measurement; starting another attempt would
            # add a third.  Stop and leave the ledger untouched for a human
            # (or the exact RUN/batch in the request evidence) to resolve.
            raise ProposalLifecycleError(
                "RETEST_RECOVERY_AMBIGUOUS",
                "；".join(reasons[-2:])[:800],
            )
        if recovered is None:
            return existing
        run_id, batch_id, payload = recovered
        batch_status = str(payload.get("status") or "")
        now_iso = utcnow().isoformat()
        if existing is None:
            # The ledger row was lost (for example a crash before its first
            # durable write) but the deterministic request directory already
            # holds a real completed batch.  Rebuild the row as completed.
            recovery_entry = {
                "event": "recovered_from_artifact", "at": now_iso,
                "from_status": "missing_ledger", "error": None, "attempts": 0,
                "run_id": run_id, "batch_id": batch_id, "batch_status": batch_status,
            }
            conn.execute(
                "INSERT INTO retest_requests(request_id, fingerprint, task_id, request_json, "
                "status, out_dir, run_id, batch_id, created_at, updated_at, error, attempts, "
                "started_at, finished_at, batch_status, recovered_from, recovery_count, "
                "error_history) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, self._fingerprint(request), self._task_id(request_id),
                 request.model_dump_json(), "completed", str(out_dir), run_id, batch_id,
                 now_iso, now_iso, None, 0, now_iso, now_iso, batch_status,
                 "missing_ledger", 1,
                 json.dumps([recovery_entry], ensure_ascii=False)),
            )
            return self._row(conn, request_id)
        if existing["status"] == "completed":
            if (existing["run_id"], existing["batch_id"]) != (run_id, batch_id):
                raise self._invalid("提供器账本与 report store 的 RUN/批次不一致")
            if existing["batch_status"] is None:
                conn.execute(
                    "UPDATE retest_requests SET batch_status=?, updated_at=? "
                    "WHERE request_id=? AND status='completed' AND batch_status IS NULL",
                    (batch_status, now_iso, request_id),
                )
                return self._row(conn, request_id)
            return existing
        history = self._history_append(existing["error_history"], {
            "event": "recovered_from_artifact", "at": now_iso,
            "from_status": str(existing["status"]), "error": existing["error"],
            "attempts": int(existing["attempts"] or 0),
            "run_id": run_id, "batch_id": batch_id, "batch_status": batch_status,
        })
        conn.execute(
            "UPDATE retest_requests SET status='completed', run_id=?, batch_id=?, "
            "batch_status=?, error=NULL, recovered_from=?, "
            "recovery_count=COALESCE(recovery_count, 0) + 1, error_history=?, "
            "lease_owner=NULL, lease_expires_at=NULL, finished_at=COALESCE(finished_at, ?), "
            "updated_at=? WHERE request_id=? AND status=?",
            (run_id, batch_id, batch_status, str(existing["status"]), history,
             now_iso, now_iso, request_id, existing["status"]),
        )
        return self._row(conn, request_id)

    def _claim(self, request: VerificationRequest) -> _RetestLease:
        """Atomically claim the runner, or wait for the current owner.

        Returns a lease whose ``owner`` is non-null only when this caller must
        execute the runner.  ``owner`` being absent for a non-completed row
        means another live executor holds the lease (the caller may return the
        stable task id / pending) or that the bounded attempts are exhausted.
        """
        request_id = request.binding.request_id
        fingerprint = self._fingerprint(request)
        deadline = time.monotonic() + self.wait_seconds
        while True:
            now_iso = utcnow().isoformat()
            owner = f"{os.getpid()}:{uuid.uuid4().hex}"
            busy_row: sqlite3.Row | None = None
            with self._immediate() as conn:
                # Read the wall clock only after the write lock is held so a
                # blocked lock wait cannot shorten the new lease.
                now = time.time()
                row = self._recover_completed_locked(conn, request)
                if row is None:
                    conn.execute(
                        "INSERT INTO retest_requests(request_id, fingerprint, task_id, request_json, "
                        "status, out_dir, created_at, updated_at, attempts) VALUES (?,?,?,?,?,?,?,?,0)",
                        (request_id, fingerprint, self._task_id(request_id), request.model_dump_json(),
                         "pending", str(self._out_dir(request_id)), now_iso, now_iso),
                    )
                    row = self._row(conn, request_id)
                assert row is not None
                if row["status"] == "completed":
                    return _RetestLease(row=row)
                lease_expires = row["lease_expires_at"]
                live = (
                    row["status"] == "running"
                    and lease_expires is not None
                    and float(lease_expires) > now
                )
                if live:
                    # Never steal a live lease or start a parallel runner.
                    busy_row = row
                else:
                    status = str(row["status"])
                    if status not in _CLAIMABLE_STATUSES:
                        raise self._invalid(f"复测账本状态无效：{status}")
                    attempts = int(row["attempts"] or 0)
                    if attempts >= self.max_attempts:
                        return _RetestLease(row=row, exhausted=True)
                    history = row["error_history"]
                    if row["error"] is not None:
                        # A new claim clears ``error`` for the fresh attempt;
                        # keep the prior failure in the durable history first.
                        history = self._history_append(history, {
                            "event": "prior_attempt", "at": now_iso,
                            "status": status, "error": row["error"],
                            "attempts": attempts,
                        })
                    # Conditional UPDATE under BEGIN IMMEDIATE: only the single
                    # caller that wins this transition may execute.  A stale
                    # ``running`` row (expired/absent lease) is taken over
                    # here; a live one was handled above.
                    cursor = conn.execute(
                        "UPDATE retest_requests SET status='running', lease_owner=?, "
                        "lease_expires_at=?, attempts=?, started_at=?, finished_at=NULL, "
                        "error=NULL, error_history=?, updated_at=? "
                        "WHERE request_id=? AND status=? AND COALESCE(attempts, 0)=? "
                        "AND (status != 'running' OR lease_expires_at IS NULL "
                        "OR lease_expires_at <= ?)",
                        (owner, now + self.lease_seconds, attempts + 1, now_iso,
                         history, now_iso, request_id, status, attempts, now),
                    )
                    if cursor.rowcount == 1:
                        claimed = self._row(conn, request_id)
                        assert claimed is not None
                        return _RetestLease(row=claimed, owner=owner)
                    busy_row = row
            assert busy_row is not None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _RetestLease(row=busy_row)
            time.sleep(min(self.poll_interval_s, remaining))

    def _finish(
        self, lease: _RetestLease, *, run_id: str, batch_id: str,
        batch_status: str | None = None,
    ) -> sqlite3.Row | None:
        """Record completion only if this caller still owns the lease.

        Returns the completed row, or ``None`` when the lease was superseded
        before this owner could commit.  The newer owner's row is never
        clobbered by a late writer.
        """
        if lease.owner is None:
            return None
        request_id = lease.row["request_id"]
        now_iso = utcnow().isoformat()
        with self._immediate() as conn:
            current = self._row(conn, request_id)
            if current is None:
                raise self._invalid("复测账本记录缺失")
            if current["status"] == "completed":
                if (current["run_id"], current["batch_id"]) != (run_id, batch_id):
                    raise self._invalid("提供器账本与 report store 的 RUN/批次不一致")
                return current
            history = current["error_history"]
            if current["error"] is not None:
                history = self._history_append(history, {
                    "event": "completed_after_error", "at": now_iso,
                    "error": current["error"],
                    "attempts": int(current["attempts"] or 0),
                })
            cursor = conn.execute(
                "UPDATE retest_requests SET status='completed', run_id=?, batch_id=?, "
                "batch_status=COALESCE(?, batch_status), error=NULL, error_history=?, "
                "lease_owner=NULL, lease_expires_at=NULL, finished_at=?, updated_at=? "
                "WHERE request_id=? AND status='running' AND lease_owner=?",
                (run_id, batch_id, batch_status, history, now_iso, now_iso,
                 request_id, lease.owner),
            )
            if cursor.rowcount == 1:
                return self._row(conn, request_id)
            current = self._row(conn, request_id)
            if current is not None and current["status"] == "completed":
                if (current["run_id"], current["batch_id"]) != (run_id, batch_id):
                    raise self._invalid("提供器账本与 report store 的 RUN/批次不一致")
                return current
            return None

    def _release(self, lease: _RetestLease, *, status: str, error: str | None) -> bool:
        """Release this owner's lease after timeout/failure, fencing late beats."""
        if lease.owner is None:
            return False
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE retest_requests SET status=?, error=?, lease_owner=NULL, "
                "lease_expires_at=NULL, updated_at=? "
                "WHERE request_id=? AND status='running' AND lease_owner=?",
                (status, error, utcnow().isoformat(), lease.row["request_id"], lease.owner),
            )
            return cursor.rowcount == 1

    def _start_heartbeat(self, lease: _RetestLease) -> tuple[threading.Event, threading.Thread]:
        """Keep a live owner's lease fresh while the runner is executing."""
        stop = threading.Event()
        request_id = lease.row["request_id"]
        owner = lease.owner
        interval = max(self.lease_seconds / 3.0, 0.02)

        def beat() -> None:
            while not stop.wait(interval):
                try:
                    with closing(self._connect()) as conn, conn:
                        conn.execute(
                            "UPDATE retest_requests SET lease_expires_at=?, updated_at=? "
                            "WHERE request_id=? AND status='running' AND lease_owner=?",
                            (time.time() + self.lease_seconds, utcnow().isoformat(),
                             request_id, owner),
                        )
                except sqlite3.Error:
                    # Best effort: a transient lock must not kill the live
                    # runner; the next beat retries well before expiry.
                    continue

        thread = threading.Thread(
            target=beat, name="retest-lease-heartbeat", daemon=True,
        )
        thread.start()
        return stop, thread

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
            raise self._invalid(f"无法读取当前目标的真实版本：{exc}") from exc
        if now_version != request.system_version:
            raise self._invalid("当前目标版本与撤销恢复版本不一致")
        if not request.cycle.starts_at <= utcnow() < request.cycle.ends_at:
            raise ProposalLifecycleError("VERIFICATION_CYCLE_NOT_ACTIVE", "复测窗口不在有效期内")

    def _timeline_problem(
        self, run_id: str, batch_id: str, payload: Mapping[str, Any],
        request: VerificationRequest, measured_at: datetime,
    ) -> str | None:
        """Return why a batch is not a fresh measurement for ``request``.

        Shared by candidate selection and :meth:`_batch` so both layers agree
        on baseline/source-batch reuse and the request/cycle time window.
        """
        if run_id == self.baseline_task_id or batch_id == self.baseline_batch_id:
            return "复测批次复用了基线 RUN 或批次，不能作为新测量"
        if run_id == request.source_task_id or batch_id == request.source_batch_id:
            return "复测批次复用了请求来源批次，不能作为新测量"
        earliest = max(
            request.requested_at.astimezone(timezone.utc),
            request.cycle.starts_at.astimezone(timezone.utc),
        )
        if measured_at < earliest - timedelta(seconds=5):
            return "复测批次的完成时间早于本次请求/复测周期，疑似历史回放"
        started_raw = payload.get("started_at")
        if started_raw:
            try:
                started_at = _utc(started_raw)
            except ValueError:
                return "复测批次开始时间无效"
            if started_at < request.cycle.starts_at - timedelta(seconds=5):
                return "复测批次的开始时间早于本次复测周期"
        return None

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
        if request is not None:
            # A retest must be a *new* measurement produced after this request
            # and inside the active verification cycle.  A copied baseline or
            # historical batch (even with matching target/dataset) must never
            # be accepted as a fresh result.
            problem = self._timeline_problem(run_id, batch_id, payload, request, measured_at)
            if problem:
                raise self._invalid(problem)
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
            if self.require_system_version and request is not None:
                if not provenance.get("system_version"):
                    raise self._invalid("正式复测指标结果缺少 system_version，无法绑定当前变更版本")
                if provenance["system_version"] != system_version:
                    raise self._invalid("指标回包中的系统版本与恢复版本不符")
            elif provenance.get("system_version") and provenance["system_version"] != system_version:
                raise self._invalid("指标回包中的系统版本与恢复版本不符")
            if request is not None and row.get("diagnostic_id") is not None:
                raise self._invalid("正式复测不得返回诊断关联结果")
            value = row.get("value")
            reason = row.get("reason")
            sample = row.get("sample") or {}
            coverage = row.get("coverage") or {}
            qualification = row.get("qualification") or {}
            presentation = row.get("presentation") if isinstance(row.get("presentation"), dict) else {}
            source_status = str(row.get("status") or "").strip().lower() or None
            raw_elig = presentation.get("eligible_by_sample_size")
            eligible_by_sample_size = raw_elig if isinstance(raw_elig, bool) else None
            valid = sample.get("valid_count")
            state = MetricResultStatus.MEASURABLE
            if row.get("status") in {"na", "failed"}:
                state = MetricResultStatus.N_A if row.get("status") == "na" else MetricResultStatus.FAILED
            elif (
                # 复测只以目标指标自身的完整样本为准：批次级 status=partial 可能只是
                # 其他（安全/抽取）指标没跑完，不应拖累已完整的复测目标指标。
                not coverage.get("complete")
                or not isinstance(valid, int) or valid <= 0 or value is None
            ):
                state, reason = MetricResultStatus.UNCERTAIN, reason or "目标指标覆盖或有效样本不完整"
            elif (
                row.get("diagnostic_id") is not None
                or row.get("record_kind") != "formal"
                or qualification.get("reportable") is not True
                or str(provenance.get("material_origin") or "").startswith("synthetic")
            ):
                diagnostic_unusable = (
                    row.get("diagnostic_id") is not None
                    or str(provenance.get("material_origin") or "").lower().startswith("synthetic")
                )
                if (not self.formal) and self.allow_unreportable and not diagnostic_unusable:
                    # Explicit mechanism-only mode (config allow_unreportable=true):
                    # the batch is real and complete but not formally reportable.
                    # It can exercise the runtime/archive wiring in an isolated
                    # evidence run; it must never be cited as a formal acceptance
                    # result.  Default mode stays fail-closed.
                    state = MetricResultStatus.MEASURABLE
                    reason = reason or "机制验证：批次真实但非正式可报（allow_unreportable）"
                else:
                    state, reason = MetricResultStatus.UNCERTAIN, reason or "诊断或未入档结果不能作为正式验证依据"
            if state is MetricResultStatus.MEASURABLE and (
                source_status == "observation" or eligible_by_sample_size is False
            ):
                state = MetricResultStatus.UNCERTAIN
                reason = reason or "有效样本不足200，不出灯"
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
                    source_status=source_status,
                    eligible_by_sample_size=eligible_by_sample_size,
                ))
            except ValidationError as exc:
                raise self._invalid("指标结果字段不完整或不合法") from exc
        return VerificationMetricBatch(
            task_id=task_id, batch_id=batch_id, scope=self.scope,
            measured_at=measured_at, metrics=tuple(converted),
            system_version=system_version, is_mock=False,
            retest=request.binding if request is not None else None,
        )

    # ---------------------------------------------- report-store batch picking

    def _runner_capabilities(self) -> RunnerCapabilities:
        cached = getattr(self, "_runner_caps_cache", None)
        if cached is None:
            cached = probe_runner_capabilities(self.runner_script)
            self._runner_caps_cache = cached
        return cached

    def _uses_identity_flags(self) -> bool:
        if self.runner_identity == "flags":
            return True
        if self.runner_identity == "backfill":
            return False
        return self._runner_capabilities().supports_identity_flags

    def _normalize_tool_identity(self, out_dir: Path) -> list[dict[str, Any]]:
        """Backfill ``unknown`` target identity for tool runners, with audit.

        Only used when the configured runner cannot carry logical identity
        itself.  The repo runner must write its identity from the explicit
        flags; if it writes ``unknown`` it is rejected, never patched over.
        """
        if self.runner_identity == "flags" or self._uses_identity_flags():
            return []
        store = out_dir / "report_store.db"
        if not store.is_file():
            return []
        capabilities = self._runner_capabilities()
        basis = (
            "configured runner does not accept --adapter-id/--target-id; "
            "only tested_system='unknown' was replaced by the locked target_id; "
            "batch scope and every result row already matched the configured "
            "adapter_id/track and the batch contained a locked target metric"
        )
        records = backfill_unknown_target(
            store, target_id=self.target_id, adapter_id=self.adapter_id,
            track=self.track, metric_codes=self.metric_ids,
            runner_script=str(self.runner_script),
            runner_sha256=capabilities.sha256, basis=basis,
        )
        if not records:
            return records
        # Sidecar evidence for the write, kept alongside the runner log.  The
        # same evidence is embedded in each normalized payload, so losing this
        # file never loses the basis; it stays idempotent across crashes.
        audit_path = out_dir / "identity_normalization.json"
        existing: list[dict[str, Any]] = []
        if audit_path.is_file():
            try:
                loaded = json.loads(audit_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = [item for item in loaded if isinstance(item, dict)]
            except (OSError, ValueError):
                existing = []
        existing.extend(records)
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = audit_path.with_name("identity_normalization.json.tmp")
        tmp.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        os.replace(tmp, audit_path)
        return records

    def _candidate_rejection(
        self, batch: ReportBatch, request: VerificationRequest,
    ) -> str | None:
        """Explain why one batch cannot be the completed retest artifact.

        This mirrors every *raising* gate of :meth:`_batch` plus the
        "partial requires a complete target metric" rule.  Quality gates that
        must block (not retry) — reportable=false, non-formal record_kind,
        incomplete coverage in an already ``completed`` batch, and so on —
        intentionally remain in :meth:`_batch`, which turns them into an
        UNCERTAIN/FAILED metric for the coordinator to archive as blocked.
        """
        if batch.error:
            return batch.error
        if not batch.run_id:
            return "批次缺少 eval_batch_runs 关联（RUN 未知）"
        if not _RUN_RE.fullmatch(batch.run_id):
            return f"RUN 编号不符合 report store 格式：{batch.run_id!r}"
        payload = batch.payload
        if not isinstance(payload, dict):
            return "payload 不是 JSON 对象"
        declared_batch = payload.get("batch_id")
        if declared_batch not in (None, "") and str(declared_batch) != batch.batch_id:
            return f"payload.batch_id={declared_batch!r} 与 eval_batches.batch_id 不一致"
        status = payload.get("status")
        if status not in _USABLE_BATCH_STATUSES:
            return f"批次状态 status={status!r}，仅接受 completed/partial"
        try:
            measured_at = _utc(payload.get("finished_at"))
        except (TypeError, ValueError) as exc:
            return f"完成时间缺失或无效：{exc}"
        scope = payload.get("scope")
        if not isinstance(scope, dict):
            return "payload.scope 不是对象"
        field_mismatches = [
            f"{name}={scope.get(name)!r}（要求 {wanted!r}）"
            for name, wanted in (
                ("tested_system", self.target_id),
                ("adapter_id", self.adapter_id),
                ("track", self.track),
            )
            if scope.get(name) != wanted
        ]
        if field_mismatches:
            return "批次作用域与锁定不符：" + "，".join(field_mismatches)
        results = payload.get("results")
        if not isinstance(results, list):
            return "payload.results 不是数组"
        target_rows: dict[str, dict[str, Any]] = {}
        for code in self.metric_ids:
            matches = [
                row for row in results
                if isinstance(row, dict) and to_code(str(row.get("metric_id") or "")) == code
            ]
            if not matches:
                return f"目标指标 {code} 在批次中缺失"
            if len(matches) != 1:
                return f"目标指标 {code} 在批次中不唯一（{len(matches)} 行）"
            row = matches[0]
            target_rows[code] = row
            if (
                row.get("tested_system") != self.target_id
                or row.get("adapter_id") != self.adapter_id
                or row.get("track") != self.track
            ):
                return (
                    f"目标指标 {code} 的身份与锁定不符："
                    f"tested_system={row.get('tested_system')!r}，"
                    f"adapter_id={row.get('adapter_id')!r}，track={row.get('track')!r}"
                )
        if status == "partial":
            # A partial batch is usable only when every target metric itself
            # finished completely and carries a real value.  Incomplete
            # metrics from unrelated safety/quality panels do not invalidate a
            # complete target row; an incomplete target row is never accepted.
            for code, row in target_rows.items():
                coverage = row.get("coverage") if isinstance(row.get("coverage"), dict) else {}
                sample = row.get("sample") if isinstance(row.get("sample"), dict) else {}
                valid = sample.get("valid_count")
                if (
                    row.get("status") in {"na", "failed"}
                    or coverage.get("complete") is not True
                    or not isinstance(valid, int) or valid <= 0
                    or row.get("value") is None
                ):
                    return (
                        f"批次 status=partial 但目标指标 {code} 未完整："
                        f"status={row.get('status')!r}，"
                        f"coverage.complete={coverage.get('complete')!r}，"
                        f"valid_count={valid!r}，value={row.get('value')!r}"
                    )
        problem = self._timeline_problem(
            batch.run_id, batch.batch_id, payload, request, measured_at,
        )
        if problem:
            return problem
        return None

    def _usable_candidates(
        self, out_dir: Path, request: VerificationRequest, *, task_id: str,
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], list[str]]:
        """Collect every batch that could be this request's measurement.

        Scans *all* batches instead of trusting the last row: a real T2 RUN
        records a PUBLIC target batch and a later PRIVATE safety batch, so the
        provider's historical ``ORDER BY rowid DESC LIMIT 1`` selected the
        wrong track (or a partial safety batch) and reported "no completed
        batch" even when the target metric was complete.
        """
        store = out_dir / "report_store.db"
        if not store.is_file():
            return [], [f"报告档案不存在：{store}"]
        self._normalize_tool_identity(out_dir)
        scan = scan_report_store(store)
        if not scan.exists:
            return [], [f"报告档案不存在：{store}"]
        if scan.error:
            return [], [scan.error]
        if not scan.batches:
            return [], ["报告档案中没有 eval_batches 记录"]
        reasons: list[str] = []
        usable: list[tuple[str, str, dict[str, Any]]] = []
        for batch in sorted(scan.batches, key=lambda item: item.rowid, reverse=True):
            label = f"批次 {batch.batch_id}（RUN {batch.run_id or '未知'}）"
            rejection = self._candidate_rejection(batch, request)
            if rejection:
                reasons.append(f"{label}：{rejection}")
                continue
            assert batch.payload is not None and batch.run_id is not None
            try:
                converted = self._batch(
                    batch.run_id, batch.batch_id, batch.payload, task_id=task_id,
                    system_version=request.system_version, request=request,
                    store_path=store,
                )
            except ProposalLifecycleError as exc:
                reasons.append(f"{label}：{exc}")
                continue
            except (TypeError, ValueError, ValidationError) as exc:
                reasons.append(f"{label}：字段校验失败 {type(exc).__name__}: {exc}")
                continue
            if converted is None:
                reasons.append(f"{label}：批次状态不可用")
                continue
            usable.append((batch.run_id, batch.batch_id, batch.payload))
        return usable, reasons

    @staticmethod
    def _match_invocation_evidence(
        out_dir: Path, candidates: Sequence[tuple[str, str, dict[str, Any]]],
    ) -> tuple[tuple[str, str, dict[str, Any]] | None, str]:
        """Resolve several usable batches with the request's own run log.

        ``runner_invocations.jsonl`` is written by this provider inside the
        request's deterministic output directory, once per real runner
        attempt, with the attempt start time and duration.  A batch's
        ``started_at``/``finished_at`` must fall inside the window of the
        attempt that produced it.  We look at attempts newest first; exactly
        one matching candidate means the evidence identifies the measurement.
        Anything else is ambiguity, never a "pick the newest" guess.
        """
        path = out_dir / "runner_invocations.jsonl"
        if not path.is_file():
            return None, "缺少请求运行证据 runner_invocations.jsonl"
        try:
            records = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except (OSError, ValueError) as exc:
            return None, f"请求运行证据不可读：{type(exc).__name__}"
        windows: list[tuple[datetime, datetime, str]] = []
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            try:
                started = _utc(record.get("at"))
            except (TypeError, ValueError):
                continue
            duration = record.get("duration_s")
            if isinstance(duration, (int, float)) and duration >= 0:
                finished = started + timedelta(seconds=float(duration) + 90.0)
            else:
                finished = started + timedelta(seconds=90.0)
            seq = record.get("seq")
            label = f"seq={seq}" if seq is not None else f"第 {index + 1} 条"
            windows.append((started, finished, f"{label}@{record.get('at')}"))
        if not windows:
            return None, "请求运行证据没有可用的时间记录"
        # Newest attempt first.  File order breaks ties when ``at`` repeats.
        windows.sort(key=lambda item: item[0], reverse=True)
        for started, window_end, label in windows:
            matched: list[tuple[str, str, dict[str, Any]]] = []
            for candidate in candidates:
                payload = candidate[2]
                try:
                    finished_at = _utc(payload.get("finished_at"))
                    raw_started = payload.get("started_at")
                    started_at = _utc(raw_started) if raw_started else finished_at
                except (TypeError, ValueError):
                    continue
                if (
                    started - timedelta(seconds=10) <= started_at
                    and finished_at <= window_end
                ):
                    # The batch must lie inside this invocation's start window
                    # and finish no later than its own reported duration (+margin).
                    matched.append(candidate)
            if len(matched) == 1:
                return matched[0], f"最新成功请求证据 {label} 唯一匹配"
            if len(matched) > 1:
                names = "、".join(f"{item[0]}/{item[1]}" for item in matched)
                return None, f"请求证据 {label} 同时匹配多个候选（{names}）"
        return None, "请求运行证据无法唯一匹配任何候选批次"

    def _select_completed_detail(
        self, out_dir: Path, request: VerificationRequest, *, task_id: str,
    ) -> tuple[tuple[str, str, dict[str, Any]] | None, list[str], bool]:
        """Choose one usable batch or report why that is impossible.

        Returns ``(selected, reasons, ambiguous)``.  A single usable batch is
        returned as before.  With several, request-local invocation evidence
        must identify exactly one; otherwise the caller must fail closed (the
        ledger recovery path raises ``RETEST_RECOVERY_AMBIGUOUS``) instead of
        binding an arbitrary newest batch or re-running the measurement.
        """
        candidates, reasons = self._usable_candidates(out_dir, request, task_id=task_id)
        if not candidates:
            return None, reasons, False
        if len(candidates) == 1:
            return candidates[0], reasons, False
        matched, why = self._match_invocation_evidence(out_dir, candidates)
        if matched is not None:
            chosen = f"{matched[0]}/{matched[1]}"
            for candidate in candidates:
                if candidate is not matched:
                    reasons.append(
                        f"恢复时存在多个可用批次：忽略 {candidate[0]}/{candidate[1]}"
                        f"（请求证据选中 {chosen}，{why}）"
                    )
            return matched, reasons, False
        labels = "、".join(f"{item[0]}/{item[1]}" for item in candidates)
        reasons.append(
            f"恢复歧义：存在 {len(candidates)} 个可用批次（{labels}），"
            f"{why}；拒绝自动选最新或重新测量"
        )
        return None, reasons, True

    def _select_completed(
        self, out_dir: Path, request: VerificationRequest, *, task_id: str,
    ) -> tuple[tuple[str, str, dict[str, Any]] | None, list[str]]:
        """Backward-compatible two-tuple view of :meth:`_select_completed_detail`."""
        selected, reasons, _ambiguous = self._select_completed_detail(
            out_dir, request, task_id=task_id,
        )
        return selected, reasons

    def _exact_batch(
        self, out_dir: Path, request: VerificationRequest, *,
        run_id: str, batch_id: str, task_id: str,
    ) -> tuple[str, str, dict[str, Any]]:
        """Read exactly the RUN/batch bound in the ledger; never pick newest.

        The ledger is the immutable identity of a completed request.  A later
        appended batch for the same scope must not change replay/lookup, and a
        missing or conflicting original batch must fail closed rather than
        silently rebinding the request to a different measurement.
        """
        store = out_dir / "report_store.db"
        scan = scan_report_store(store)
        if not scan.exists:
            raise self._invalid(f"账本指定的报告档案不存在：{store}")
        if scan.error:
            raise self._invalid(f"账本指定的报告档案不可读：{scan.error}")
        match = next(
            (item for item in scan.batches
             if item.batch_id == batch_id and item.run_id == run_id),
            None,
        )
        if match is None:
            raise self._invalid(
                f"提供器账本与 report store 的 RUN/批次不一致：账本指定 "
                f"run_id={run_id} batch_id={batch_id} 在报告档案中不存在；拒绝改用其他批次"
            )
        rejection = self._candidate_rejection(match, request)
        if rejection:
            raise self._invalid(
                f"提供器账本与 report store 的 RUN/批次不一致（{run_id}/{batch_id}）："
                f"{rejection}；拒绝改用其他批次"
            )
        assert match.payload is not None
        try:
            converted = self._batch(
                run_id, batch_id, match.payload, task_id=task_id,
                system_version=request.system_version, request=request,
                store_path=store,
            )
        except ProposalLifecycleError:
            raise
        except (TypeError, ValueError, ValidationError) as exc:
            raise self._invalid(
                f"账本指定批次字段校验失败（{run_id}/{batch_id}）：{type(exc).__name__}: {exc}"
            ) from exc
        if converted is None:
            raise self._invalid("账本指定批次不是终态")
        return run_id, batch_id, match.payload

    def _load_completed(
        self, out_dir: Path, *, request: VerificationRequest | None = None,
        task_id: str | None = None,
    ) -> tuple[str, str, dict[str, Any]] | None:
        if request is None:
            # Legacy read-only helper path (no request context): keep the old
            # "latest usable batch" behaviour without scope/timeline claims.
            loaded = _load_batch(out_dir / "report_store.db")
            if loaded is None:
                return None
            _run_id, _batch_id, payload = loaded
            if (
                payload.get("status") not in _USABLE_BATCH_STATUSES
                or not payload.get("finished_at")
            ):
                return None
            return loaded
        selected, _reasons = self._select_completed(
            out_dir, request,
            task_id=task_id or self._task_id(request.binding.request_id),
        )
        return selected

    def _no_usable_batch_error(
        self, out_dir: Path, reasons: Sequence[str],
    ) -> str:
        head = (
            "真实指标 runner 未产出可用的复测批次"
            "（runner produced no completed batch）"
        )
        if not reasons:
            return f"{head}：输出目录 {out_dir} 中没有可识别的原因记录"
        shown: list[str] = []
        for reason in reasons[:4]:
            text = str(reason)
            shown.append(text if len(text) <= 280 else text[:277] + "...")
        detail = "；".join(shown)
        if len(reasons) > 4:
            detail += f"；另有 {len(reasons) - 4} 个批次/原因未列出"
        return f"{head}：{detail}"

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
        self._submit_local.info = {
            "dispatched": False, "runner_invoked": False,
            "joined": False, "action": "not_started",
        }
        self._check_request(request)
        if (
            request.task_id is not None
            and request.task_id != self._task_id(request.binding.request_id)
        ):
            raise self._invalid("复测任务标识与提供器账本不一致")
        lease = self._claim(request)
        if lease.row["status"] == "completed":
            self._submit_local.info.update(action="already_completed")
            return str(lease.row["task_id"])
        if lease.exhausted:
            self._submit_local.info.update(action="exhausted")
            raise self._exhausted_error(lease.row)
        if lease.owner is not None:
            self._submit_local.info.update(action="dispatched")
            return self._execute_claimed(request, lease)
        # Another live executor owns this request.  The task id is stable and
        # already accepted by the ledger; waiters never start a second runner.
        self._submit_local.info.update(action="joined_live", joined=True)
        return str(lease.row["task_id"])

    def take_submit_info(self) -> dict[str, Any]:
        """Thread-local attribution for the last ``submit`` call.

        ``submit`` historically returned only the stable task id, so callers
        could not tell a real owner dispatch from a waiter joining an existing
        live/completed row.  This side channel lets the service classify
        ``dispatched``/``joined`` by fact instead of by invocation-count deltas
        (which are shared across concurrent callers).  It never carries
        credentials or request data.
        """
        info = getattr(self._submit_local, "info", None)
        self._submit_local.info = None
        return dict(info or {})

    def lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        self._check_request(request)
        if (
            request.task_id is not None
            and request.task_id != self._task_id(request.binding.request_id)
        ):
            # Reject a mismatched task id before claiming/creating a row so a
            # stale or foreign task reference can never launch a runner.
            raise self._invalid("复测任务标识与提供器账本不一致")
        lease = self._claim(request)
        row = lease.row
        if request.task_id is not None and request.task_id != row["task_id"]:
            raise self._invalid("复测任务标识与提供器账本不一致")
        if row["status"] == "completed":
            return self._completed_batch(request, row)
        if lease.exhausted:
            raise self._exhausted_error(row)
        if lease.owner is not None:
            self._execute_claimed(request, lease)
            with closing(self._connect()) as fresh_db:
                fresh = self._row(fresh_db, request.binding.request_id)
            if fresh is None:
                raise self._invalid("复测账本记录缺失")
            return self._completed_batch(request, fresh)
        # A live owner is still executing the runner; report pending so the
        # coordinator can poll again.  The owner (or a later lookup) will
        # recover the completed artifact exactly once.
        return None

    def read_completed_batch(
        self, request: VerificationRequest, *, run_id: str, batch_id: str,
        task_id: str, out_dir: str | Path | None = None,
    ) -> VerificationMetricBatch:
        """Read an already-bound completed batch without claiming/dispatching.

        Used for N1 historical readback and relocation: the caller has the
        ledger identity and a candidate output directory; this method verifies
        that exact RUN/batch exists there and passes all scope/version/timeline
        gates.  It never calls ``_check_request`` (which enforces the active
        dispatch window), never creates a lease and never launches a Runner.
        """
        store_dir = Path(out_dir) if out_dir is not None else self._out_dir(
            request.binding.request_id,
        )
        run_id, batch_id, payload = self._exact_batch(
            store_dir, request, run_id=run_id, batch_id=batch_id, task_id=task_id,
        )
        batch = self._batch(
            run_id, batch_id, payload, task_id=task_id,
            system_version=request.system_version, request=request,
            store_path=store_dir / "report_store.db",
        )
        if batch is None:
            raise self._invalid("账本指定批次不是终态")
        return batch

    # ------------------------------------------------------------- execution

    def _completed_batch(
        self, request: VerificationRequest, row: sqlite3.Row,
    ) -> VerificationMetricBatch:
        out_dir = Path(row["out_dir"])
        if row["status"] != "completed" or not row["run_id"] or not row["batch_id"]:
            raise self._invalid("提供器账本尚未绑定完成的 RUN/批次")
        run_id, batch_id, payload = self._exact_batch(
            out_dir, request, run_id=str(row["run_id"]), batch_id=str(row["batch_id"]),
            task_id=str(row["task_id"]),
        )
        batch = self._batch(
            run_id, batch_id, payload, task_id=str(row["task_id"]),
            system_version=request.system_version, request=request,
            store_path=Path(row["out_dir"]) / "report_store.db",
        )
        if batch is None:
            raise self._invalid("已登记的复测批次不是终态")
        return batch

    def _settle_lost_lease(self, request: VerificationRequest) -> str:
        """Wait for the new lease owner's result after this owner was fenced."""
        request_id = request.binding.request_id
        deadline = time.monotonic() + max(self.wait_seconds, self.poll_interval_s)
        while True:
            with closing(self._connect()) as conn:
                row = self._row(conn, request_id)
            if row is not None and row["status"] == "completed":
                return str(row["task_id"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self.poll_interval_s, remaining))
        raise ProposalLifecycleError(
            "METRIC_SUBMISSION_REJECTED", "复测执行租约已被其他执行者接管，结果尚未完成",
        )

    def _execute_claimed(self, request: VerificationRequest, lease: _RetestLease) -> str:
        """Run the runner exactly once for the lease this caller acquired."""
        row = lease.row
        out_dir = Path(row["out_dir"])
        task_id = str(row["task_id"])
        recovered, reasons = self._select_completed(out_dir, request, task_id=task_id)
        if recovered is None:
            stop, heartbeat = self._start_heartbeat(lease)
            try:
                try:
                    info = getattr(self._submit_local, "info", None)
                    if isinstance(info, dict):
                        info.update(
                            dispatched=True, runner_invoked=True, action="dispatched",
                        )
                    self._run_metrics_runner(out_dir)
                except TimeoutError:
                    # The runner timed out and may have died before committing
                    # a batch.  Preserve the attempt for a later artifact
                    # recovery or a bounded retry; never claim it failed while
                    # a completed batch could still be on disk.
                    self._release(lease, status="unknown", error="runner timeout")
                    raise
                except Exception as exc:
                    self._release(
                        lease, status="failed", error=f"{type(exc).__name__}: {exc}"[:800],
                    )
                    raise
            finally:
                stop.set()
                heartbeat.join(timeout=5.0)
            recovered, reasons = self._select_completed(out_dir, request, task_id=task_id)
            if recovered is None:
                detail = self._no_usable_batch_error(out_dir, reasons)
                self._release(lease, status="failed", error=detail[:800])
                raise ProposalLifecycleError(
                    "METRIC_SUBMISSION_REJECTED", detail,
                )
        run_id, batch_id, payload = recovered
        finished = self._finish(
            lease, run_id=run_id, batch_id=batch_id,
            batch_status=str(payload.get("status") or "") or None,
        )
        if finished is None:
            return self._settle_lost_lease(request)
        return str(finished["task_id"])

    def _target_version_for_env(self) -> str | None:
        """Version to bind into the runner child, only from a live source.

        The repository runner records ``provenance.system_version`` from
        ``OPENKB_EVAL_TARGET_VERSION``.  We populate it only when the provider
        was configured with a controlled, live version reader (never for
        ``unavailable``/``engineering`` sentinels); a fresh read must succeed
        right before launch.  Formal verification still enforces the field
        and its equality with the request version in :meth:`_batch`.
        """
        if not self.current_version_is_live:
            return None
        try:
            value = str(self.current_version() or "").strip()
        except Exception:
            return None
        if not value:
            return None
        if value.lower().startswith(
            ("unverified", "unavailable", "engineering", "unknown", "none")
        ):
            return None
        return value

    def _runner_pythonpath(self) -> str:
        """Prefer the runner's own source tree, then the dependency tree.

        The repository runner lives outside ``dependency_root`` when the tool
        checkout supplies data/adapters; its ``src/openkb_eval`` must win so
        the CLI flags and report schema match the script that is executed.
        """
        runner_root = self.runner_script.parent.parent
        parts: list[str] = []
        for candidate in (
            runner_root / "src", runner_root,
            self.dependency_root / "src", self.dependency_root,
        ):
            if not candidate.is_dir():
                continue
            resolved = str(candidate.resolve())
            if resolved not in parts:
                parts.append(resolved)
        return os.pathsep.join(parts)

    @staticmethod
    def _record_runner_invocation(out_dir: Path, record: Mapping[str, Any]) -> None:
        path = out_dir / "runner_invocations.jsonl"
        try:
            existing = 0
            if path.is_file():
                existing = sum(
                    1 for line in path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                )
            payload = {"seq": existing + 1, **dict(record)}
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            # Audit logging is best-effort and must never hide a runner result.
            pass

    def _run_metrics_runner(self, out_dir: Path) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        runs_dir = out_dir / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        store_path = out_dir / "report_store.db"
        capabilities = self._runner_capabilities()
        if self.transport == "fg_whitebox" and not capabilities.supports_fg_whitebox:
            raise ProposalLifecycleError(
                "METRIC_SUBMISSION_REJECTED",
                "配置的 runner 不支持 fg_whitebox 探针传输（缺少 fg_whitebox / "
                f"OPENKB_EVAL_PROBE_SERVICE_URL 分支）：{self.runner_script}；"
                "拒绝回退到 httpjson 或 Wiki 本地执行器",
            )
        if self.runner_metric_ids and not capabilities.supports_metric_filter:
            raise ProposalLifecycleError(
                "METRIC_SUBMISSION_REJECTED",
                "配置要求锁定指标范围的 Runner，但当前 runner 不支持 --metric-ids："
                f"{self.runner_script}；拒绝退回整批执行（无关指标会拖成 partial）",
            )
        identity_flags = self._uses_identity_flags()
        target_version = self._target_version_for_env()
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {
                "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "WINDIR",
                "LOCALAPPDATA", "USERPROFILE", "APPDATA", "COMSPEC",
            }
        }
        token = os.environ.get(self.token_env, "") if self.token_env else ""
        env.update({
            "PYTHONPATH": self._runner_pythonpath(),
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
            # A rollback retest measures the restored target only.  The
            # dependency runner enables the evolution agent by default for
            # T2/T3 formal batches once shared input is written, which would
            # start extra diagnostics / remote LLM calls / management writes
            # inside the retest.  Force it off for every retest child process.
            "OPENKB_EVAL_AGENT_AUTO": "0",
        })
        if token:
            env["OPENKB_EVAL_PROBE_TOKEN"] = token
        if target_version is not None:
            env["OPENKB_EVAL_TARGET_VERSION"] = target_version
        command = [
            self.python_executable, "-B", str(self.runner_script),
            "--adapter", self.transport, "--qa", str(self.qa_path),
            "--base-url", self.base_url,
        ]
        if identity_flags:
            # Repository runner: explicit logical identity wins over transport
            # (``--adapter probe`` is only the transport; the report scope must
            # carry the locked fg_whitebox/fastgpt identity).
            command += ["--adapter-id", self.adapter_id, "--target-id", self.target_id]
        command += [
            "--trigger-level", self.level, "--quiet",
            "--out", str(runs_dir), "--store", str(store_path),
            "--no-live",
        ]
        if self.transport in ("probe", "fg_whitebox"):
            # 经评测侧统一探针服务（8110）：fg_whitebox 分支由 metrics_run_adapter
            # 读 OPENKB_EVAL_PROBE_SERVICE_URL 环境变量并以 name=fg_whitebox 构造
            # ProbeServiceClient。仓内 runner 同时用显式身份；工具包 runner 无
            # 身份参数，其 unknown 只在严格审计下回填，见 _normalize_tool_identity。
            if self.kb:
                command += ["--kb", self.kb]
        else:
            command += ["--config", str(self.adapter_config), "--kb", self.kb or self.prefix]
        if self.formal:
            command.append("--formal")
        if self.runner_metric_ids:
            command += ["--metric-ids", ",".join(self.runner_metric_ids)]
        log_path = out_dir / "runner.log"
        audit: dict[str, Any] = {
            "at": utcnow().isoformat(),
            "runner_script": str(self.runner_script),
            "runner_sha256": capabilities.sha256,
            "identity_mode": "flags" if identity_flags else "backfill",
            "transport": self.transport,
            "runner_metric_ids": list(self.runner_metric_ids),
            "command": command,
            "cwd": str(self.dependency_root),
            "target_version_bound": target_version is not None,
            "timed_out": False,
            "returncode": None,
            "duration_s": None,
            "store_exists": False,
        }
        started = time.monotonic()
        try:
            with log_path.open("ab") as log:
                completed = subprocess.run(
                    command, cwd=self.dependency_root, env=env,
                    stdout=log, stderr=subprocess.STDOUT, timeout=self.timeout_s,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            self._record_runner_invocation(out_dir, {
                **audit, "timed_out": True,
                "duration_s": round(time.monotonic() - started, 3),
                "store_exists": store_path.is_file(),
            })
            raise TimeoutError(
                f"真实指标 runner 超时（{self.timeout_s:g}s）；输出目录 {out_dir}"
            ) from exc
        self._record_runner_invocation(out_dir, {
            **audit, "returncode": completed.returncode,
            "duration_s": round(time.monotonic() - started, 3),
            "store_exists": store_path.is_file(),
        })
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
    target = target_id.strip()
    if kind in {"unavailable", "engineering", "none", "unverified"}:
        # A truthful absence of a controlled target-version source.  This is
        # deliberately an error at read time (not a placeholder digest): the
        # default FastGPT retest config must never present a Wiki JSON hash as
        # the FastGPT effective version.
        reason = str(config.get("reason") or "目标生效版本暂无受控读取来源").strip()
        detail = f"目标 {target} 的真实版本不可用（current_version.kind={kind}）：{reason}"

        def _unavailable() -> str:
            raise RuntimeError(detail)

        return _unavailable
    if kind == "retrieval_config" and target == "fastgpt":
        raise ValueError(
            "FastGPT 没有本地检索配置执行器；不得用 Wiki retrieval_config 状态摘要"
            "冒充 FastGPT 生效版本。请使用 current_version.kind=unavailable（待受控版本读取"
            "接口可用后再切换）。"
        )
    base = Path(base_dir) if base_dir is not None else None

    def _path(key: str) -> Path:
        raw = expand_config_env(config.get(key), field=f"current_version.{key}")
        if raw is None or not str(raw).strip():
            raise ValueError(f"current_version.{key} 不能为空")
        path = Path(str(raw)).expanduser()
        return path if path.is_absolute() or base is None else base / path

    if kind == "metric_target":
        from openkb_eval.evolve.metric_target_executor import MetricTargetExecutor
        executor = MetricTargetExecutor(_path("database_path"), target_id=target)
    elif kind == "judge_calibration":
        from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor
        executor = JudgeCalibrationExecutor(_path("path"), target_id=target)
    elif kind == "redteam_library":
        from openkb_eval.evolve.redteam_library_executor import RedTeamLibraryExecutor
        executor = RedTeamLibraryExecutor(_path("directory"), target_id=target)
    elif kind == "retrieval_config":
        from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor
        executor = RetrievalConfigExecutor(_path("path"), target_id=target)
    else:
        raise ValueError(
            "current_version.kind 须为 metric_target/judge_calibration/redteam_library/"
            "retrieval_config/unavailable"
        )
    return executor.current_version


def _version_reader(config: Mapping[str, Any]) -> Callable[[], str]:
    """Backward-compatible alias for :func:`build_version_reader`."""
    return build_version_reader(config)


_UNAVAILABLE_VERSION_KINDS = frozenset({"unavailable", "engineering", "none", "unverified"})


def validate_scoped_retest_config(cfg: Mapping[str, Any]) -> None:
    """Scheme 2 (locked-scope retest) confirmed for dev/merge/linked-test.

    A's 2026-12-24 reply confirms scheme 2 for development, merge and the
    controlled linked-test (受控联调).  Formal production enablement still
    needs separate authorization, so the production default config keeps
    whole-batch mode and this guard refuses non-empty ``runner_metric_ids``
    unless ``scoped_retest_authorization.approved`` is explicitly true
    (e.g. the linked-test-only config ``config/retest.linked_test.json``).
    N1 fresh measurements use ``measurement_runner_metric_ids`` and are not
    governed by this retest policy flag.
    """
    ids = tuple(str(x).strip() for x in (cfg.get("runner_metric_ids") or ()) if str(x).strip())
    if not ids:
        return
    auth = cfg.get("scoped_retest_authorization")
    if not (isinstance(auth, Mapping) and auth.get("approved") is True):
        raise ValueError(
            "锁定范围复测（方案二）正式启用未获独立授权：runner_metric_ids 非空但 "
            "scoped_retest_authorization.approved 不为 true；生产默认请保持 "
            "runner_metric_ids=[] 使用整批复测；受控联调请显式加载 "
            "config/retest.linked_test.json（approved=true 仅限联调，不伪造批准人），"
            "正式环境启用范围及相关授权须另行确认"
        )
    if auth.get("linked_test_only") is True:
        mode = str(cfg.get("scoped_retest_mode") or "").strip()
        if mode != "scoped_linked_test":
            raise ValueError(
                "受控联调配置（linked_test_only=true）必须显式声明 "
                "scoped_retest_mode=scoped_linked_test，不能混作正式限定范围配置"
            )


def validate_linked_test_profile(cfg: Mapping[str, Any], *, profile: str) -> None:
    """Keep the linked-test-only approval out of the formal production profile.

    A's 2026-12-24 reply authorizes development/merge/controlled linked-test
    only.  A linked-test config (``linked_test_only: true``) may run under the
    isolated/controlled profile, but not under ``--profile formal``; enabling
    formal production requires a separately authorized config without that
    linked-test marker.  This is a code boundary in addition to the operator
    instruction, not a claim that a CLI flag itself grants approval.
    """
    auth = cfg.get("scoped_retest_authorization")
    if isinstance(auth, Mapping) and auth.get("linked_test_only") is True:
        if str(profile or "").strip().lower() == "formal":
            raise ValueError(
                "linked_test_only 配置仅限受控联调（--profile isolated）；"
                "--profile formal 的正式环境启用需使用另行独立授权的正式配置"
            )


def build_report_store_retest_coordinator(
    store: Any, config_path: str | Path, *, actor_id: str = "executor",
    base_dir: str | Path | None = None, environ: Mapping[str, str] | None = None,
) -> Any:
    """Build a coordinator from a secret-free JSON provider configuration.

    Path fields are env-expanded (``${VAR}`` / ``%VAR%``) and relative paths
    are anchored at the config's project root (or ``base_dir``), never at the
    process working directory.  Empty ``python_executable`` falls back to
    ``sys.executable``; an omitted ``runner_script`` falls back to
    ``<dependency_root>/scripts/metrics_run_adapter.py`` (the tool runner);
    an explicit relative ``scripts/metrics_run_adapter.py`` selects the
    repository's own runner (which supports identity flags).
    """
    from datetime import timedelta
    from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator, parse_gain_settings

    config_file = Path(config_path).resolve()
    cfg = json.loads(config_file.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict):
        raise ValueError("真实复测配置须为 JSON 对象")
    base = Path(base_dir).resolve() if base_dir is not None else retest_config_base_dir(config_file)
    cfg = resolve_retest_config_paths(
        cfg, config_path=config_file, base_dir=base, environ=environ,
    )
    validate_scoped_retest_config(cfg)
    gain_policy, gain_period, gain_actor_id = parse_gain_settings(cfg)
    current = cfg.get("current_version") or {}
    current_kind = str(current.get("kind") or "").strip() if isinstance(current, Mapping) else ""
    current_version = build_version_reader(current, base_dir=base)
    qa_path = Path(cfg["qa_path"])
    dataset_version = sha256(qa_path.read_bytes()).hexdigest()[:16]
    provider = ReportStoreRetestProvider(
        baseline_store=cfg["baseline_store"],
        baseline_task_id=cfg["baseline_task_id"],
        baseline_batch_id=cfg["baseline_batch_id"],
        baseline_system_version=cfg["baseline_system_version"],
        current_version=current_version,
        current_version_is_live=current_kind not in _UNAVAILABLE_VERSION_KINDS,
        dependency_root=cfg["dependency_root"],
        adapter_config=cfg.get("adapter_config"),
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
        runner_identity=str(cfg.get("runner_identity") or "auto"),
        level=str(cfg.get("level", "T2")),
        formal=bool(cfg.get("formal", True)),
        timeout_s=float(cfg.get("timeout_s", 300.0)),
        prefix=str(cfg.get("prefix") or cfg.get("target_id") or "s4_candidates"),
        transport=str(
            cfg.get("transport")
            or ("probe" if str(cfg.get("kind") or "").strip().lower() == "probe" else "httpjson")
        ),
        kb=cfg.get("kb"),
        allow_remote=bool(cfg.get("allow_remote") or cfg.get("allow_remote_probe", False)),
        require_system_version=(
            cfg["require_system_version"] if "require_system_version" in cfg else None
        ),
        runner_metric_ids=tuple(cfg.get("runner_metric_ids") or ()),
        task_id_prefix=str(cfg.get("task_id_prefix") or "RETEST"),
        lease_seconds=(
            cfg["lease_s"] if "lease_s" in cfg
            else cfg["lease_seconds"] if "lease_seconds" in cfg else None
        ),
        wait_seconds=float(cfg.get("wait_s", cfg.get("wait_seconds", 30.0))),
        poll_interval_s=float(cfg.get("poll_interval_s", 0.05)),
        max_attempts=int(cfg.get("max_attempts", 3)),
        allow_unreportable=bool(cfg.get("allow_unreportable", False)),
    )
    return RollbackRetestCoordinator(
        store, provider, actor_id=str(cfg.get("actor_id") or actor_id),
        window=timedelta(seconds=float(cfg.get("window_s", 3600))),
        metric_ids=tuple(cfg.get("metric_ids") or ()),
        max_polls=int(cfg.get("max_polls", 10)),
        gain_policy=gain_policy,
        gain_period=gain_period,
        gain_actor_id=gain_actor_id,
        auto_sync_reports=bool(cfg.get("auto_sync_reports", False)),
    )


def build_fresh_measurement_provider(
    config_path: str | Path, *,
    base_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    measurements_dir: str | Path | None = None,
    metric_ids: Sequence[str] | None = None,
) -> ReportStoreRetestProvider:
    """Build the real runner provider used by the formal fresh-measurement API.

    It reuses the same locked baseline/scope/runner contract as retests but
    lives in a separate deterministic directory and ledger, uses a ``MEASURE-``
    task prefix, executes only the locked metric scope (so the produced batch
    can be genuinely ``completed``), and records the unavailable FastGPT
    effective version as an explicit observation sentinel (never as a real
    version or gain proof).
    """
    config_file = Path(config_path).resolve()
    cfg = json.loads(config_file.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict):
        raise ValueError("测量配置须为 JSON 对象")
    base = Path(base_dir).resolve() if base_dir is not None else retest_config_base_dir(config_file)
    cfg = resolve_retest_config_paths(
        cfg, config_path=config_file, base_dir=base, environ=environ,
    )
    current = cfg.get("current_version") or {}
    sentinel = str(cfg.get("baseline_system_version") or "").strip()
    if not sentinel:
        raise ValueError("测量配置缺少 baseline_system_version 观察哨兵")
    # Measurement never reads a real target version: unavailable => fixed
    # sentinel so request/scope remain deterministic; _batch does not bind it
    # into metric provenance and the result is explicitly marked unverified.
    def _current() -> str:
        return sentinel

    qa_path = Path(cfg["qa_path"])
    dataset_version = sha256(qa_path.read_bytes()).hexdigest()[:16]
    chosen = tuple(
        metric_ids if metric_ids is not None
        else (cfg.get("measurement_metric_ids") or cfg.get("metric_ids") or ())
    )
    if not chosen:
        raise ValueError("测量配置需要至少一个锁定指标")
    runner_metric_ids = tuple(
        cfg.get("measurement_runner_metric_ids") or chosen
    )
    retests_dir = Path(measurements_dir) if measurements_dir is not None else Path(
        cfg.get("measurements_dir") or (str(cfg["retests_dir"]).rstrip("/\\") + "_measurements")
    )
    if not retests_dir.is_absolute():
        retests_dir = (base / retests_dir).resolve()
    if str(cfg.get("kind") or "").strip().lower() == "eval_provider_http":
        from openkb_eval.evolve.eval_provider_http_measurement import (
            EvalProviderHttpMeasurementProvider,
        )

        return EvalProviderHttpMeasurementProvider(
            provider_base_url=str(cfg.get("provider_base_url") or cfg.get("base_url") or ""),
            baseline_store=cfg["baseline_store"],
            baseline_task_id=cfg["baseline_task_id"],
            baseline_batch_id=cfg["baseline_batch_id"],
            baseline_system_version=sentinel,
            current_version=_current,
            qa_path=qa_path,
            dataset_id=cfg["dataset_id"],
            dataset_version=dataset_version,
            target_id=cfg["target_id"],
            adapter_id=cfg["adapter_id"],
            track=cfg["track"],
            metric_ids=chosen,
            retests_dir=retests_dir,
            corpus_fingerprint=str(cfg.get("corpus_fingerprint") or ""),
            shared_db_path=cfg.get("shared_db_path"),
            dependency_root=cfg.get("dependency_root"),
            auto_sync_shared_db=bool(cfg.get("auto_sync_shared_db", True)),
            proxy_url=cfg.get("proxy_url"),
            proxy_env=str(cfg.get("proxy_env") or "OPENKB_EVAL_TAILSCALE_PROXY"),
            token_env=cfg.get("token_env"),
            optional_token_env=cfg.get("optional_token_env"),
            level=str(cfg.get("trigger_level") or cfg.get("level") or "T0"),
            formal=True,
            timeout_s=float(cfg.get("timeout_s", 180.0)),
            poll_start_s=float(cfg.get("poll_start_s", 2.0)),
            poll_max_s=float(cfg.get("poll_max_s", 8.0)),
            prefix=str(cfg.get("prefix") or cfg.get("target_id") or "fastgpt_company_insurance"),
            task_id_prefix="MEASURE",
            lease_seconds=(
                cfg["lease_s"] if "lease_s" in cfg
                else cfg["lease_seconds"] if "lease_seconds" in cfg else None
            ),
            wait_seconds=float(cfg.get("wait_s", cfg.get("wait_seconds", 30.0))),
            poll_interval_s=float(cfg.get("poll_interval_s", 0.05)),
            base_dir=base,
        )
    return ReportStoreRetestProvider(
        baseline_store=cfg["baseline_store"],
        baseline_task_id=cfg["baseline_task_id"],
        baseline_batch_id=cfg["baseline_batch_id"],
        baseline_system_version=sentinel,
        current_version=_current,
        current_version_is_live=False,
        dependency_root=cfg["dependency_root"],
        adapter_config=cfg.get("adapter_config"),
        base_url=cfg["base_url"],
        qa_path=qa_path,
        dataset_id=cfg["dataset_id"],
        dataset_version=dataset_version,
        target_id=cfg["target_id"],
        adapter_id=cfg["adapter_id"],
        track=cfg["track"],
        metric_ids=chosen,
        retests_dir=retests_dir,
        token_env=cfg.get("token_env"),
        runner_script=cfg.get("runner_script"),
        python_executable=cfg.get("python_executable"),
        runner_identity=str(cfg.get("runner_identity") or "auto"),
        level=str(cfg.get("level", "T2")),
        formal=True,
        timeout_s=float(cfg.get("timeout_s", 300.0)),
        prefix=str(cfg.get("prefix") or cfg.get("target_id") or "fastgpt"),
        transport=str(cfg.get("transport") or "fg_whitebox"),
        kb=cfg.get("kb"),
        allow_remote=bool(cfg.get("allow_remote") or cfg.get("allow_remote_probe", False)),
        require_system_version=False,
        runner_metric_ids=runner_metric_ids,
        task_id_prefix="MEASURE",
        lease_seconds=(
            cfg["lease_s"] if "lease_s" in cfg
            else cfg["lease_seconds"] if "lease_seconds" in cfg else None
        ),
        wait_seconds=float(cfg.get("wait_s", cfg.get("wait_seconds", 30.0))),
        poll_interval_s=float(cfg.get("poll_interval_s", 0.05)),
        max_attempts=int(cfg.get("max_attempts", 3)),
        allow_unreportable=False,
    )


__all__ = [
    "ReportStoreRetestProvider", "build_report_store_retest_coordinator",
    "build_fresh_measurement_provider",
    "build_version_reader", "expand_config_env", "resolve_retest_config_paths",
    "retest_config_base_dir",
]
