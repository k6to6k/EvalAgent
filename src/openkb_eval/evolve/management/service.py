"""Web 管理端第一阶段业务服务（runs / events / evolution）。

依据：《OpenKB-Eval_Web管理端接口设计说明书.md》§6、§10、§11、§15.1。
存储使用本组既有 SQLite v1.3 表（``sqlite_v1_3.sql``），仅追加管理端自有扩展表：

- ``management_run_meta``：软删标记、幂等键、受理时间戳；
- ``management_event_ack``：事件关闭备注（v1.2 ``event`` 无备注列）。

不修改任何跨组表结构，不新增 ``/api/v1/diagnostics``。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import ProposalStatus, TriggerLevel
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL, initialize_v12
from openkb_eval.evolve.management.assistant import Assistant
from openkb_eval.evolve.management.changes import ChangeRequests, RollbackDispatcher
from openkb_eval.evolve.management.proposals import ProposalSource
from openkb_eval.evolve.management.common import (
    ApiError,
    RequestMeta,
    Response,
    envelope,
    normalize_adapter_lookup,
    page,
    parse_bool_flag,
    parse_pagination,
    parse_query_int,
    require_object,
    sqlite_json,
    success,
)
from openkb_eval.evolve.management.reports import EvidenceReader, Reports
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision

_TERMINAL_RUN_STATUS = frozenset({"completed", "failed", "partial"})
_DELETABLE_RUN_STATUS = frozenset({"queued", "paused", "failed"})
_ACTIVE_RUN_STATUS = frozenset({"queued", "running", "paused"})
_EVENT_STATUS = frozenset({"open", "analyzing", "closed"})
_LEVELS = frozenset({"T0", "T1", "T2", "T3"})
_REPORT_FORMATS = frozenset({"markdown", "pdf"})
_TIMES_RANGE = frozenset({"today", "7d", "30d", "all"})

_MANAGEMENT_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS management_run_meta (
        run_id          INTEGER PRIMARY KEY REFERENCES run(id) ON DELETE CASCADE,
        deleted_at      TEXT,
        created_ts      REAL NOT NULL,
        request_id      TEXT,
        idempotency_key TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS management_event_ack (
        event_id  INTEGER PRIMARY KEY REFERENCES event(id) ON DELETE CASCADE,
        note      TEXT,
        acked_at  TEXT NOT NULL,
        actor     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS management_change_action (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        chg_code      TEXT    NOT NULL,
        action        TEXT    NOT NULL CHECK (action IN ('revoke','retest')),
        actor         TEXT    NOT NULL,
        reason        TEXT    NOT NULL,
        run_code      TEXT,
        occurred_at   TEXT    NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS management_change_action_code
        ON management_change_action (chg_code, occurred_at)
    """,
)

#: 五阶段展示名称与执行主体（文档 §11.1）。
_STAGE_DEFS: tuple[tuple[int, str, str], ...] = (
    (1, "感知立案", "确定性代码"),
    (2, "规划", "LLM"),
    (3, "行动", "确定性代码"),
    (4, "归因", "LLM"),
    (5, "进化", "人工审批"),
)

#: 护栏声明（文档 §11.2 示例）。
_GUARDRAILS = ("指标计算 零 LLM", "历史 不可改", "变更 须人批")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _duration_text(ms: int | None) -> str | None:
    if ms is None or ms < 0:
        return None
    seconds = ms // 1000
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def _iso_duration_ms(started_at: Any, ended_at: Any) -> int | None:
    """由两个 ISO 时间串计算阶段耗时（毫秒）；缺失或格式非法返回 ``None``。

    ``stages_json`` 里的时间带 ``Z`` 后缀（如 ``2026-12-20T12:59:19.022405Z``），
    Python 3.10 的 ``fromisoformat`` 不认 ``Z``，统一替换成 ``+00:00`` 再解析。
    """
    if not isinstance(started_at, str) or not isinstance(ended_at, str):
        return None
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def run_agent_diagnostics(
    connection: sqlite3.Connection,
    *,
    run_code: str,
    adapter_id: int,
    baseline_run_id: int,
    level: str,
    evidence_dir: Path,
    llm_call_limit: int,
    scenario_path: Path | str | None = None,
    rules_path: Path | str | None = None,
) -> Any:
    """默认的 T2/T3 Runner：复用 v1.2 交接运行时执行五阶段闭环。

    本地第一阶段没有真实服务配置，使用内置合成场景与 Mock 五阶段运行时；
    真实联调时应由宿主注入真实 Runner 替换本函数（见 ``ManagementService``）。
    """
    from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario
    from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime

    scenario = load_scenario(scenario_path or DEFAULT_SCENARIO)
    runtime = HandoffEvolutionRuntime(connection, Path(evidence_dir))
    return runtime.run(
        scenario,
        run_id=run_code,
        rules_path=Path(rules_path or DEFAULT_RULES),
        max_rounds=1,
        llm_call_limit=llm_call_limit,
        trigger_level=TriggerLevel(level),
        adapter_id=adapter_id,
        baseline_run_id=baseline_run_id,
    )


def run_shared_diagnostics(
    connection: sqlite3.Connection,
    *,
    run_code: str,
    adapter_id: int,
    baseline_run_id: int,
    level: str,
    evidence_dir: Path,
    llm_call_limit: int,
    settings_path: Path | str | None = None,
    rules_path: Path | str | None = None,
    shared_path: Path | str | None = None,
    shared_run: str = "668a0062a83e4ceebeb9e8a48de4e6bc",
    max_rounds: int = 3,
) -> Any:
    """真实共享库 runner（T2/T3）：共享库感知输入 + 真实三服务 + 真实 LLM 跑五阶段。

    签名与 ``run_agent_diagnostics`` 对齐（``ManagementService._execute_diagnostics``
    以关键字调用），供 ``ManagementService(runner=...)`` 注入替换默认 Mock。

    语义（《Web管理端接口设计说明书》§6.1/§6.2 的 T2 定义）：以评测侧已有结果
    （共享库锚点 ``shared_run``）作为感知输入，直接发起归因诊断五阶段；不做 15 项
    指标的评测跑批（评测跑批属评测侧）。失败直接抛错，不退回 Mock。

    ``max_rounds`` 默认 3（多轮补查）：单轮（1）下归因常返回
    ``needs_further_probe=1`` → ``INSUFFICIENT_EVIDENCE`` → 不进进化、无提案；
    多轮可消除该回边并产出提案（与 RUN-WIKI-SHARED-009 的 ``--max-rounds 3`` 同口径）。
    """
    from openkb_eval.agent_core.agent_settings import DEFAULT_PROJECT_ROOT, load_agent_settings
    from openkb_eval.agent_core.errors import ConfigError
    from openkb_eval.evolve.demo import _resolve_rules, _run_handoff_live
    from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
    from openkb_eval.evolve.rules import FileRuleRepository
    from openkb_eval.evolve.shared_input import load_shared_batch

    settings = load_agent_settings(
        Path(settings_path)
        if settings_path is not None
        else DEFAULT_PROJECT_ROOT / "data/wiki_e2e/agent.wiki.yaml"
    )
    resolved_rules, default_window = _resolve_rules(rules_path, settings)
    ruleset = FileRuleRepository(resolved_rules, default_window=default_window).load_active()
    if ruleset.is_example:
        raise ConfigError("真实共享库 runner 需要非示例规则", error_code="SHARED_RULES_REQUIRED")
    shared = (
        Path(shared_path)
        if shared_path is not None
        else DEFAULT_PROJECT_ROOT / "data/wiki_e2e/shared_v13.sqlite3"
    )
    batch = load_shared_batch(shared, shared_run, ruleset)
    replay_input = batch.perception_input

    runtime = HandoffEvolutionRuntime(connection, Path(evidence_dir))
    return _run_handoff_live(
        runtime,
        run_id=run_code,
        rules_path=Path(resolved_rules),
        llm_call_limit=llm_call_limit,
        trigger_level=TriggerLevel(level),
        settings=settings,
        replay_input=replay_input,
        incident_db=None,
        input_source="shared",
        max_rounds=max_rounds,
    )


@dataclass(frozen=True)
class _LegacyRequest:
    """无生命周期旧库的撤/复测标识载体，仅暴露请求号给宿主执行器。"""

    request_id: str


def _preflight_proposal_db(database: str | Path, proposal_db: str | Path | None) -> None:
    """Reject incompatible proposal_db combinations before opening/initializing a DB."""
    if proposal_db is None:
        return
    main_path = Path(database).resolve()
    proposal_path = Path(proposal_db).resolve()
    if not proposal_path.exists():
        return
    try:
        conn = sqlite3.connect(proposal_path.as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        handoff = {"handoff_proposal_queue", "handoff_proposal_draft"} <= tables
        if proposal_path == main_path and handoff:
            raise ValueError(
                "配置错误：proposal_db 与 database 指向同一正式交接库；"
                "该库应通过同库 FormalProposalStore 读取，不能作为独立 SqliteProposalStore 打开"
            )
        if "change_proposal" in tables:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(change_proposal)")}
            if not {"proposal_ref", "payload"} <= columns:
                raise ValueError(
                    "配置错误：proposal_db 的 change_proposal 缺少 proposal_ref/payload，"
                    "不是兼容的正式提案存储"
                )
        elif handoff:
            raise ValueError(
                "配置错误：proposal_db 指向交接库（handoff 表结构），不是独立 SqliteProposalStore；"
                "请使用同库 FormalProposalStore 路径"
            )
    finally:
        conn.close()


class ManagementService:
    """管理端第一阶段服务；连接与事务由本类串行管理。"""

    def __init__(
        self,
        database: str | Path,
        *,
        evidence_dir: str | Path | None = None,
        clock: Callable[[], datetime] | None = None,
        time_clock: Callable[[], float] | None = None,
        runner: Callable[..., Any] | None = None,
        ddl: Path | None = None,
        approval_roster: ApprovalRoster | None = None,
        rollback_dispatcher: RollbackDispatcher | None = None,
        evidence_reader: EvidenceReader | None = None,
        retest_submitter: Callable[[Any], str | None] | None = None,
        retest_lookup: Callable[[Any], Any] | None = None,
        retest_baseline: Callable[[str, str], Any] | None = None,
        proposal_db: str | Path | None = None,
        on_approved: Callable[[str, str], Any] | None = None,
        async_diagnostics: bool = False,
    ) -> None:
        _preflight_proposal_db(database, proposal_db)
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or _utcnow
        self._time_clock = time_clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._runner = runner or run_agent_diagnostics
        self._async_diagnostics = async_diagnostics
        self._evidence_dir = (
            Path(evidence_dir)
            if evidence_dir is not None
            else self.database.with_name(self.database.name + ".evidence")
        )
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(str(self.database), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 30000")
        try:
            self._changes = ChangeRequests(
                self._connection, approval_roster, payload_root=self._evidence_dir,
            )
            self._reports = Reports(self._connection)
            self._assistant = Assistant(self._connection)
            self._rollback_dispatcher = rollback_dispatcher
            self._evidence_reader = evidence_reader
            # Metric 复测派发入口；未注入时撤销后只登记请求、状态停在待派发。
            self._retest_submitter = retest_submitter
            # 双人审批达门槛（APPROVED）后的「生效」回调：由宿主注入 EvolutionRuntime.apply_config。
            self._on_approved = on_approved
            # 真实运行提案库（只读投影 + 生命周期写入口）；未配置时只用控制台库。
            self._proposals = (
                ProposalSource(
                    proposal_db, roster=approval_roster, retest_submitter=retest_submitter,
                    retest_lookup=retest_lookup, retest_baseline=retest_baseline,
                )
                if proposal_db is not None else None
            )
            self._initialize(ddl or DEFAULT_DDL)
        except BaseException:
            self._connection.close()
            raise

    # -- 生命周期 ---------------------------------------------------------

    def _initialize(self, ddl: Path) -> None:
        initialize_v12(self._connection, ddl)
        for statement in _MANAGEMENT_SCHEMA:
            self._connection.execute(statement)
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            if self._proposals is not None:
                self._proposals.close()
            self._connection.close()

    def __enter__(self) -> ManagementService:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- 内部工具 ---------------------------------------------------------

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise

    def _now(self) -> datetime:
        return self._clock()

    def _now_iso(self) -> str:
        return self._now().isoformat()

    def _resolve_adapter(self, raw: Any) -> sqlite3.Row:
        code, numeric = normalize_adapter_lookup(raw)
        row = None
        if numeric is not None:
            row = self._connection.execute(
                "SELECT * FROM adapter WHERE id = ?", (numeric,)
            ).fetchone()
        if row is None:
            row = self._connection.execute(
                "SELECT * FROM adapter WHERE adapter_code = ?", (code,)
            ).fetchone()
        if row is None:
            raise ApiError(2001, f"适配器不存在：{raw}")
        return row

    def _resolve_datasets(self, raw: Any) -> list[sqlite3.Row]:
        if not isinstance(raw, list) or not raw:
            raise ApiError(1002, "请至少选择一个评测题库")
        rows: list[sqlite3.Row] = []
        seen: set[int] = set()
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                raise ApiError(1002, "dataset_ids 的元素必须是字符串")
            text = str(item).strip()
            if not text:
                raise ApiError(1002, "dataset_ids 含空值")
            row = None
            if text.isdigit():
                row = self._connection.execute(
                    "SELECT * FROM dataset WHERE id = ?", (int(text),)
                ).fetchone()
            if row is None:
                row = self._connection.execute(
                    "SELECT * FROM dataset WHERE dataset_code = ? AND is_current = 1",
                    (text,),
                ).fetchone()
            if row is None:
                row = self._connection.execute(
                    "SELECT * FROM dataset WHERE dataset_code = ? "
                    "ORDER BY is_current DESC, id DESC LIMIT 1",
                    (text,),
                ).fetchone()
            if row is None:
                raise ApiError(1002, f"数据集不存在：{text}")
            if int(row["id"]) not in seen:
                seen.add(int(row["id"]))
                rows.append(row)
        return rows

    def _scoped_metric_codes(self, level: str) -> list[str]:
        rows = self._connection.execute(
            "SELECT metric_code, trigger_levels FROM metric_definition "
            "WHERE is_active = 1 ORDER BY display_order, id"
        ).fetchall()
        matched: list[str] = []
        for row in rows:
            levels = sqlite_json(row["trigger_levels"], []) or []
            if isinstance(levels, list) and level in [str(item) for item in levels]:
                matched.append(str(row["metric_code"]))
        return matched

    def _next_run_code(self, now: datetime) -> str:
        prefix = f"RUN-{now.strftime('%Y%m%d')}-"
        rows = self._connection.execute(
            "SELECT run_code FROM run WHERE run_code LIKE ?", (prefix + "%",)
        ).fetchall()
        seq = 0
        for row in rows:
            suffix = str(row["run_code"])[len(prefix):]
            if suffix.isdigit():
                seq = max(seq, int(suffix))
        return f"{prefix}{seq + 1:04d}"

    def _find_run(self, identifier: Any) -> sqlite3.Row:
        text = str(identifier).strip()
        if not text:
            raise ApiError(2001, "运行批次不存在")
        row = None
        if text.isdigit():
            row = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.id = ? AND m.deleted_at IS NULL",
                (int(text),),
            ).fetchone()
        if row is None:
            row = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.run_code = ? AND m.deleted_at IS NULL",
                (text,),
            ).fetchone()
        if row is None:
            raise ApiError(2001, f"运行批次不存在：{identifier}")
        return row

    def _append_log(
        self,
        run_id: int,
        *,
        ts: str,
        level: str,
        message: str,
        probe: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        db = conn if conn is not None else self._connection
        row = db.execute(
            "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_log WHERE run_id = ?", (run_id,)
        ).fetchone()
        seq = int(row["max_seq"]) + 1
        db.execute(
            "INSERT INTO run_log(run_id, seq, ts, probe, level, message) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, seq, ts, probe, level, message),
        )

    def _run_metric_entries(self, run_row: sqlite3.Row) -> list[dict[str, Any]]:
        run_id = int(run_row["id"])
        rows = self._connection.execute(
            "SELECT metric_code, value, status_light, sample_size, failed_count, "
            "na_reason FROM run_metric WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        if rows:
            items: list[dict[str, Any]] = []
            for row in rows:
                light = row["status_light"]
                if light == "na" or row["value"] is None:
                    entry: dict[str, Any] = {"metric_code": row["metric_code"], "state": "na"}
                    if row["na_reason"]:
                        entry["reason"] = row["na_reason"]
                else:
                    entry = {
                        "metric_code": row["metric_code"],
                        "state": "done",
                        "value": row["value"],
                        "done": row["sample_size"],
                        "total": row["sample_size"],
                    }
                items.append(entry)
            return items
        events = self._connection.execute(
            "SELECT metric_code, metric_value FROM event WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        if events:
            return [
                {"metric_code": row["metric_code"], "state": "done", "value": row["metric_value"]}
                for row in events
            ]
        if run_row["status"] in _ACTIVE_RUN_STATUS:
            codes = self._scoped_metric_codes(str(run_row["level"]))
            return [{"metric_code": code, "state": "queued"} for code in codes]
        return []

    def _run_datasets(self, run_id: int) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT dataset_code, dataset_version, case_total, case_done, status "
            "FROM run_dataset WHERE run_id = ? ORDER BY id",
            (run_id,),
        ).fetchall()
        return [
            {
                "dataset_id": row["dataset_code"],
                "version": row["dataset_version"],
                "total": row["case_total"],
                "done": row["case_done"],
                "status": row["status"],
            }
            for row in rows
        ]

    def _run_summary(self, run_row: sqlite3.Row) -> dict[str, Any]:
        run_id = int(run_row["id"])
        metrics = self._run_metric_entries(run_row)
        datasets = self._run_datasets(run_id)
        states = [item["state"] for item in metrics]
        counts = {
            "completed": states.count("done"),
            "running": states.count("running"),
            "queued": states.count("queued"),
            "total": len(metrics),
        }
        versions = sorted({item["version"] for item in datasets if item.get("version")})
        return {
            "run_id": run_row["run_code"],
            "adapter_name": run_row["adapter_name_snapshot"],
            "level": run_row["level"],
            "mode": run_row["trigger_mode"],
            "status": run_row["status"],
            "progress": float(run_row["progress"]),
            "eta_sec": run_row["eta_seconds"],
            "created_at": run_row["created_at"],
            "started_at": run_row["started_at"],
            "finished_at": run_row["finished_at"],
            "counts": counts,
            "metrics": metrics,
            "datasets": datasets,
            "dataset_version": ",".join(versions) if versions else None,
            "report_format": run_row["report_format"],
            "llm_call_count": run_row["llm_call_count"],
            "llm_call_limit": run_row["llm_call_limit"],
            "waiting_reason": run_row["waiting_reason"],
            "error_message": run_row["error_message"],
            "duration": _duration_text(run_row["duration_ms"]),
            "duration_ms": run_row["duration_ms"],
            "report_id": self._report_for_run(run_id),
        }

    def _report_for_run(self, run_id: int) -> str | None:
        row = self._connection.execute(
            "SELECT report_code FROM report WHERE run_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return str(row["report_code"]) if row is not None else None

    # -- /runs ------------------------------------------------------------

    def create_run(self, payload: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        body = require_object(payload)
        level = body.get("level")
        if not isinstance(level, str) or level not in _LEVELS:
            raise ApiError(1002, "level 只能是 T0 / T1 / T2 / T3")
        report_format = body.get("report_format", "markdown")
        if not isinstance(report_format, str) or report_format not in _REPORT_FORMATS:
            raise ApiError(1002, "report_format 只能是 markdown / pdf")
        with self._lock:
            with self._write_transaction():
                adapter = self._resolve_adapter(body.get("adapter_id"))
                datasets = self._resolve_datasets(body.get("dataset_ids"))
                if adapter["status"] != "active" or adapter["negotiation_status"] != "done":
                    raise ApiError(2011, "所选适配器尚未完成能力协商，暂不可新增评测")
                now = self._now()
                now_iso = now.isoformat()
                now_ts = self._time_clock()
                existing = self._find_idempotent(
                    meta, int(adapter["id"]), level, now_ts,
                )
                if existing is not None:
                    data = {
                        "run_id": existing["run_code"],
                        "status": existing["status"],
                        "scoped_metrics": int(existing["metric_total"]),
                        "scoped_datasets": len(self._run_datasets(int(existing["id"]))),
                    }
                    return success(data, message="已受理", meta=meta, http_status=202)

                scoped_codes = self._scoped_metric_codes(level)
                run_code = self._next_run_code(now)
                cursor = self._connection.execute(
                    """
                    INSERT INTO run(run_code, adapter_id, adapter_code_snapshot,
                        adapter_name_snapshot, level, trigger_mode, status, report_format,
                        progress, metric_total, metric_done, llm_call_limit, waiting_reason,
                        operator, created_at)
                    VALUES (?, ?, ?, ?, ?, 'manual', 'queued', ?, 0, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        run_code,
                        int(adapter["id"]),
                        adapter["adapter_code"],
                        adapter["name"],
                        level,
                        report_format,
                        len(scoped_codes),
                        self._default_call_limit(level),
                        "普通评测执行器未接入（本接口第一阶段仅承接 T2/T3 诊断）"
                        if level in ("T0", "T1")
                        else None,
                        meta.role,
                        now_iso,
                    ),
                )
                run_id = int(cursor.lastrowid)
                self._connection.execute(
                    "INSERT INTO management_run_meta(run_id, created_ts, request_id, idempotency_key) "
                    "VALUES (?, ?, ?, ?)",
                    (run_id, now_ts, meta.request_id, meta.idempotency_key),
                )
                for dataset in datasets:
                    self._connection.execute(
                        "INSERT INTO run_dataset(run_id, dataset_id, dataset_code, dataset_version, "
                        "case_total, case_done, status) VALUES (?, ?, ?, ?, ?, 0, 'queued')",
                        (
                            run_id,
                            int(dataset["id"]),
                            dataset["dataset_code"],
                            dataset["version"],
                            int(dataset["total_cases"] or 0),
                        ),
                    )
                self._append_log(
                    run_id,
                    ts=now_iso,
                    level="info",
                    message=f"已受理评测 {run_code} level={level} adapter={adapter['adapter_code']}",
                )

            if level in ("T2", "T3"):
                if self._async_diagnostics:
                    threading.Thread(
                        target=self._run_diagnostics_background,
                        args=(run_id, run_code, int(adapter["id"]), level),
                        daemon=True,
                        name=f"diag-{run_code}",
                    ).start()
                else:
                    self._execute_diagnostics(run_id, run_code, int(adapter["id"]), level)
            row = self._find_run(run_code)
            data = {
                "run_id": run_code,
                "status": row["status"],
                "scoped_metrics": int(row["metric_total"]),
                "scoped_datasets": len(datasets),
            }
            return success(data, message="已受理", meta=meta, http_status=202)

    def _find_idempotent(
        self, meta: RequestMeta, adapter_id: int, level: str, now_ts: float,
    ) -> sqlite3.Row | None:
        if meta.idempotency_key:
            row = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE m.idempotency_key = ? AND m.deleted_at IS NULL "
                "ORDER BY r.id DESC LIMIT 1",
                (meta.idempotency_key,),
            ).fetchone()
            if row is not None:
                return row
        row = self._connection.execute(
            "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
            "WHERE r.adapter_id = ? AND r.level = ? AND m.deleted_at IS NULL "
            "AND m.created_ts >= ? ORDER BY r.id DESC LIMIT 1",
            (adapter_id, level, now_ts - 60.0),
        ).fetchone()
        return row

    def _default_call_limit(self, level: str) -> int:
        from openkb_eval.agent_core.agent_settings import DEFAULT_CALL_LIMIT_BY_LEVEL

        return int(DEFAULT_CALL_LIMIT_BY_LEVEL.get(level, 40))

    def _run_diagnostics_background(
        self, run_id: int, run_code: str, adapter_id: int, level: str,
    ) -> None:
        """后台线程执行 T2/T3 诊断（POST /runs 立即返回 202 queued）。

        用独立 SQLite 连接跑（management DB 是 WAL，读请求不被写事务阻塞），
        **不持** ``self._lock``——否则轮询 ``GET /runs/{id}`` 会等锁到诊断结束。
        异常不外泄到 HTTP 层：``_execute_diagnostics`` 内部已把失败落成明确终态。
        """
        bg = sqlite3.connect(str(self.database), check_same_thread=False)
        bg.row_factory = sqlite3.Row
        try:
            bg.execute("PRAGMA foreign_keys = ON")
            bg.execute("PRAGMA busy_timeout = 30000")
            self._execute_diagnostics(run_id, run_code, adapter_id, level, conn=bg)
        finally:
            bg.close()

    def _execute_diagnostics(
        self, run_id: int, run_code: str, adapter_id: int, level: str,
        *, conn: sqlite3.Connection | None = None,
    ) -> None:
        db = conn if conn is not None else self._connection
        started = self._now()
        started_iso = started.isoformat()
        db.execute(
            "UPDATE run SET status = 'running', started_at = ? WHERE id = ?",
            (started_iso, run_id),
        )
        self._append_log(
            run_id, ts=started_iso, level="info",
            message=f"启动智能体诊断 level={level} run={run_code}", conn=db,
        )
        db.commit()
        limit = self._default_call_limit(level)
        error_text: str | None = None
        terminal_state = ""
        llm_calls = 0
        try:
            result = self._runner(
                db,
                run_code=run_code,
                adapter_id=adapter_id,
                baseline_run_id=run_id,
                level=level,
                evidence_dir=self._evidence_dir,
                llm_call_limit=limit,
            )
            terminal_state = result.log.terminal_state.value
            llm_calls = int(result.log.total_cost.llm_calls)
            for record in result.log.stages:
                stage_level = "info" if getattr(record, "phase_status", "OK") == "OK" else "warn"
                self._append_log(
                    run_id,
                    ts=record.started_at.isoformat(),
                    level=stage_level,
                    message=(
                        f"{record.stage.value} executor={record.executor.value} "
                        f"status={record.status} llm={record.llm_calls} "
                        f"probe={record.probe_calls}"
                    ),
                    conn=db,
                )
        except Exception as exc:  # noqa: BLE001 - 运行失败必须落成明确终态
            error_text = str(exc)[:500] or type(exc).__name__
            terminal_state = "FAILED"
            self._append_log(
                run_id, ts=self._now_iso(), level="error",
                message=f"诊断运行失败：{type(exc).__name__}", conn=db,
            )
        finished = self._now()
        duration_ms = max(0, int((finished - started).total_seconds() * 1000))
        if terminal_state in ("COMPLETED", "NO_INCIDENT", "INSUFFICIENT_EVIDENCE"):
            status = "completed"
            progress = 1.0
        elif error_text is None:
            status = "failed"
            error_text = f"诊断终态 {terminal_state}" if terminal_state else "诊断未完成"
            progress = 1.0
        else:
            status = "failed"
            progress = 1.0
        done = int(
            db.execute(
                "SELECT metric_total FROM run WHERE id = ?", (run_id,)
            ).fetchone()[0]
        )
        db.execute(
            "UPDATE run SET status = ?, progress = ?, metric_done = ?, "
            "llm_call_count = ?, llm_call_limit = ?, error_message = ?, "
            "finished_at = ?, duration_ms = ?, waiting_reason = NULL WHERE id = ?",
            (
                status, progress, done if status == "completed" else 0,
                llm_calls, limit,
                None if status == "completed" else error_text,
                finished.isoformat(), duration_ms, run_id,
            ),
        )
        if status == "completed":
            self._append_log(
                run_id, ts=finished.isoformat(), level="info",
                message=f"诊断完成 终态={terminal_state}", conn=db,
            )
        db.commit()

    def current_runs(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        with self._lock:
            rows = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE m.deleted_at IS NULL AND r.status IN ('queued','running','paused') "
                "ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            runs = []
            for row in rows:
                summary = self._run_summary(row)
                summary["eta_sec"] = row["eta_seconds"]
                runs.append(summary)
        return success({"runs": runs}, meta=meta)

    def list_runs(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        clauses: list[str] = ["m.deleted_at IS NULL"]
        params: list[Any] = []
        mode = args.get("mode")
        if mode is not None and str(mode).strip():
            if str(mode) not in ("auto", "manual"):
                raise ApiError(1002, "mode 只能是 auto / manual")
            clauses.append("r.trigger_mode = ?")
            params.append(str(mode))
        status = args.get("status")
        if status is not None and str(status).strip():
            clauses.append("r.status = ?")
            params.append(str(status))
        time_range = str(args.get("time_range") or "all").strip() or "all"
        if time_range not in _TIMES_RANGE:
            raise ApiError(1002, "time_range 只能是 today / 7d / 30d / all")
        cutoff = self._time_cutoff(time_range)
        if cutoff is not None:
            clauses.append("r.created_at >= ?")
            params.append(cutoff)
        where = " AND ".join(clauses)
        with self._lock:
            total = int(
                self._connection.execute(
                    "SELECT COUNT(*) FROM run r JOIN management_run_meta m "
                    f"ON m.run_id = r.id WHERE {where}",
                    params,
                ).fetchone()[0]
            )
            rows = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                f"WHERE {where} ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            items = [self._run_summary(row) for row in rows]
        return success(page(items, total=total, limit=limit, offset=offset), meta=meta)

    def history_runs(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        clauses = ["m.deleted_at IS NULL", "r.status IN ('completed','failed','partial')"]
        params: list[Any] = []
        time_range = str(args.get("time_range") or "all").strip() or "all"
        if time_range not in _TIMES_RANGE:
            raise ApiError(1002, "time_range 只能是 today / 7d / 30d / all")
        cutoff = self._time_cutoff(time_range)
        if cutoff is not None:
            clauses.append("r.created_at >= ?")
            params.append(cutoff)
        adapter = args.get("adapter_id")
        if adapter is not None and str(adapter).strip():
            resolved = self._adapter_filter_id(adapter)
            if resolved is None:
                return success(page([], total=0, limit=limit, offset=offset), meta=meta)
            clauses.append("r.adapter_id = ?")
            params.append(resolved)
        where = " AND ".join(clauses)
        with self._lock:
            total = int(
                self._connection.execute(
                    "SELECT COUNT(*) FROM run r JOIN management_run_meta m "
                    f"ON m.run_id = r.id WHERE {where}",
                    params,
                ).fetchone()[0]
            )
            rows = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                f"WHERE {where} ORDER BY r.finished_at DESC, r.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            items = [self._run_summary(row) for row in rows]
        return success(page(items, total=total, limit=limit, offset=offset), meta=meta)

    def _time_cutoff(self, time_range: str) -> str | None:
        if time_range == "all":
            return None
        now = self._now()
        if time_range == "today":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return start.isoformat()
        days = 7 if time_range == "7d" else 30
        return (now - timedelta(days=days)).isoformat()

    def _adapter_filter_id(self, raw: Any) -> int | None:
        try:
            row = self._resolve_adapter(raw)
        except ApiError:
            return None
        return int(row["id"])

    def get_run(self, run_id: Any, meta: RequestMeta) -> Response:
        with self._lock:
            row = self._find_run(run_id)
            data = self._run_summary(row)
        return success(data, meta=meta)

    def get_run_logs(self, run_id: Any, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        after_seq = parse_query_int(args.get("after_seq"), "after_seq", minimum=0) or 0
        only_warning = parse_bool_flag(args.get("only_warning"), "only_warning")
        with self._lock:
            row = self._find_run(run_id)
            clauses = ["run_id = ?", "seq > ?"]
            params: list[Any] = [int(row["id"]), after_seq]
            if only_warning:
                clauses.append("level IN ('warn','error')")
            rows = self._connection.execute(
                "SELECT seq, ts, probe, level, message FROM run_log "
                f"WHERE {' AND '.join(clauses)} ORDER BY seq",
                params,
            ).fetchall()
            max_row = self._connection.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM run_log WHERE run_id = ?",
                (int(row["id"]),),
            ).fetchone()
            items = [
                {
                    "seq": int(item["seq"]),
                    "ts": item["ts"],
                    "probe": item["probe"],
                    "level": item["level"],
                    "text": item["message"],
                }
                for item in rows
            ]
            next_seq = int(max_row[0]) if max_row is not None else after_seq
        return success({"next_seq": next_seq, "items": items}, meta=meta)

    def pause_run(self, run_id: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        with self._lock:
            row = self._find_run(run_id)
            status = row["status"]
            if status in _TERMINAL_RUN_STATUS:
                raise ApiError(2021, "终态批次不可暂停")
            if status != "paused":
                self._connection.execute(
                    "UPDATE run SET status = 'paused', waiting_reason = '人工暂停' WHERE id = ?",
                    (int(row["id"]),),
                )
                self._append_log(
                    int(row["id"]), ts=self._now_iso(), level="info",
                    message="批次已暂停",
                )
                self._connection.commit()
            data = self._run_summary(self._find_run(int(row["id"])))
        return success(data, message="已暂停", meta=meta)

    def resume_run(self, run_id: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        with self._lock:
            row = self._find_run(run_id)
            if row["status"] != "paused":
                raise ApiError(2021, "仅 paused 状态可恢复")
            self._connection.execute(
                "UPDATE run SET status = 'queued', waiting_reason = NULL WHERE id = ?",
                (int(row["id"]),),
            )
            self._append_log(
                int(row["id"]), ts=self._now_iso(), level="info",
                message="批次已恢复排队",
            )
            self._connection.commit()
            data = self._run_summary(self._find_run(int(row["id"])))
        return success(data, message="已恢复", meta=meta)

    def delete_run(self, run_id: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        with self._lock:
            row = self._find_run(run_id)
            status = row["status"]
            if status not in _DELETABLE_RUN_STATUS:
                raise ApiError(2022, "已完成批次不可删除")
            now_iso = self._now_iso()
            self._connection.execute(
                "INSERT INTO management_run_meta(run_id, deleted_at, created_ts) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET deleted_at = excluded.deleted_at",
                (int(row["id"]), now_iso, self._time_clock()),
            )
            self._connection.commit()
        return success({"run_id": row["run_code"], "deleted": True}, message="已删除", meta=meta)

    # -- /events ----------------------------------------------------------

    def _event_metric_names(self) -> dict[str, str]:
        rows = self._connection.execute(
            "SELECT metric_code, name FROM metric_definition"
        ).fetchall()
        return {str(row["metric_code"]): str(row["name"]) for row in rows}

    @staticmethod
    def _event_item(row: sqlite3.Row, names: Mapping[str, str]) -> dict[str, Any]:
        metric_code = str(row["metric_code"])
        normalized = to_code(metric_code)
        return {
            "event_id": row["event_code"],
            "metric_code": metric_code,
            "metric_name": names.get(metric_code) or names.get(normalized) or metric_code,
            "value": row["metric_value"],
            "breach": {"value": row["breach_value"], "desc": row["breach_desc"]},
            "duration": row["duration_desc"],
            "related_change": row["related_change"],
            "level": row["level"],
            "status": row["status"],
            "attribution_class": row["attribution_class"],
        }

    def list_events(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        clauses: list[str] = []
        params: list[Any] = []
        adapter = args.get("adapter_id")
        if adapter is not None and str(adapter).strip():
            adapter_id = self._adapter_filter_id(adapter)
            if adapter_id is None:
                return success(page([], total=0, limit=limit, offset=offset), meta=meta)
            clauses.append("adapter_id = ?")
            params.append(adapter_id)
        status = args.get("status")
        if status is not None and str(status).strip():
            text = str(status)
            if text not in _EVENT_STATUS:
                raise ApiError(1002, "status 只能是 open / analyzing / closed")
            clauses.append("status = ?")
            params.append(text)
        level = args.get("level")
        if level is not None and str(level).strip():
            text = str(level)
            if text not in ("T1", "T2", "T3"):
                raise ApiError(1002, "level 只能是 T1 / T2 / T3")
            clauses.append("level = ?")
            params.append(text)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            total = int(
                self._connection.execute(
                    f"SELECT COUNT(*) FROM event {where}", params
                ).fetchone()[0]
            )
            rows = self._connection.execute(
                f"SELECT * FROM event {where} ORDER BY created_at DESC, id DESC "
                "LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            names = self._event_metric_names()
            items = [self._event_item(row, names) for row in rows]
        return success(page(items, total=total, limit=limit, offset=offset), meta=meta)

    def _reopen_event(self, chg_code: str) -> None:
        """撤销受理后把关联事件恢复为观察中，清空旧复测与关闭时刻。

        复测成功后重新建立关单链，避免报告继续引用撤销前的结论文本。
        """
        self._connection.execute(
            "UPDATE event SET status = 'analyzing', verification_run_id = NULL, closed_at = NULL "
            "WHERE id = (SELECT event_id FROM evolution_loop WHERE id = ("
            "SELECT loop_id FROM change_request WHERE chg_code = ?)) AND status = 'closed'",
            (chg_code,),
        )

    def _require_gain_confirmation(self, row: sqlite3.Row) -> None:
        """收益确认、观察周期与竞争提案均满足时才允许关单。

        仅存在复测批次不足以关单：必须有已归档的 CONFIRMED 提案、
        回滚状态为 NOT_REQUIRED、观察周期完整，且同一事件没有其他待验证提案。
        有正式提案库时进一步校验逐周期观察结果与收益策略一致。
        """
        archive = self._connection.execute(
            "SELECT proposal_id FROM evolution_archive WHERE loop_id = ("
            "SELECT id FROM evolution_loop WHERE event_id = ?) LIMIT 1",
            (row["id"],),
        ).fetchone()
        if archive is None:
            return
        change = self._connection.execute(
            "SELECT chg_code, status, rollback_status FROM change_request WHERE id = ?",
            (archive["proposal_id"],),
        ).fetchone()
        if change is None:
            raise ApiError(2041, "缺少可核验的收益确认")
        if change["status"] != "CONFIRMED" or change["rollback_status"] != "NOT_REQUIRED":
            raise ApiError(2041, "收益尚未确认或变更仍需回滚")
        competing = self._connection.execute(
            "SELECT 1 FROM change_request c JOIN evolution_loop l ON l.id = c.loop_id "
            "WHERE l.event_id = ? AND c.chg_code != ? AND c.status NOT IN ('rejected','CONFIRMED') LIMIT 1",
            (row["id"], change["chg_code"]),
        ).fetchone()
        if competing is not None:
            raise ApiError(2041, "同一事件仍有其他待验证提案")
        if self._proposals is not None:
            self._verify_observations(change["chg_code"], row)

    def _verify_observations(self, code: str, row: sqlite3.Row) -> None:
        """逐周期校验：周期数与策略一致、观察批次与任务/适配器/基线一致。"""
        from openkb_eval.evolve.proposal_verification import _cycles, _plan

        record = self._proposals.get(code)
        if record is None:
            raise ApiError(2041, "缺少可核验的提案生命周期")
        try:
            _, plan = _plan(record)
        except Exception as exc:  # noqa: BLE001 - 缺方案即不可关单
            raise ApiError(2041, "提案缺少锁定的验证方案") from exc
        cycles = _cycles(record)
        required = plan.gain_policy.observation_periods if plan.gain_policy else 2
        observations = [
            event for event in record.later_events
            if event.event_type == "VERIFICATION" and event.detail
            and event.detail.get("phase") == "OBSERVATION"
        ]
        if len(cycles) != required or len(observations) != required:
            raise ApiError(2041, "观察周期未完整验证")
        target = plan.baseline.scope.target_id
        adapter = plan.baseline.scope.adapter_id
        for cycle in cycles:
            matched = [
                event for event in observations
                if (event.detail or {}).get("cycle_id") == cycle.cycle_id
                and not (event.detail or {}).get("issues")
            ]
            if not matched:
                raise ApiError(2041, "存在未完成的观察周期")
            batch = matched[-1].detail.get("batch") or {}
            retest = batch.get("retest") or {}
            scope = batch.get("scope") or {}
            if (
                retest.get("cycle_id") != cycle.cycle_id
                or (scope.get("target_id"), scope.get("adapter_id")) != (target, adapter)
            ):
                raise ApiError(2041, "复测与基线或适配器不一致")
            local_adapter = self._adapter_code(row["adapter_id"]) if row["adapter_id"] else None
            if adapter and local_adapter and adapter != local_adapter:
                raise ApiError(2041, "复测批次与被测适配器不一致")

    def _adapter_code(self, adapter_id: int) -> str | None:
        found = self._connection.execute(
            "SELECT adapter_code FROM adapter WHERE id = ?", (adapter_id,),
        ).fetchone()
        return found[0] if found else None

    def _latest_verification_run(self, row: sqlite3.Row) -> int | None:
        """用提案库里的复测批次号找本地已完成的同适配器批次。"""
        archive = self._connection.execute(
            "SELECT proposal_id FROM evolution_archive WHERE loop_id = ("
            "SELECT id FROM evolution_loop WHERE event_id = ?) LIMIT 1", (row["id"],),
        ).fetchone()
        record = self._proposals.get(
            self._connection.execute(
                "SELECT chg_code FROM change_request WHERE id = ?", (archive["proposal_id"],),
            ).fetchone()[0]
        ) if archive is not None else None
        if record is None:
            return None
        batch_ids = [
            (event.detail or {}).get("batch", {}).get("batch_id")
            for event in reversed(record.later_events)
            if event.event_type == "VERIFICATION" and event.detail
            and event.detail.get("phase") == "OBSERVATION"
        ]
        for batch_id in batch_ids:
            if not batch_id:
                continue
            found = self._connection.execute(
                "SELECT id FROM run WHERE run_code = ? AND adapter_id = ? AND status = 'completed'",
                (str(batch_id), row["adapter_id"]),
            ).fetchone()
            if found is not None:
                return int(found[0])
        return None

    def _find_event(self, identifier: Any) -> sqlite3.Row:
        text = str(identifier).strip()
        row = None
        if text.isdigit():
            row = self._connection.execute(
                "SELECT * FROM event WHERE id = ?", (int(text),)
            ).fetchone()
        if row is None:
            row = self._connection.execute(
                "SELECT * FROM event WHERE event_code = ?", (text,)
            ).fetchone()
        if row is None:
            raise ApiError(2001, f"事件不存在：{identifier}")
        return row

    def get_event(self, event_id: Any, meta: RequestMeta) -> Response:
        with self._lock:
            row = self._find_event(event_id)
            names = self._event_metric_names()
            item = self._event_item(row, names)
            windows = sqlite_json(row["metric_window_json"], []) or []
            ci = None
            if isinstance(windows, list) and windows:
                first = windows[0]
                points = first.get("points") if isinstance(first, dict) else None
                if isinstance(points, list) and points:
                    last = points[-1]
                    if (
                        isinstance(last, dict)
                        and last.get("ci_lower") is not None
                        and last.get("ci_upper") is not None
                    ):
                        ci = {"lower": last["ci_lower"], "upper": last["ci_upper"]}
            related_raw = row["related_change"]
            related: Any = None
            if related_raw:
                parsed = sqlite_json(related_raw, None)
                if isinstance(parsed, dict):
                    related = parsed
                else:
                    related = {
                        "type": None, "ref": None, "desc": str(related_raw), "at": None,
                    }
            triggered_report = None
            if row["run_id"] is not None:
                report_row = self._connection.execute(
                    "SELECT report_code FROM report WHERE run_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (int(row["run_id"]),),
                ).fetchone()
                if report_row is not None:
                    triggered_report = str(report_row["report_code"])
            data = {
                **item,
                "target": row["target_value"],
                "ci": ci,
                "breach": {"value": row["breach_value"], "rule": row["breach_desc"]},
                "related_change": related,
                "triggered_report": triggered_report,
                "created_at": row["created_at"],
                "closed_at": row["closed_at"],
                "verification_run_id": row["verification_run_id"],
                "summary": row["summary"],
                "outcome": row["outcome"],
            }
        return success(data, meta=meta)

    def ack_event(self, event_id: Any, payload: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        body = require_object(payload)
        action = body.get("action")
        if action != "close":
            raise ApiError(1002, "action 仅支持 close")
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise ApiError(1002, "note 必须是字符串")
        with self._lock, self._write_transaction():
            row = self._find_event(event_id)
            if row["status"] == "closed":
                return success(
                    {"event_id": row["event_code"], "status": "closed"},
                    message="已关闭", meta=meta,
                )
            self._require_gain_confirmation(row)
            verification_id = row["verification_run_id"]
            if verification_id is None and self._proposals is not None:
                # 收益确认来自提案库时，用最近复测批次作为关单证据。
                verification_id = self._latest_verification_run(row)
            verification = self._connection.execute(
                "SELECT 1 FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.id = ? AND r.id IS NOT ? AND r.adapter_id = ? "
                "AND r.status = 'completed' AND m.deleted_at IS NULL",
                (verification_id, row["run_id"], row["adapter_id"]),
            ).fetchone()
            if verification is None:
                raise ApiError(2041, "需要同适配器下已完成且不同于原批次的复测")
            now_iso = self._now_iso()
            self._connection.execute(
                "UPDATE event SET status = 'closed', closed_at = ?, verification_run_id = ? "
                "WHERE id = ?",
                (now_iso, verification_id, int(row["id"])),
            )
            self._connection.execute(
                "UPDATE evolution_loop SET stage_status = 'done' "
                "WHERE event_id = ? AND stage_status = 'waiting_approval'",
                (int(row["id"]),),
            )
            self._connection.execute(
                "INSERT INTO management_event_ack(event_id, note, acked_at, actor) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(event_id) DO UPDATE SET "
                "note = excluded.note, acked_at = excluded.acked_at, actor = excluded.actor",
                (int(row["id"]), note, now_iso, meta.user or meta.role),
            )
            data = {"event_id": row["event_code"], "status": "closed",
                    "verification_run_id": verification_id}
        return success(data, message="已关闭", meta=meta)

    # -- Second phase -----------------------------------------------------

    @staticmethod
    def _require_actor(meta: RequestMeta) -> str:
        meta.require_operator()
        if not meta.user or meta.user != meta.user.strip():
            raise ApiError(1003, "操作需要经过宿主认证的身份")
        return meta.user

    def _proposal_record(self, identifier: str):
        """优先从真实运行提案库读取；没有对应提案时返回 ``None``。"""
        if self._proposals is None:
            return None
        return self._proposals.get(identifier)

    def list_change_requests(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        with self._lock:
            if self._proposals is not None and self._proposals.list_all():
                return success(self._proposals.list(args), meta=meta)
            return success(self._changes.list(args), meta=meta)

    def get_change_request(self, identifier: str, meta: RequestMeta) -> Response:
        with self._lock:
            record = self._proposal_record(identifier)
            if record is not None:
                return success(self._proposals.detail(record), meta=meta)
            return success(self._changes.detail(identifier), meta=meta)

    def approve_change_request(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        actor = self._require_actor(meta)
        with self._lock:
            if self._proposal_record(identifier) is not None:
                result = self._proposals.decide(identifier, payload, actor, ApprovalDecision.APPROVE)
            else:
                result = self._changes.decide(identifier, payload, actor, ApprovalDecision.APPROVE)
        # 会签达门槛 → APPROVED：宿主注入的 on_approved 立即真实生效（REQ-F-07「批准后生效」）。
        if self._on_approved is not None:
            record = self._proposal_record(identifier)
            if record is not None and record.status is ProposalStatus.APPROVED:
                self._on_approved(record.proposal_ref, actor)
                refreshed = self._proposal_record(identifier)
                if refreshed is not None:
                    result = self._proposals.detail(refreshed)
        return success(result, message="已记录审批", meta=meta)

    def reject_change_request(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        actor = self._require_actor(meta)
        with self._lock:
            if self._proposal_record(identifier) is not None:
                result = self._proposals.decide(identifier, payload, actor, ApprovalDecision.REJECT)
            else:
                result = self._changes.decide(identifier, payload, actor, ApprovalDecision.REJECT)
        return success(result, message="已记录驳回", meta=meta)

    def revoke_change_request(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        """按 change-request 维度撤销；原因进入管理动作流水并回显验证摘要。"""
        return self._change_action(identifier, payload, meta, action="revoke")

    def retest_change_request(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        """撤销成功后按 change-request 维度复测；未撤销不得复测。"""
        return self._change_action(identifier, payload, meta, action="retest")

    def resume_change_request(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        """Continuation is a host-specific capability; generic hosts reject safely."""
        self._require_actor(meta)
        raise ApiError(2021, "当前部署未提供已批准原单的受控续办入口", http_status=409)

    def _change_action(
        self, identifier: str, payload: Any, meta: RequestMeta, *, action: str,
    ) -> Response:
        actor = self._require_actor(meta)
        body = require_object(payload)
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ApiError(1002, "原因必填，且不超过 2000 字")
        reason = reason.strip()
        with self._lock:
            record = self._proposal_record(identifier)
            if record is not None:
                detail = self._proposals.detail(record)
            else:
                detail = self._changes.detail(identifier)
            if action not in detail.get("allowed_actions", []):
                raise ApiError(2021, f"当前状态不允许 {action}")
            if action == "retest" and detail.get("rollback_status") != "ROLLED_BACK":
                raise ApiError(2043, "撤销尚未成功，不能复测")
        chg_id = detail["chg_id"]
        if self._rollback_dispatcher is None:
            raise ApiError(3001, "尚未接入授权的回滚与复测执行器", http_status=503)

        def execute(request: Any) -> str:
            """调用宿主执行端；返回值即真实回执编号。"""
            key = getattr(request, "request_id", None) or request_id
            try:
                run_code = self._rollback_dispatcher(actor, chg_id, key)
            except PermissionError as exc:
                raise ApiError(1004, "当前身份无权执行该操作") from exc
            except (TimeoutError, ConnectionError) as exc:
                raise ApiError(3001, "执行受理状态未知，请按原请求重查", http_status=503) from exc
            if not isinstance(run_code, str) or not run_code.strip():
                raise ApiError(3001, "执行器尚未返回可查询的批次编号", http_status=503)
            return run_code.strip()

        # 同一变更单 + 动作使用稳定请求号：重复提交视为重放，不会二次执行。
        request_id = f"{action}:{chg_id}"
        # 真实运行提案库优先；否则检查控制台库是否也有正式提案生命周期，
        # 都没有时保持原有宿主执行器路径，避免旧数据无法处置。
        if self._proposal_record(chg_id) is not None:
            with self._lock:
                if action == "revoke":
                    proposal, retest_state = self._proposals.revoke(
                        chg_id, actor=actor, reason=reason, request_id=request_id, execute=execute,
                    )
                else:
                    proposal, retest_state = self._proposals.retest(
                        chg_id, actor=actor, reason=reason,
                    )
                run_code = next((
                    ((event.detail or {}).get("receipt") or {}).get("receipt_ref")
                    for event in reversed(proposal.later_events)
                    if event.event_type == "ROLLBACK" and event.detail
                ), None) or (getattr(proposal, "proposal_ref", None) and request_id)
            if action == "revoke":
                self._reopen_event(chg_id)
            return success(
                {"chg_id": chg_id, "action": action, "run_code": run_code,
                 "retest_state": retest_state, "source": "proposal_db"},
                message="已受理", meta=meta, http_status=202,
            )

        # 只有存在正式提案生命周期时才走生命周期登记；历史库仅有 change_request 行，
        # 保持原有的宿主执行器路径，避免旧数据无法处置。
        has_lifecycle = self._changes.proposal(chg_id) is not None
        if action == "revoke" and has_lifecycle:
            authorization_ref = f"change-request:{chg_id}"
            with self._lock:
                registered, retest_state = self._changes.revoke_via_lifecycle(
                    chg_id, actor=actor, request_id=request_id,
                    authorization_ref=authorization_ref, reason=reason, execute=execute,
                    submit_retest=self._retest_submitter,
                )
            receipt = (registered.event.detail or {}).get("receipt") or {}
            run_code = str(receipt.get("receipt_ref") or request_id)
            with self._lock, self._write_transaction():
                self._changes.record_action(
                    chg_id, action=action, actor=actor, reason=reason, run_code=run_code,
                )
                self._reopen_event(chg_id)
            return success(
                {"chg_id": chg_id, "action": action, "run_code": run_code,
                 "retest_state": retest_state},
                message="已受理", meta=meta, http_status=202,
            )

        if action == "retest" and has_lifecycle:
            with self._lock:
                request, retest_state = self._changes.retest_via_lifecycle(
                    chg_id, actor=actor, reason=reason, submit_retest=self._retest_submitter,
                )
            run_code = (request.task_id if request is not None else None) or request_id
            with self._lock, self._write_transaction():
                self._changes.record_action(
                    chg_id, action=action, actor=actor, reason=reason, run_code=run_code,
                )
            return success(
                {"chg_id": chg_id, "action": action, "run_code": run_code,
                 "retest_state": retest_state},
                message="已受理", meta=meta, http_status=202,
            )

        # 旧库兼容：无提案生命周期时仍由宿主执行器完成撤销/复测。
        run_code = execute(_LegacyRequest(request_id))
        with self._lock, self._write_transaction():
            self._changes.record_action(
                chg_id, action=action, actor=actor, reason=reason, run_code=run_code,
            )
            if action == "revoke":
                self._connection.execute(
                    "UPDATE change_request SET rollback_status = 'ROLLED_BACK' WHERE chg_code = ?",
                    (chg_id,),
                )
                self._reopen_event(chg_id)
        return success(
            {"chg_id": chg_id, "action": action, "run_code": run_code},
            message="已受理", meta=meta, http_status=202,
        )

    def rollback_loop(self, loop_id: str, meta: RequestMeta) -> Response:
        actor = self._require_actor(meta)
        with self._lock:
            proposal = self._changes.rollback_target(loop_id)
        # The dispatcher is the target-specific authorization and durable operation boundary.
        # Do not run network I/O while the SQLite connection is locked.
        if self._rollback_dispatcher is None:
            raise ApiError(3001, "尚未接入授权的回滚与复测执行器", http_status=503)
        try:
            run_code = self._rollback_dispatcher(actor, proposal, f"rollback:{proposal}")
        except PermissionError as exc:
            raise ApiError(1004, "当前身份无权回滚此变更") from exc
        except (TimeoutError, ConnectionError) as exc:
            raise ApiError(3001, "回滚受理状态未知，请按原请求重查", http_status=503) from exc
        if not isinstance(run_code, str) or not run_code.strip():
            raise ApiError(3001, "执行器尚未返回可查询的复测编号", http_status=503)
        return success({"rollback_run_id": run_code}, message="已受理", meta=meta, http_status=202)

    def report_summary(self, meta: RequestMeta) -> Response:
        with self._lock:
            return success(self._reports.summary(), meta=meta)

    def list_reports(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        with self._lock:
            return success(self._reports.list(args), meta=meta)

    def get_report(self, identifier: str, meta: RequestMeta) -> Response:
        with self._lock:
            return success(self._reports.detail(identifier), meta=meta)

    def get_report_evidence(self, report_id: str, evidence_id: str, meta: RequestMeta) -> Response:
        with self._lock:
            public = self._reports.evidence(report_id, evidence_id)
        if self._evidence_reader is not None:
            if not meta.user:
                raise ApiError(1003, "证据快照需要经过宿主认证的身份")
            try:
                snapshot = self._evidence_reader(meta.user, report_id, evidence_id)
            except PermissionError as exc:
                raise ApiError(1004, "当前身份无权查看证据快照") from exc
            if snapshot is not None:
                public["snapshot"] = dict(snapshot)
        return success(public, meta=meta)

    def assistant_chat(self, payload: Any, meta: RequestMeta, *, prefix: str = "/api/v1") -> Response:
        if not meta.user:
            raise ApiError(1003, "评测助手需要经过宿主认证的身份")
        if meta.workspace_id not in (None, "1"):
            raise ApiError(1004, "当前接口仅支持单租户空间")
        with self._lock:
            data = self._assistant.chat(payload, prefix=prefix, can_write=meta.can_write)
        return success(data, meta=meta)

    # -- /evolution -------------------------------------------------------

    @staticmethod
    def _loop_stages(loop_row: sqlite3.Row) -> list[dict[str, Any]]:
        records = sqlite_json(loop_row["stages_json"], None)
        by_stage: dict[str, dict[str, Any]] = {}
        if isinstance(records, list):
            for record in records:
                if isinstance(record, dict) and record.get("stage"):
                    by_stage[str(record["stage"]).upper()] = record
        order = ["PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING", "EVOLVING"]
        current_stage = int(loop_row["stage"] or 0)
        stage_status = str(loop_row["stage_status"] or "running")
        stages: list[dict[str, Any]] = []
        for index, (number, name, executor) in enumerate(_STAGE_DEFS):
            stage_key = order[index]
            record = by_stage.get(stage_key)
            if record is not None:
                phase = str(record.get("phase_status") or "OK")
                if phase == "OK":
                    status = "done"
                else:
                    status = "failed"
                if number == 5 and stage_status == "waiting_approval":
                    status = "pending_approval"
            elif number < current_stage:
                status = "done"
            elif number == current_stage:
                status = {
                    "waiting_approval": "pending_approval",
                    "failed": "failed",
                    "done": "done",
                    "running": "running",
                }.get(stage_status, "running")
            else:
                status = "pending"
            entry: dict[str, Any] = {
                "stage": number, "name": name, "status": status, "executor": executor,
            }
            if number == 2 and loop_row["plan_ref"]:
                entry["ref"] = loop_row["plan_ref"]
            if record is not None and record.get("output_ref"):
                entry["output_ref"] = record["output_ref"]
            if record is not None:
                # 五阶段逐段耗时与调用计数：数据已在 stages_json 里（AgentRunLog dump），
                # 这里补吐给前端「五阶段展示」用（REQUIREMENTS §3.4.8 要求标耗时）。
                for key in ("started_at", "ended_at", "llm_calls", "probe_calls", "round"):
                    if record.get(key) is not None:
                        entry[key] = record[key]
                duration_ms = _iso_duration_ms(
                    record.get("started_at"), record.get("ended_at")
                )
                if duration_ms is not None:
                    entry["duration_ms"] = duration_ms
            stages.append(entry)
        return stages

    def _loop_item(self, loop_row: sqlite3.Row) -> dict[str, Any]:
        llm_limit = int(loop_row["llm_limit"] or 0)
        llm_calls = int(loop_row["llm_calls"] or 0)
        finished_at = loop_row["finished_at"]
        return {
            "loop_id": f"#{loop_row['id']}",
            "id": int(loop_row["id"]),
            "loop_code": loop_row["loop_code"],
            "level": loop_row["level"],
            "trigger": loop_row["trigger_desc"],
            "status": loop_row["stage_status"],
            "terminal_state": loop_row["terminal_state"],
            "stage": int(loop_row["stage"] or 1),
            "plan_ref": loop_row["plan_ref"],
            "llm_calls": llm_calls,
            "llm_limit": llm_limit,
            "started_at": loop_row["started_at"],
            "finished_at": finished_at,
            "event_id": self._event_code_for(int(loop_row["id"])),
            "stages": self._loop_stages(loop_row),
        }

    def _event_code_for(self, loop_id: int) -> str | None:
        row = self._connection.execute(
            "SELECT e.event_code FROM evolution_loop l "
            "LEFT JOIN event e ON e.id = l.event_id WHERE l.id = ?",
            (loop_id,),
        ).fetchone()
        if row is None or row["event_code"] is None:
            return None
        return str(row["event_code"])

    def evolution_current(self, meta: RequestMeta) -> Response:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM evolution_loop "
                "ORDER BY (finished_at IS NOT NULL), id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return success(None, meta=meta)
            llm_limit = int(row["llm_limit"] or 0)
            llm_calls = int(row["llm_calls"] or 0)
            data = {
                "loop_id": f"#{row['id']}",
                "level": row["level"],
                "trigger": row["trigger_desc"],
                "stages": self._loop_stages(row),
                "agent_stats": {
                    "running": row["stage_status"] == "running" and not row["finished_at"],
                    "llm_calls": f"{llm_calls}/{llm_limit}",
                    "llm_budget": llm_limit,
                },
                "guardrails": list(_GUARDRAILS),
                "plan_ref": row["plan_ref"],
                "status": row["stage_status"],
                "terminal_state": row["terminal_state"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
            }
        return success(data, meta=meta)

    def evolution_loops(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        with self._lock:
            total = int(
                self._connection.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0]
            )
            rows = self._connection.execute(
                "SELECT * FROM evolution_loop ORDER BY started_at DESC, id DESC "
                "LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            items = [self._loop_item(row) for row in rows]
        return success(page(items, total=total, limit=limit, offset=offset), meta=meta)

    def evolution_detail(self, loop_id: str, meta: RequestMeta) -> Response:
        """单条进化循环的完整过程（五阶段耗时 + 计划/探针/证据/归因/提案，只读聚合）。

        数据来源全部是既有落库产物，不新增采集、不写库、不触发运行：
        ``evolution_loop``（stages_json/total_cost_json/perception_json）+
        ``eval_recipe`` / ``attribution_record`` / ``change_request``（按 loop_id）+
        ``handoff_run_link`` / ``handoff_step_result`` → ``probe_call`` / ``evidence``。

        ``loop_id`` 兼容 ``#12`` / ``12`` / ``loop_code`` 三种写法。
        """
        text = str(loop_id).strip().removeprefix("#")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM evolution_loop WHERE loop_code = ? OR CAST(id AS TEXT) = ?",
                (str(loop_id).strip(), text),
            ).fetchone()
            if row is None:
                raise ApiError(2001, "进化循环不存在")
            data = self._loop_detail(row)
        return success(data, meta=meta)

    def _loop_detail(self, loop_row: sqlite3.Row) -> dict[str, Any]:
        """把一条循环的完整过程组装成详情视图（供「查看完整过程」前端）。"""
        loop_pk = int(loop_row["id"])
        data: dict[str, Any] = {
            **self._loop_item(loop_row),
            "rules_version": loop_row["rules_version"],
            "completed_scope": loop_row["completed_scope"],
            "total_cost": sqlite_json(loop_row["total_cost_json"], None),
            "perception": sqlite_json(loop_row["perception_json"], None),
            "mock_boundary": sqlite_json(loop_row["mock_boundary_json"], None),
        }

        recipes: list[dict[str, Any]] = []
        for r in self._connection.execute(
            "SELECT * FROM eval_recipe WHERE loop_id = ? ORDER BY round, version, id", (loop_pk,)
        ).fetchall():
            recipes.append({
                "recipe_code": r["recipe_code"], "round": r["round"], "version": r["version"],
                "intent": r["intent"], "steps": sqlite_json(r["steps_json"], []),
                "dataset_refs": sqlite_json(r["dataset_refs_json"], []),
                "sampling_intent": sqlite_json(r["sampling_intent_json"], None),
                "execution_policy_ref": r["execution_policy_ref"], "rationale": r["rationale"],
                "validation_status": r["validation_status"],
                "validation_errors": sqlite_json(r["validation_errors_json"], []),
                "created_at": r["created_at"],
            })
        data["recipes"] = recipes

        attributions: list[dict[str, Any]] = []
        for a in self._connection.execute(
            "SELECT * FROM attribution_record WHERE loop_id = ? ORDER BY round, id", (loop_pk,)
        ).fetchall():
            attributions.append({
                "attribution_code": a["attribution_code"], "round": a["round"],
                "status": a["status"], "root_cause_class": a["root_cause_class"],
                "hypothesis": a["hypothesis"],
                "evidence_chain": sqlite_json(a["evidence_chain_json"], []),
                "contradicting_evidence": sqlite_json(a["contradicting_json"], []),
                "missing_evidence": sqlite_json(a["missing_evidence_json"], []),
                "confidence_note": a["confidence_note"],
                "needs_further_probe": bool(a["needs_further_probe"]),
                "proposed_checks": sqlite_json(a["proposed_checks_json"], []),
                "source_run_ids": sqlite_json(a["source_run_ids_json"], []),
                "created_at": a["created_at"],
            })
        data["attributions"] = attributions

        changes: list[dict[str, Any]] = []
        for c in self._connection.execute(
            "SELECT * FROM change_request WHERE loop_id = ? ORDER BY id", (loop_pk,)
        ).fetchall():
            changes.append({
                "chg_code": c["chg_code"], "title": c["title"], "risk_level": c["risk_level"],
                "target_type": c["target_type"], "target_name": c["target_name"],
                "proposal_type": c["proposal_type"],
                "change_content": sqlite_json(c["change_content"], None),
                "reason": c["reason"], "expected_benefit": c["expected_benefit"],
                "rollback_plan": c["rollback_plan"], "status": c["status"],
                "required_approvals": c["required_approvals"],
                "current_approvals": c["current_approvals"],
                "rollback_status": c["rollback_status"],
                "evidence_chain": sqlite_json(c["evidence_chain_json"], []),
                "created_at": c["created_at"], "decided_at": c["decided_at"],
            })
        data["change_requests"] = changes

        # 探针调用与证据：按「本轮行动批次的 run_id」聚合。run_id 为数字主键，
        # 从 handoff_step_result.related_run_id 取；旧库无 handoff 表时如实返回空表。
        run_ids: set[int] = set()
        try:
            rows = self._connection.execute(
                "SELECT DISTINCT related_run_id FROM handoff_step_result "
                "WHERE recipe_id IN (SELECT id FROM eval_recipe WHERE loop_id = ?) "
                "AND related_run_id IS NOT NULL",
                (loop_pk,),
            ).fetchall()
            run_ids.update(int(r[0]) for r in rows)
        except sqlite3.OperationalError:
            run_ids = set()

        probe_calls: list[dict[str, Any]] = []
        evidence: list[dict[str, Any]] = []
        if run_ids:
            marks = ",".join("?" for _ in run_ids)
            ids = tuple(sorted(run_ids))
            for p in self._connection.execute(
                f"SELECT * FROM probe_call WHERE run_id IN ({marks}) ORDER BY called_at, id", ids
            ).fetchall():
                probe_calls.append({
                    "probe": p["probe"], "status": p["status"], "latency_ms": p["latency_ms"],
                    "error_code": p["error_code"], "error_message": p["error_message"],
                    "retry_count": p["retry_count"], "called_at": p["called_at"],
                })
            for e in self._connection.execute(
                f"SELECT * FROM evidence WHERE related_run_id IN ({marks}) ORDER BY id", ids
            ).fetchall():
                evidence.append({
                    "evidence_code": e["evidence_code"],
                    "evidence_type": e["evidence_type"], "title": e["title"],
                    "detail": e["detail"], "payload_ref": e["payload_ref"],
                    "payload_digest": e["payload_digest"], "created_at": e["created_at"],
                })
        data["probe_calls"] = probe_calls
        data["evidence"] = evidence

        try:
            link = self._connection.execute(
                "SELECT run_id FROM handoff_run_link WHERE loop_id = ?", (loop_pk,)
            ).fetchone()
            data["run_id"] = str(link["run_id"]) if link is not None else None
        except sqlite3.OperationalError:
            data["run_id"] = None
        return data

    def evolution_archive(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        with self._lock:
            total_loops = int(
                self._connection.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0]
            )
            aggregate = self._connection.execute(
                "SELECT COUNT(*) AS closed, "
                "SUM(CASE WHEN verdict = 'falsified' THEN 1 ELSE 0 END) AS falsified, "
                "COALESCE(SUM(gain_value), 0) AS gain "
                "FROM evolution_archive"
            ).fetchone()
            total = int(
                self._connection.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0]
            )
            rows = self._connection.execute(
                "SELECT a.*, l.loop_code, l.level, l.trigger_desc FROM evolution_archive a "
                "JOIN evolution_loop l ON l.id = a.loop_id "
                "ORDER BY a.closed_at DESC, a.id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            items = []
            for row in rows:
                items.append({
                    "loop_id": f"#{row['loop_id']}",
                    "gain_pp": row["gain_value"],
                    "gain_unit": row["gain_unit"],
                    "verdict": "收益成立" if row["verdict"] == "gain_confirmed" else "收益失效",
                    "verdict_code": row["verdict"],
                    "path": row["improvement_path"],
                    "closed_at": row["closed_at"],
                    "proposal_id": row["proposal_id"],
                    "rollback_at": row["rollback_at"],
                })
            running_rows = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE m.deleted_at IS NULL AND r.status IN ('queued','running') "
                "ORDER BY r.created_at DESC, r.id DESC LIMIT 20"
            ).fetchall()
            running_tasks = []
            for row in running_rows:
                total_cases = int(row["metric_total"] or 0)
                done_cases = int(row["metric_done"] or 0)
                eta = row["eta_seconds"]
                running_tasks.append({
                    "type": row["level"],
                    "name": f"{row['adapter_name_snapshot']} · {row['run_code']}",
                    "progress": f"{done_cases}/{total_cases}",
                    "eta": f"{eta} 秒" if eta is not None else None,
                })
            data = {
                "summary": {
                    "total_loops": total_loops,
                    "closed": int(aggregate["closed"] or 0),
                    "falsified": int(aggregate["falsified"] or 0),
                    "cumulative_gain_pp": round(float(aggregate["gain"] or 0), 4),
                },
                "items": items,
                "running_tasks": running_tasks,
                "total": total,
                "limit": limit,
                "offset": offset,
            }
        return success(data, meta=meta)

    # -- 通用序列化 -------------------------------------------------------

    @staticmethod
    def error_response(error: ApiError, meta: RequestMeta | None = None) -> Response:
        rid = meta.request_id if meta is not None else None
        return Response(
            envelope(
                error.data, code=error.code, message=error.message, request_id=rid,
            ),
            error.http_status,
        )


__all__ = ["ManagementService", "run_agent_diagnostics"]
