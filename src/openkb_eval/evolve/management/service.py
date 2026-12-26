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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from openkb_eval.agent_core.models import ProposalStatus, TriggerLevel
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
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
from openkb_eval.evolve.management.evidence_trace import (
    build_event_closeout_view,
    build_proposal_evidence_trace,
    is_report_store_local_run,
    query_evolution_archive,
    resolve_expected_verification_run,
)
from openkb_eval.evolve.management.reports import EvidenceReader, Reports
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision
from openkb_eval.evolve.proposal_store import ProposalPersistenceError, ProposalRecord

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
        idempotency_key TEXT,
        shared_run      TEXT,
        anchor_kind     TEXT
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

#: StageName → 五阶段序号（实时进度的 stage_observer 只拿得到 StageName）。
_STAGE_NUMBERS = {
    "PERCEIVING": 1, "PLANNING": 2, "ACTING": 3, "ATTRIBUTING": 4, "EVOLVING": 5,
}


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
    incident_db: Path | str | None = None,
    on_stage: Any | None = None,
    target_id: str | None = None,
    retrieval_config_path: Path | str | None = None,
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

    ``incident_db`` 可选：传给真实交接运行（``_run_handoff_live``）的执行期事件库
    路径，供宿主把诊断期 incident DB 放入 ``runtime/evidence`` 目录；默认 ``None``
    保持原有行为不变。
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
        else DEFAULT_PROJECT_ROOT / "data/wiki_e2e/agent.yaml"
    )
    # target 不写死在配置里：由 --target-id 注入（同一份通用配置可指向不同被测系统）。
    if target_id:
        settings = replace(settings, services=replace(settings.services, target=target_id))
    resolved_rules, default_window = _resolve_rules(rules_path, settings)
    ruleset = FileRuleRepository(resolved_rules, default_window=default_window).load_active()
    if ruleset.is_example:
        raise ConfigError("真实共享库 runner 需要非示例规则", error_code="SHARED_RULES_REQUIRED")
    # G3-1：正式入口复用 binding 的 retrieval_config_path 构建能力目录，提取真实状态 +
    # 固定评测 K（与 B 执行器同源），传给归因阶段。能力不支持/读取失败均降级为 None。
    from openkb_eval.evolve.target_capability import (
        attribution_state_from_catalog, build_target_capability_catalog,
    )
    try:
        _binding = {
            "target_id": target_id or settings.services.target,
            "retrieval_config_path": (
                str(retrieval_config_path) if retrieval_config_path else None
            ),
        }
        _catalog = build_target_capability_catalog(settings=settings, binding=_binding)
        _target_state, _evaluation_k, _state_meta = attribution_state_from_catalog(_catalog)
    except Exception:  # noqa: BLE001 - 能力/状态不可读不阻塞诊断
        _target_state, _evaluation_k, _state_meta = None, None, None
    shared = (
        Path(shared_path)
        if shared_path is not None
        else DEFAULT_PROJECT_ROOT / "data/wiki_e2e/shared_v13.sqlite3"
    )
    batch = load_shared_batch(shared, shared_run, ruleset)
    replay_input = batch.perception_input
    if replay_input.target_id == "fastgpt":
        from openkb_eval.evolve.fastgpt_comparability import assess_fastgpt_run

        comp = assess_fastgpt_run(shared, shared_run, root=DEFAULT_PROJECT_ROOT)
        if not comp.formal_scoring_eligible:
            raise ConfigError(
                "FastGPT 输入不满足正式可比性（" + comp.classification + "）："
                + "；".join(comp.reasons[:4]),
                error_code="FASTGPT_INPUT_NOT_COMPARABLE",
            )

    runtime = HandoffEvolutionRuntime(connection, Path(evidence_dir))
    return _run_handoff_live(
        runtime,
        run_id=run_code,
        rules_path=Path(resolved_rules),
        llm_call_limit=llm_call_limit,
        trigger_level=TriggerLevel(level),
        settings=settings,
        replay_input=replay_input,
        incident_db=incident_db,
        input_source="shared",
        max_rounds=max_rounds,
        on_stage=on_stage,
        target_state=_target_state,
        evaluation_k=_evaluation_k,
        state_meta=_state_meta,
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
        settings_path: Path | str | None = None,
        target_id: str | None = None,
    ) -> None:
        _preflight_proposal_db(database, proposal_db)
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or _utcnow
        self._time_clock = time_clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._runner = runner or run_agent_diagnostics
        self._async_diagnostics = async_diagnostics
        self._settings_path = settings_path
        self._target_id = target_id
        self._evidence_dir = (
            Path(evidence_dir)
            if evidence_dir is not None
            else self.database.with_name(self.database.name + ".evidence")
        )
        self._lock = threading.RLock()
        # 运行期实时进度（同进程后台线程写、API 线程读）：handoff 整轮一个事务，运行期
        # evolution_loop 对其它连接不可见，这里用内存字典兜「五阶段实时进度」。
        self._live_progress: dict[str, dict[str, Any]] = {}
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
        # Forward-compatible migration for databases created before the
        # anchor/evidence chain columns were persisted.  Additive only.
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(management_run_meta)")
        }
        for name in ("shared_run", "anchor_kind"):
            if name not in columns:
                self._connection.execute(
                    f"ALTER TABLE management_run_meta ADD COLUMN {name} TEXT"
                )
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
                "SELECT r.* FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.id = ? AND (m.run_id IS NULL OR m.deleted_at IS NULL)",
                (int(text),),
            ).fetchone()
        if row is None:
            row = self._connection.execute(
                "SELECT r.* FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.run_code = ? AND (m.run_id IS NULL OR m.deleted_at IS NULL)",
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
            "shared_run": self._run_anchor_meta(run_id)[0],
            "anchor_kind": self._run_anchor_meta(run_id)[1],
        }

    def _run_anchor_meta(self, run_id: int) -> tuple[str | None, str | None]:
        try:
            row = self._connection.execute(
                "SELECT shared_run, anchor_kind FROM management_run_meta WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        except sqlite3.Error:
            return (None, None)
        if row is None:
            return (None, None)
        return (row["shared_run"], row["anchor_kind"])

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
        shared_run = body.get("shared_run")
        if shared_run is not None and (not isinstance(shared_run, str) or not shared_run.strip()):
            raise ApiError(1002, "shared_run 必须是非空字符串")
        shared_run = shared_run.strip() if isinstance(shared_run, str) and shared_run.strip() else None
        with self._lock:
            if self._live_progress:
                raise ApiError(2021, "已有评测正在运行，请等它结束后再发起")
            with self._write_transaction():
                adapter = self._resolve_adapter(body.get("adapter_id"))
                datasets = self._resolve_datasets(body.get("dataset_ids"))
                if adapter["status"] != "active" or adapter["negotiation_status"] != "done":
                    raise ApiError(2011, "所选适配器尚未完成能力协商，暂不可新增评测")
                anchor_kind: str | None = None
                formal_binding = getattr(self._runner, "binding", None)
                if isinstance(formal_binding, Mapping) and formal_binding.get("shared_path"):
                    from openkb_eval.evolve.anchor_qualification import assess_formal_anchor

                    requested_anchor = shared_run or str(formal_binding.get("shared_run") or "").strip()
                    if not requested_anchor:
                        raise ApiError(1002, "正式模式必须提供共享库锚点批次")
                    assessment = assess_formal_anchor(
                        str(formal_binding["shared_path"]), requested_anchor,
                        target_id=str(formal_binding.get("target_id") or ""),
                        adapter_code=str(formal_binding.get("adapter_id") or "") or None,
                        rules_path=formal_binding.get("rules_path"),
                    )
                    if not assessment.eligible:
                        raise ApiError(
                            2021,
                            "所选批次不具备正式执行资格（"
                            + "；".join(assessment.reasons[:3])
                            + "）；构造/演示批次只允许在独立演示环境使用",
                            data={
                                "shared_run": requested_anchor,
                                "anchor_kind": assessment.kind,
                                "anchor_reasons": assessment.reasons[:12],
                            },
                        )
                    if str(formal_binding.get("target_id") or "") == "fastgpt":
                        from openkb_eval.agent_core.agent_settings import DEFAULT_PROJECT_ROOT
                        from openkb_eval.evolve.fastgpt_comparability import assess_fastgpt_run

                        comp = assess_fastgpt_run(
                            formal_binding["shared_path"], requested_anchor,
                            root=DEFAULT_PROJECT_ROOT,
                        )
                        if not comp.formal_scoring_eligible:
                            raise ApiError(
                                2021,
                                "所选 FastGPT 批次不满足正式可比性（" + comp.classification + "）："
                                + "；".join(comp.reasons[:3]),
                                data={
                                    "shared_run": requested_anchor,
                                    "classification": comp.classification,
                                    "reasons": comp.reasons[:12],
                                },
                            )
                    if adapter["adapter_code"] != str(formal_binding.get("adapter_id") or ""):
                        raise ApiError(
                            1002,
                            "所选适配器与正式运行绑定不一致，不能跨目标发起正式评测",
                        )
                    selected_codes = {str(item["dataset_code"]) for item in datasets}
                    if selected_codes != set(assessment.datasets):
                        raise ApiError(
                            1002,
                            "所选数据集范围与锚点批次不一致：所选 "
                            + ",".join(sorted(selected_codes))
                            + "；锚点 " + ",".join(assessment.datasets),
                        )
                    shared_run = requested_anchor
                    anchor_kind = assessment.kind
                now = self._now()
                now_iso = now.isoformat()
                now_ts = self._time_clock()
                existing = self._find_idempotent(
                    meta, int(adapter["id"]), level, now_ts, shared_run=shared_run,
                )
                if existing is not None:
                    data = {
                        "run_id": existing["run_code"],
                        "status": existing["status"],
                        "scoped_metrics": int(existing["metric_total"]),
                        "scoped_datasets": len(self._run_datasets(int(existing["id"]))),
                        "shared_run": self._run_anchor_meta(int(existing["id"]))[0] or shared_run,
                        "anchor_kind": self._run_anchor_meta(int(existing["id"]))[1] or anchor_kind,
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
                    "INSERT INTO management_run_meta(run_id, created_ts, request_id, idempotency_key, "
                    "shared_run, anchor_kind) VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, now_ts, meta.request_id, meta.idempotency_key,
                     shared_run, anchor_kind),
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
                # 先同步登记内存实时进度，再起后台线程：保证并发守卫（409）在后台
                # 线程拿到 DB 写锁（handoff 整轮 BEGIN IMMEDIATE）之前就已生效，
                # 避免第二个 POST /runs 撞上 database locked 而返回 500。
                self._live_progress[run_code] = {"stages": {}}
                if self._async_diagnostics:
                    threading.Thread(
                        target=self._run_diagnostics_background,
                        args=(run_id, run_code, int(adapter["id"]), level, shared_run),
                        daemon=True,
                        name=f"diag-{run_code}",
                    ).start()
                else:
                    self._execute_diagnostics(
                        run_id, run_code, int(adapter["id"]), level, shared_run=shared_run,
                    )
            row = self._find_run(run_code)
            data = {
                "run_id": run_code,
                "status": row["status"],
                "scoped_metrics": int(row["metric_total"]),
                "scoped_datasets": len(datasets),
                "shared_run": shared_run,
                "anchor_kind": anchor_kind,
            }
            return success(data, message="已受理", meta=meta, http_status=202)

    def _find_idempotent(
        self, meta: RequestMeta, adapter_id: int, level: str, now_ts: float,
        *, shared_run: str | None = None,
    ) -> sqlite3.Row | None:
        if meta.idempotency_key:
            row = self._connection.execute(
                "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE m.idempotency_key = ? AND m.deleted_at IS NULL "
                "ORDER BY r.id DESC LIMIT 1",
                (meta.idempotency_key,),
            ).fetchone()
            if row is not None:
                stored_anchor = self._run_anchor_meta(int(row["id"]))[0]
                if (stored_anchor or "") != (shared_run or ""):
                    raise ApiError(
                        1042, "同一幂等键已用于其它锚点批次，不能改绑到新的批次",
                    )
                return row
        row = self._connection.execute(
            "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
            "WHERE r.adapter_id = ? AND r.level = ? AND m.deleted_at IS NULL "
            "AND IFNULL(m.shared_run, '') = ? "
            "AND m.created_ts >= ? ORDER BY r.id DESC LIMIT 1",
            (adapter_id, level, shared_run or "", now_ts - 60.0),
        ).fetchone()
        return row

    def _default_call_limit(self, level: str) -> int:
        from openkb_eval.agent_core.agent_settings import DEFAULT_CALL_LIMIT_BY_LEVEL

        return int(DEFAULT_CALL_LIMIT_BY_LEVEL.get(level, 40))

    def _run_diagnostics_background(
        self, run_id: int, run_code: str, adapter_id: int, level: str,
        shared_run: str | None = None,
    ) -> None:
        """后台线程执行 T2/T3 诊断（POST /runs 立即返回 202 queued）。

        用独立 SQLite 连接跑（management DB 是 WAL，读请求不被写事务阻塞），
        **不持** ``self._lock``——否则轮询 ``GET /runs/{id}`` 会等锁到诊断结束。
        异常不外泄到 HTTP 层：``_execute_diagnostics`` 内部已把失败落成明确终态。
        """
        bg: sqlite3.Connection | None = None
        try:
            bg = sqlite3.connect(str(self.database), check_same_thread=False)
            bg.row_factory = sqlite3.Row
            bg.execute("PRAGMA foreign_keys = ON")
            bg.execute("PRAGMA busy_timeout = 30000")
            self._execute_diagnostics(
                run_id, run_code, adapter_id, level, conn=bg, shared_run=shared_run,
            )
        finally:
            if bg is not None:
                bg.close()
            # A thread that dies before entering `_execute_diagnostics` must
            # still release the concurrency slot claimed by `create_run`.
            with self._lock:
                self._live_progress.pop(run_code, None)

    def _execute_diagnostics(
        self, run_id: int, run_code: str, adapter_id: int, level: str,
        *, conn: sqlite3.Connection | None = None, shared_run: str | None = None,
    ) -> None:
        """Run one diagnostics job and always release its live-progress slot.

        The slot is claimed synchronously in ``create_run`` before the worker
        thread starts.  Any failure (runner error, DB error, thread death) must
        release it; otherwise every later POST /runs would be blocked with the
        concurrency guard.  A still-active row is marked failed with a concrete
        error before re-raising.
        """
        db = conn if conn is not None else self._connection
        try:
            self._execute_diagnostics_body(
                run_id, run_code, adapter_id, level, conn=conn, shared_run=shared_run,
            )
        except BaseException as exc:  # noqa: BLE001 - preserve the original failure
            now_iso = self._now_iso()
            try:
                db.execute(
                    "UPDATE run SET status = 'failed', progress = 1.0, error_message = ?, "
                    "finished_at = ? WHERE id = ? AND status IN ('queued', 'running')",
                    (f"诊断执行异常：{type(exc).__name__}: {str(exc)[:300]}", now_iso, run_id),
                )
                db.commit()
            except Exception:  # noqa: BLE001 - never mask the original failure
                pass
            raise
        finally:
            with self._lock:
                self._live_progress.pop(run_code, None)

    def _execute_diagnostics_body(
        self, run_id: int, run_code: str, adapter_id: int, level: str,
        *, conn: sqlite3.Connection | None = None, shared_run: str | None = None,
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
            def _on_stage(stage_name: Any, round_no: int, phase: str = "start") -> None:
                """五阶段实时进度（内存）：开始/结束各回调一次，记录逐阶段耗时。

                ``phase="start"`` 由 loop.py 的 ``stage_observer``（每阶段开始前）触发；
                ``phase="end"`` 由 handoff 的 ``_ObservedStage``（每阶段结束后）触发。
                """
                raw = str(getattr(stage_name, "value", stage_name))
                number = _STAGE_NUMBERS.get(raw)
                if number is None:
                    return
                now_ts = self._time_clock()
                now_iso = self._now_iso()
                with self._lock:
                    live = self._live_progress.get(run_code)
                    if live is None:
                        live = {"stages": {}}
                        self._live_progress[run_code] = live
                    if phase == "start":
                        live.update(stage=number, name=raw, round=int(round_no), updated_at=now_iso)
                        live["stages"].setdefault(str(number), {})["started_at"] = now_ts
                    else:
                        item = live["stages"].setdefault(str(number), {})
                        started = item.get("started_at", now_ts)
                        item["ended_at"] = now_ts
                        item["duration_ms"] = max(0, int((now_ts - started) * 1000))

            import inspect as _inspect
            runner_kwargs: dict[str, Any] = {}
            try:
                params = _inspect.signature(self._runner).parameters
                if "shared_run" in params and shared_run:
                    runner_kwargs["shared_run"] = shared_run
                if "on_stage" in params:
                    runner_kwargs["on_stage"] = _on_stage
                if "settings_path" in params and self._settings_path is not None:
                    runner_kwargs["settings_path"] = self._settings_path
                if "target_id" in params and self._target_id:
                    runner_kwargs["target_id"] = self._target_id
            except (TypeError, ValueError):
                pass
            result = self._runner(
                db,
                run_code=run_code,
                adapter_id=adapter_id,
                baseline_run_id=run_id,
                level=level,
                evidence_dir=self._evidence_dir,
                llm_call_limit=limit,
                **runner_kwargs,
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
        # Clear the in-memory progress before the terminal status becomes
        # visible in a committed transaction, so a poll can never observe
        # status=completed together with a stale live_stage.
        with self._lock:
            self._live_progress.pop(run_code, None)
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
            if self._table_exists("management_run_origin"):
                origin = self._connection.execute(
                    "SELECT batch_id, request_id, task_id, proposal_ref, cycle_id, "
                    "purpose, source_report_store, synced_at, extra_json "
                    "FROM management_run_origin WHERE run_id = ?",
                    (int(row["id"]),),
                ).fetchone()
                if origin is not None:
                    item = dict(origin)
                    try:
                        item["extra"] = json.loads(item.pop("extra_json") or "{}")
                    except (TypeError, ValueError):
                        item["extra"] = {}
                    data["origin"] = item
            if self._table_exists("management_run_meta"):
                run_meta = self._connection.execute(
                    "SELECT request_id, idempotency_key, shared_run, anchor_kind "
                    "FROM management_run_meta WHERE run_id = ?",
                    (int(row["id"]),),
                ).fetchone()
                if run_meta is not None:
                    data["run_meta"] = dict(run_meta)
            live = None
            if str(row["status"]) not in _TERMINAL_RUN_STATUS:
                live = self._live_progress.get(str(row["run_code"]))
            data["live_stage"] = dict(live) if live else None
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
            "created_at": row["created_at"],
            "value": row["metric_value"],
            "breach": {"value": row["breach_value"], "desc": row["breach_desc"]},
            "duration": row["duration_desc"],
            "related_change": row["related_change"],
            "level": row["level"],
            "status": row["status"],
            "attribution_class": row["attribution_class"],
            "run_id": row["run_id"],
            "verification_run_id": row["verification_run_id"],
            "closed_at": row["closed_at"],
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
            manual_run_ids = sorted({int(row["run_id"]) for row in rows if row["run_id"] is not None})
            run_codes: dict[int, str] = {}
            if manual_run_ids:
                placeholders = ",".join("?" for _ in manual_run_ids)
                run_codes = {
                    int(r["id"]): str(r["run_code"])
                    for r in self._connection.execute(
                        f"SELECT id, run_code FROM run WHERE id IN ({placeholders})",
                        manual_run_ids,
                    ).fetchall()
                }
            for item, row in zip(items, rows):
                item["run_code"] = run_codes.get(int(row["run_id"])) if row["run_id"] is not None else None
        return success(page(items, total=total, limit=limit, offset=offset), meta=meta)

    def _table_exists(self, name: str) -> bool:
        return self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone() is not None

    def _formal_store_wired(self) -> FormalProposalStore | None:
        """Return the same-database FormalProposalStore explicitly wired by the host.

        ``FormalManagementService`` (formal_server / serve_agent) wires this store on
        the management connection.  A plain legacy ``ManagementService`` without it
        keeps the old A-side closeout behavior (only an externally supplied
        ``verification_run_id``), so old console-only databases/tests are not
        silently treated as formal governance data.
        """
        store = getattr(self, "_formal_store", None)
        if store is None or getattr(store, "connection", None) is not self._connection:
            return None
        return store

    def _same_db_formal_reader(self) -> FormalProposalStore | None:
        """Read-only view helper: use the same-db formal store if its tables exist."""
        store = self._formal_store_wired()
        if store is not None:
            return store
        if not (self._table_exists("handoff_proposal_queue")
                and self._table_exists("handoff_proposal_draft")):
            return None
        try:
            return FormalProposalStore(self._connection, payload_root=self._evidence_dir)
        except sqlite3.Error:
            return None

    def _event_loop_ids(self, row: sqlite3.Row) -> list[int]:
        return [
            int(item[0]) for item in self._connection.execute(
                "SELECT id FROM evolution_loop WHERE event_id = ? ORDER BY id",
                (int(row["id"]),),
            ).fetchall()
        ]

    def _formal_change_rows(self, row: sqlite3.Row) -> list[sqlite3.Row]:
        """change_request rows queued in the same-db formal store for this event."""
        loop_ids = self._event_loop_ids(row)
        if not loop_ids or not self._table_exists("handoff_proposal_queue"):
            return []
        marks = ",".join("?" for _ in loop_ids)
        return self._connection.execute(
            "SELECT c.id, c.chg_code, c.loop_id, c.status, c.rollback_status, c.title, "
            "COALESCE(c.loop_id, d.loop_id) AS resolved_loop_id "
            "FROM change_request c JOIN handoff_proposal_queue q ON q.proposal_id = c.id "
            "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
            f"WHERE c.loop_id IN ({marks}) OR d.loop_id IN ({marks}) ORDER BY c.id",
            (*loop_ids, *loop_ids),
        ).fetchall()

    def _rollback_recovery_entries(
        self, *, event_id: int | None = None, limit: int | None = None, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Same-db rollback-recovery archive projection (never labelled gain)."""
        if not self._table_exists("rollback_recovery_archive"):
            return [], 0
        can_join = all(self._table_exists(name) for name in (
            "handoff_proposal_queue", "handoff_proposal_draft",
            "change_request", "evolution_loop",
        ))
        if can_join:
            base = (
                "FROM rollback_recovery_archive rr "
                "LEFT JOIN handoff_proposal_queue q ON q.proposal_ref = rr.proposal_ref "
                "LEFT JOIN change_request c ON c.id = q.proposal_id "
                "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
                "LEFT JOIN evolution_loop l ON l.id = COALESCE(c.loop_id, d.loop_id) "
                "LEFT JOIN event e ON e.id = l.event_id "
            )
            select = (
                "SELECT rr.archive_ref, rr.proposal_ref, rr.cycle_id, rr.rollback_ref, "
                "rr.source_run_id, rr.task_id, rr.batch_json, rr.verdict, rr.archived_at, "
                "COALESCE(c.loop_id, d.loop_id) AS loop_id, l.loop_code, l.event_id, "
                "e.event_code, e.target_id AS event_target_id "
            )
            where = "WHERE l.event_id = ? " if event_id is not None else ""
        else:
            base = "FROM rollback_recovery_archive rr "
            select = (
                "SELECT rr.archive_ref, rr.proposal_ref, rr.cycle_id, rr.rollback_ref, "
                "rr.source_run_id, rr.task_id, rr.batch_json, rr.verdict, rr.archived_at, "
                "NULL AS loop_id, NULL AS loop_code, NULL AS event_id, "
                "NULL AS event_code, NULL AS event_target_id "
            )
            where = ""
        params: list[Any] = [event_id] if (event_id is not None and can_join) else []
        total = int(self._connection.execute(
            f"SELECT COUNT(*) {base} {where}", params,
        ).fetchone()[0])
        query = f"{select} {base} {where} ORDER BY rr.archived_at DESC, rr.archive_ref DESC"
        list_params = list(params)
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            list_params.extend([limit, offset])
        rows = self._connection.execute(query, list_params).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            batch = sqlite_json(row["batch_json"], {})
            if not isinstance(batch, dict):
                batch = {}
            loop_id = row["loop_id"]
            items.append({
                "record_type": "rollback_recovery_archive",
                "kind": "rollback_recovery_not_gain",
                "is_gain_confirmation": False,
                "source": "rollback_recovery_archive",
                "archive_ref": row["archive_ref"],
                "proposal_ref": row["proposal_ref"],
                "loop_id": f"#{loop_id}" if loop_id is not None else None,
                "loop_code": row["loop_code"],
                "event_id": int(row["event_id"]) if row["event_id"] is not None else None,
                "event_code": row["event_code"] if "event_code" in row.keys() else None,
                "target_id": row["event_target_id"] if "event_target_id" in row.keys() else None,
                "cycle_id": row["cycle_id"],
                "rollback_ref": row["rollback_ref"],
                "source_run_id": row["source_run_id"],
                "task_id": row["task_id"],
                "batch_id": batch.get("batch_id"),
                "batch": batch,
                "verdict": row["verdict"],
                "archived_at": row["archived_at"],
                "note": "撤销恢复验证归档，不等同收益确认（非 evolution_archive）",
            })
        return items, total

    def _formal_verification_entries(
        self, *, event_id: int | None = None, limit: int | None = None, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Same-db formal proposal verification/confirmation records.

        ``observation_batches`` only carries the locked gain-observation cycles
        (``observation-N``).  Rollback recovery observations live in their own
        ``recovery_batches`` list and never become a gain cycle's evidence or
        the final-cycle verification RUN.
        """
        store = self._same_db_formal_reader()
        if store is None or not self._table_exists("handoff_proposal_queue"):
            return [], 0
        base = (
            "FROM change_request c "
            "JOIN handoff_proposal_queue q ON q.proposal_id = c.id "
            "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
            "LEFT JOIN evolution_loop l ON l.id = COALESCE(c.loop_id, d.loop_id) "
            "LEFT JOIN event e ON e.id = l.event_id "
            "LEFT JOIN evolution_archive a ON a.proposal_id = c.id "
            "WHERE c.status IN ('CONFIRMED','EXPIRED') "
        )
        params: list[Any] = []
        if event_id is not None:
            base += "AND l.event_id = ? "
            params.append(event_id)
        total = int(self._connection.execute(
            f"SELECT COUNT(*) {base}", params,
        ).fetchone()[0])
        query = (
            "SELECT c.id, c.chg_code, c.loop_id, c.status, c.rollback_status, c.decided_at, "
            "COALESCE(c.loop_id, d.loop_id) AS resolved_loop_id, l.loop_code, l.event_id, "
            "e.event_code, e.target_id AS event_target_id, "
            "a.verdict AS archive_verdict, a.gain_value, a.gain_unit, "
            "a.closed_at AS archived_at, a.rollback_at "
            f"{base} ORDER BY COALESCE(a.closed_at, c.decided_at) DESC, c.id DESC"
        )
        list_params = list(params)
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            list_params.extend([limit, offset])
        rows = self._connection.execute(query, list_params).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            ref = str(row["chg_code"])
            observation_batches: list[dict[str, Any]] = []
            recovery_batches: list[dict[str, Any]] = []
            verdict_code: str | None = None
            archive_ref: str | None = None
            archive_reason: str | None = None
            expected_run: dict[str, Any] | None = None
            expected_error: str | None = "正式提案生命周期不可读，无法解析最终观察周期"
            record = None
            try:
                record = store.get(ref)
                if record is not None:
                    archive = store.get_archive(ref)
                    if archive is not None:
                        verdict_code = str(archive.verdict.resulting_status)
                        archive_ref = archive.archive_ref
                        archive_reason = (archive.verdict.detail or {}).get("reason")
                    for event in record.later_events:
                        detail = event.detail or {}
                        if (
                            event.event_type == "VERIFICATION"
                            and detail.get("phase") == "OBSERVATION"
                            and isinstance(detail.get("batch"), dict)
                            and not detail.get("issues")
                        ):
                            batch = detail["batch"]
                            cycle_id = str(detail.get("cycle_id") or "")
                            entry = {
                                "cycle_id": cycle_id,
                                "batch_id": batch.get("batch_id"),
                                "task_id": batch.get("task_id"),
                                "is_mock": batch.get("is_mock"),
                                "system_version": batch.get("system_version"),
                                "measured_at": batch.get("measured_at"),
                                "scope": batch.get("scope"),
                                "metrics": batch.get("metrics"),
                            }
                            if cycle_id.startswith("rollback:"):
                                recovery_batches.append(entry)
                            else:
                                observation_batches.append(entry)
            except (ProposalPersistenceError, ValueError, sqlite3.Error):
                record = None
            if record is not None:
                event_row = None
                try:
                    if row["event_id"] is not None:
                        event_row = self._connection.execute(
                            "SELECT * FROM event WHERE id = ?", (int(row["event_id"]),),
                        ).fetchone()
                except sqlite3.Error:
                    event_row = None
                expected = resolve_expected_verification_run(self, event_row, record)
                expected_run = expected if expected.get("run_id") is not None else None
                expected_error = str(expected["error"]) if expected.get("error") else None
            loop_id = row["resolved_loop_id"] if row["resolved_loop_id"] is not None else row["loop_id"]
            archive_verdict = row["archive_verdict"] or (
                "gain_confirmed" if verdict_code == "CONFIRMED"
                else "falsified" if verdict_code == "EXPIRED" else None
            )
            metric_ids: list[str] = []
            for batch in [*observation_batches, *recovery_batches]:
                for metric in batch.get("metrics") or []:
                    if isinstance(metric, dict) and metric.get("metric_id"):
                        code = str(metric["metric_id"])
                        if code not in metric_ids:
                            metric_ids.append(code)
            items.append({
                "record_type": "verification_record",
                "kind": "formal_verification",
                "is_gain_confirmation": bool(
                    str(row["status"]) == "CONFIRMED"
                    and archive_verdict == "gain_confirmed"
                    and str(row["rollback_status"]) == "NOT_REQUIRED"
                    and row["rollback_at"] is None
                ),
                "is_rolled_back": bool(
                    row["rollback_at"] is not None
                    or str(row["rollback_status"]) not in {"NOT_REQUIRED", ""}
                ),
                "source": "formal_proposal_store",
                "archive_ref": archive_ref or (
                    ref.replace("proposal:", "evolution-archive:", 1) if archive_verdict else None
                ),
                "archive_reason": archive_reason,
                "proposal_ref": ref,
                "change_request_id": int(row["id"]),
                "loop_id": f"#{loop_id}" if loop_id is not None else None,
                "loop_code": row["loop_code"],
                "event_id": int(row["event_id"]) if row["event_id"] is not None else None,
                "event_code": row["event_code"],
                "target_id": row["event_target_id"],
                "status": row["status"],
                "rollback_status": row["rollback_status"],
                "archive_verdict": archive_verdict,
                "verdict_code": archive_verdict,
                "archive_type": archive_verdict,
                "gain_pp": row["gain_value"],
                "gain_unit": row["gain_unit"],
                "closed_at": row["archived_at"] or row["decided_at"],
                "observation_batches": observation_batches,
                "recovery_batches": recovery_batches,
                "batch_ids": [
                    batch["batch_id"] for batch in observation_batches if batch.get("batch_id")
                ],
                "metric_ids": metric_ids,
                "expected_verification_run": expected_run,
                "expected_verification_run_error": expected_error,
                "final_verification_run_id": (
                    int(expected_run["run_id"])
                    if isinstance(expected_run, dict) and expected_run.get("run_id") else None
                ),
                "note": "同库正式提案验证/确认记录；恢复归档不等同收益确认",
            })
        return items, total

    def _missing_gain_archive_reason(
        self, row: sqlite3.Row, formal_rows: list[sqlite3.Row],
    ) -> str:
        recoveries, _ = self._rollback_recovery_entries(event_id=int(row["id"]))
        if recoveries:
            return (
                "缺少同库正式收益确认档案（evolution_archive）：仅有 rollback_recovery_archive "
                "回滚恢复归档，恢复验证不等同收益确认，不能关单"
            )
        statuses = sorted({str(item["status"]) for item in formal_rows})
        if "CONFIRMED" in statuses:
            return "正式提案已 CONFIRMED，但缺少同库 evolution_archive 收益确认档案，不能关单"
        if "EXPIRED" in statuses:
            return "正式收益结论为 EXPIRED（已证伪），不能按收益确认关单"
        if statuses:
            return (
                f"正式复测/收益确认尚未完成（提案状态：{', '.join(statuses)}），"
                "缺少 CONFIRMED 结论与 evolution_archive 档案，不能关单"
            )
        return "缺少同库正式提案及收益确认档案（evolution_archive），不能关单"

    def _require_gain_confirmation(self, row: sqlite3.Row) -> None:
        """收益确认、观察周期与竞争提案均满足时才允许关单。

        Same-db ``FormalProposalStore`` 是正式治理的唯一权威：必须同时存在
        CONFIRMED 正式提案、``evolution_archive`` 收益档案、逐周期真实可比的
        OBSERVATION 批次与 NOT_REQUIRED 回滚状态。仅有回滚恢复归档或仅有
        ``verification_run_id`` 都不足以关单。旧式无 formal store 的管理库保留
        原管理库档案校验行为。
        """
        self._gain_confirmation_evidence(row)

    def _require_legacy_gain_confirmation(self, row: sqlite3.Row) -> None:
        """旧管理库（未装配同库 FormalProposalStore）的既有档案校验。"""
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

    def _gain_confirmation_evidence(
        self, row: sqlite3.Row,
    ) -> tuple[ProposalRecord, list[dict[str, Any]]] | None:
        """Resolve and validate the gain confirmation for closeout.

        Returns ``None`` for legacy console-only databases (no wired formal store),
        otherwise ``(formal record, verified observation batch snapshots)``.  Raises
        ``ApiError(2041)`` whenever the same-db formal evidence is absent/incomplete.
        """
        store = self._formal_store_wired()
        if store is None:
            # A database may already contain the same-db formal schema while a
            # caller constructed a bare ManagementService (for example an old
            # plugin, script or test host that was not updated to the formal
            # server).  If formal proposals for this event have already moved
            # beyond pending, or a formal archive exists, falling back to the
            # legacy rule would silently bypass the authoritative lifecycle.
            # A pending-only legacy run keeps the A-baseline compatibility path.
            formal_rows = self._formal_change_rows(row)
            formal_archive = self._connection.execute(
                "SELECT 1 FROM evolution_archive a "
                "JOIN handoff_proposal_queue q ON q.proposal_id = a.proposal_id LIMIT 1"
            ).fetchone() if self._table_exists("handoff_proposal_queue") else None
            if formal_archive is not None or any(
                str(item["status"]) != "pending" for item in formal_rows
            ):
                raise ApiError(
                    2041,
                    "检测到同库正式提案表，但当前服务未装配同库 FormalProposalStore；"
                    "拒绝按旧兼容路径关单，禁止绕过收益确认与恢复验证门禁"
                    f"（正式提案状态：{', '.join(sorted({str(item['status']) for item in formal_rows})) or '已有正式归档'}）",
                )
            self._require_legacy_gain_confirmation(row)
            return None
        loop_ids = self._event_loop_ids(row)
        if not loop_ids:
            raise ApiError(2041, "缺少正式收益确认：事件没有关联的进化循环")
        formal_rows = self._formal_change_rows(row)
        if not formal_rows:
            raise ApiError(2041, self._missing_gain_archive_reason(row, formal_rows))
        by_id = {int(item["id"]): item for item in formal_rows}
        marks = ",".join("?" for _ in loop_ids)
        archives = self._connection.execute(
            "SELECT a.proposal_id, a.loop_id, a.verdict, a.rollback_at, a.closed_at "
            "FROM evolution_archive a "
            f"WHERE a.loop_id IN ({marks}) ORDER BY a.id", tuple(loop_ids),
        ).fetchall()
        linked = [
            archive for archive in archives
            if archive["proposal_id"] is not None and int(archive["proposal_id"]) in by_id
        ]
        if not linked:
            raise ApiError(2041, self._missing_gain_archive_reason(row, formal_rows))
        # 分账口径：已回滚的旧收益档案不再充当关单依据（撤销重开后应关闭新提案的
        # 观察周期）；同一事件存在多个不同提案的未回滚 gain_confirmed 档案时无法
        # 唯一绑定到“本提案”，按多候选拒绝，而不是任取第一条。
        active_gain = [
            archive for archive in linked
            if str(archive["verdict"]) == "gain_confirmed" and archive["rollback_at"] is None
        ]
        active_proposals = {int(archive["proposal_id"]) for archive in active_gain}
        if len(active_proposals) > 1:
            raise ApiError(
                2041,
                "同一事件存在多个未回滚的 CONFIRMED 收益确认提案/档案，"
                "无法唯一绑定本提案的验证 RUN，拒绝关单",
            )
        archive = active_gain[0] if active_gain else linked[0]
        change = by_id[int(archive["proposal_id"])]
        code = str(change["chg_code"])
        if str(archive["verdict"]) != "gain_confirmed":
            raise ApiError(
                2041, f"收益未成立（evolution_archive.verdict={archive['verdict']}），不能关单",
            )
        if str(change["status"]) != "CONFIRMED" or str(change["rollback_status"]) != "NOT_REQUIRED":
            raise ApiError(2041, "收益尚未确认或变更仍需回滚")
        competing = self._connection.execute(
            "SELECT 1 FROM change_request c JOIN evolution_loop l ON l.id = c.loop_id "
            "WHERE l.event_id = ? AND c.chg_code != ? AND c.status NOT IN ('rejected','CONFIRMED') LIMIT 1",
            (int(row["id"]), code),
        ).fetchone()
        if competing is not None:
            raise ApiError(2041, "同一事件仍有其他待验证提案")
        try:
            record = store.get(code)
            formal = store.get_archive(code)
        except (ProposalPersistenceError, ValueError, sqlite3.Error) as exc:
            raise ApiError(2041, f"正式提案生命周期或收益档案不可核验：{exc}") from exc
        if record is None:
            raise ApiError(2041, "缺少可核验的提案生命周期")
        if formal is None:
            raise ApiError(2041, "正式提案缺少同库收益确认档案")
        if formal.verdict.resulting_status != ProposalStatus.CONFIRMED.value:
            raise ApiError(2041, "正式收益结论不是 CONFIRMED")
        if record.status is not ProposalStatus.CONFIRMED or record.rollback_status.value != "NOT_REQUIRED":
            raise ApiError(2041, "正式提案状态与收益确认不一致（需 CONFIRMED 且无需回滚）")
        batches = self._verify_observations(code, row)
        return record, batches

    @staticmethod
    def _assert_real_completed_batch(
        batch: Mapping[str, Any], plan: Any, cycle_id: str,
    ) -> None:
        batch_id = batch.get("batch_id")
        task_id = batch.get("task_id")
        if (
            not isinstance(batch_id, str) or not batch_id.strip()
            or not isinstance(task_id, str) or not task_id.strip()
        ):
            raise ApiError(2041, "复测批次缺少真实批次或任务编号")
        if batch_id == plan.baseline.batch_id:
            raise ApiError(2041, "复测批次复用了基线批次")
        if batch.get("is_mock") is not False:
            raise ApiError(2041, "复测批次不是真实正式批次（is_mock 必须为 false）")
        retest = batch.get("retest") or {}
        if not isinstance(retest, dict) or retest.get("cycle_id") != cycle_id:
            raise ApiError(2041, "复测批次未绑定锁定的观察周期")
        metrics = batch.get("metrics")
        if not isinstance(metrics, list) or not metrics:
            raise ApiError(2041, "复测批次缺少指标结果")
        by_metric = {
            str(item.get("metric_id")): item for item in metrics
            if isinstance(item, dict) and item.get("metric_id") is not None
        }
        for metric_id in plan.metric_ids:
            metric = by_metric.get(metric_id)
            if metric is None:
                raise ApiError(2041, f"复测批次缺少指标 {metric_id}")
            if str(metric.get("status") or "").upper() != "MEASURABLE":
                raise ApiError(2041, f"复测指标 {metric_id} 不可测")
            ref = metric.get("result_ref")
            if not isinstance(ref, str) or not ref.strip():
                raise ApiError(2041, f"复测指标 {metric_id} 缺少权威结果引用")
            if ref.lower().startswith(("mock://", "placeholder://")):
                raise ApiError(2041, f"复测指标 {metric_id} 使用占位结果引用")

    def _verify_observations(self, code: str, row: sqlite3.Row) -> list[dict[str, Any]]:
        """逐周期校验正式收益确认：周期、判定引用、真实批次与任务/适配器一致。"""
        from openkb_eval.evolve.proposal_verification import _cycles, _plan

        store = self._formal_store_wired()
        if store is None:
            raise ApiError(2041, "缺少同库正式提案生命周期，不能核验收益确认")
        try:
            record = store.get(code)
            archive = store.get_archive(code)
        except (ProposalPersistenceError, ValueError, sqlite3.Error) as exc:
            raise ApiError(2041, f"正式提案生命周期或收益档案不可核验：{exc}") from exc
        if record is None:
            raise ApiError(2041, "缺少可核验的提案生命周期")
        if archive is None:
            raise ApiError(2041, "正式提案缺少已归档的收益确认结论")
        if record.status is not ProposalStatus.CONFIRMED:
            raise ApiError(2041, "提案尚未形成 CONFIRMED 收益确认")
        if record.rollback_status.value != "NOT_REQUIRED":
            raise ApiError(2041, "收益确认后已进入回滚，恢复归档不等同收益确认")
        try:
            _, plan = _plan(record)
        except Exception as exc:  # noqa: BLE001 - 缺方案即不可关单
            raise ApiError(2041, "提案缺少锁定的验证方案") from exc
        if plan.gain_policy is None:
            raise ApiError(2041, "提案缺少锁定的收益判定策略")
        cycles = _cycles(record)
        required = plan.gain_policy.observation_periods
        observations = [
            event for event in record.later_events
            if event.event_type == "VERIFICATION" and event.detail
            and event.detail.get("phase") == "OBSERVATION"
        ]
        if len(cycles) != required:
            raise ApiError(2041, "观察周期未完整验证")
        verdict = archive.verdict
        if verdict.resulting_status != ProposalStatus.CONFIRMED.value:
            raise ApiError(2041, "正式收益结论不是 CONFIRMED")
        verdict_refs = {
            ref for ref in (verdict.detail or {}).get("observation_refs", [])
            if isinstance(ref, str)
        }
        if not verdict_refs:
            raise ApiError(2041, "收益判定缺少观察周期证据引用")
        target = plan.baseline.scope.target_id
        adapter = plan.baseline.scope.adapter_id
        local_adapter = self._adapter_code(row["adapter_id"]) if row["adapter_id"] else None
        if adapter and local_adapter and adapter != local_adapter:
            raise ApiError(2041, "复测批次与被测适配器不一致")
        batches: list[dict[str, Any]] = []
        selected_refs: set[str] = set()
        cycle_batches: dict[str, str] = {}
        cycle_tasks: dict[str, str] = {}
        for cycle in cycles:
            matched = [
                event for event in observations
                if (event.detail or {}).get("cycle_id") == cycle.cycle_id
                and not (event.detail or {}).get("issues")
            ]
            if not matched:
                raise ApiError(2041, f"观察周期 {cycle.cycle_id} 未完成或结果不可比")
            observed = matched[-1]
            selected_refs.add(observed.event_ref)
            detail = observed.detail or {}
            batch = detail.get("batch")
            if not isinstance(batch, dict) or not batch:
                raise ApiError(2041, "观察周期缺少真实复测批次")
            retest = batch.get("retest") or {}
            scope = batch.get("scope") or {}
            if (
                retest.get("cycle_id") != cycle.cycle_id
                or (scope.get("target_id"), scope.get("adapter_id")) != (target, adapter)
            ):
                raise ApiError(2041, "复测与基线或适配器不一致")
            # 本提案归属：观察批次的复测绑定必须指向当前 CONFIRMED 提案，不能
            # 借用其他提案/事件生成的复测批次来关本单（跨提案/跨单）。
            if retest.get("proposal_ref") != record.proposal_ref:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle.cycle_id} 的复测批次未绑定本提案，拒绝关单",
                )
            self._assert_real_completed_batch(batch, plan, cycle.cycle_id)
            batch_id = str(batch.get("batch_id") or "").strip()
            task_id = str(batch.get("task_id") or "").strip()
            if batch_id in cycle_batches:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle.cycle_id} 与 {cycle_batches[batch_id]} 复用了同一复测批次，"
                    "错周期/多候选，拒绝关单",
                )
            if task_id in cycle_tasks:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle.cycle_id} 与 {cycle_tasks[task_id]} 复用了同一复测任务，"
                    "错周期/多候选，拒绝关单",
                )
            cycle_batches[batch_id] = cycle.cycle_id
            cycle_tasks[task_id] = cycle.cycle_id
            batches.append(batch)
        if selected_refs != verdict_refs:
            raise ApiError(2041, "收益判定引用的观察证据与锁定周期不一致")
        return batches

    # -- 关单 RUN 绑定 ----------------------------------------------------
    #
    # 同库正式收益确认关单只接受能追溯到“本提案 + 锁定观察周期 + 批次 + task +
    # 验证 RUN”的绑定。权威关联刻意收窄为：
    #   1. report-store locator（batch 路径==batch_id、task==batch.task_id、run 唯一）
    #      的 run 参数 → 唯一 completed/同适配器/非原 RUN/未软删的管理 RUN；
    #   2. management_run_meta.request_id == "sync-report-store:<batch_id>"
    #      （agent_sync 的 report-store 投影契约）→ 唯一有效 RUN；
    #   3. run_code == batch_id 且 run_metric.caliber_json 带
    #      "openkb-eval->agent-shared-v1.3" 投影 schema（agent_shared_input 物化）。
    # 裸 run_code==batch_id、同适配器 completed、不同于原 RUN、已有回填的
    # verification_run_id 均不足以关单；无关联/歧义/多候选/错配/跨提案/错周期拒绝。

    _SYNC_RUN_REQUEST_PREFIX = "sync-report-store:"
    _REPORT_STORE_PROJECTION_SCHEMA = "openkb-eval->agent-shared-v1.3"

    @staticmethod
    def _int_or_none(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_report_store_ref(
        ref: Any,
    ) -> tuple[str, str, list[str], list[str]] | None:
        """解析 ``report-store://<batch_id>/<metric>?run=&task=`` 结果引用。

        返回 ``(batch_id, metric_code, run_values, task_values)``；重复参数保留为
        多个值，由调用方判断是否唯一/一致。非 report-store 引用返回 ``None``。
        """
        if not isinstance(ref, str) or not ref.strip():
            return None
        try:
            parsed = urlsplit(ref.strip())
        except ValueError:
            return None
        if parsed.scheme.lower() != "report-store" or not parsed.netloc:
            return None
        query = parse_qs(parsed.query, keep_blank_values=True)
        return (
            unquote(parsed.netloc),
            unquote(parsed.path.lstrip("/")),
            [str(value).strip() for value in query.get("run", [])],
            [str(value).strip() for value in query.get("task", [])],
        )

    @classmethod
    def _run_codes_for_batch(cls, batch: Mapping[str, Any]) -> list[str]:
        """只取 report-store locator 的 ``run`` 参数；不再把 batch_id 猜作 run_code。"""
        codes: list[str] = []
        for metric in batch.get("metrics") or []:
            ref = metric.get("result_ref") if isinstance(metric, dict) else None
            parsed = cls._parse_report_store_ref(ref)
            if parsed is None:
                continue
            for code in parsed[2]:
                if code and code not in codes:
                    codes.append(code)
        return codes

    def _run_rows_by_code(self, run_code: str) -> list[sqlite3.Row]:
        if self._table_exists("management_run_meta"):
            return self._connection.execute(
                "SELECT r.id, r.run_code, r.adapter_id, r.status, m.deleted_at "
                "FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id "
                "WHERE r.run_code = ? ORDER BY r.id",
                (run_code,),
            ).fetchall()
        return self._connection.execute(
            "SELECT r.id, r.run_code, r.adapter_id, r.status, NULL AS deleted_at "
            "FROM run r WHERE r.run_code = ? ORDER BY r.id",
            (run_code,),
        ).fetchall()

    def _require_bound_run(
        self, row: sqlite3.Row, run_row: sqlite3.Row, *, cycle_id: str, source: str,
    ) -> int:
        """校验候选 RUN 本身的有效性，返回其 id；不满足即拒绝。"""
        run_id = int(run_row["id"])
        adapter_id = self._int_or_none(row["adapter_id"])
        original_run_id = self._int_or_none(row["run_id"])
        if adapter_id is None or self._int_or_none(run_row["adapter_id"]) != adapter_id:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的验证 RUN（{source}）与被测适配器不一致，拒绝关单",
            )
        if run_row["deleted_at"] is not None:
            raise ApiError(
                2041, f"观察周期 {cycle_id} 的验证 RUN（{source}）已软删除，拒绝关单",
            )
        if str(run_row["status"]) != "completed":
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的验证 RUN（{source}）尚未完成"
                f"（status={run_row['status']}），拒绝关单",
            )
        if original_run_id is not None and run_id == original_run_id:
            raise ApiError(
                2041, f"观察周期 {cycle_id} 的验证 RUN（{source}）复用了原故障 RUN，拒绝关单",
            )
        return run_id

    def _run_is_report_store_projection(self, run_id: int) -> bool:
        """RUN 是否由 ``agent_shared_input._insert_run`` 从 report store 批次物化。"""
        if not self._table_exists("run_metric"):
            return False
        rows = self._connection.execute(
            "SELECT caliber_json FROM run_metric WHERE run_id = ? AND caliber_json IS NOT NULL",
            (int(run_id),),
        ).fetchall()
        for item in rows:
            caliber = sqlite_json(item["caliber_json"], {})
            if (
                isinstance(caliber, dict)
                and str(caliber.get("schema") or "") == self._REPORT_STORE_PROJECTION_SCHEMA
            ):
                return True
        return False

    def _sync_meta_run_id(
        self, row: sqlite3.Row, *, cycle_id: str, batch_id: str,
    ) -> tuple[int, str] | None:
        """等价映射①：management_run_meta.request_id 一一绑定本批次（agent_sync）。"""
        if not self._table_exists("management_run_meta"):
            return None
        # Focused closeout-binding tests supply a service shell without a
        # SQLite connection; absence of the sync metadata must fall through to
        # the normal strict checks rather than raising AttributeError.
        conn = getattr(self, "_connection", None)
        if conn is None:
            return None
        request_id = f"{self._SYNC_RUN_REQUEST_PREFIX}{batch_id}"
        rows = conn.execute(
            "SELECT r.id, r.run_code, r.adapter_id, r.status, m.deleted_at "
            "FROM run r JOIN management_run_meta m ON m.run_id = r.id "
            "WHERE m.request_id = ? ORDER BY r.id",
            (request_id,),
        ).fetchall()
        if not rows:
            return None
        live = [item for item in rows if item["deleted_at"] is None]
        if not live:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的 report-store 同步 RUN 关联已软删除，拒绝关单",
            )
        if len(live) > 1:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的 report-store 同步关联命中多个候选 RUN，"
                "存在多候选，拒绝关单",
            )
        run_row = live[0]
        run_code = str(run_row["run_code"])
        # agent_sync 投影契约：run_code == batch_id 且 request_id == sync-report-store:<batch_id>。
        # 仅凭可被请求头写入的 request_id 不足以让任意编号的 RUN 冒名顶替本批次。
        if run_code != batch_id:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的同步关联 RUN 编号与观察批次不一致，拒绝关单",
            )
        run_id = self._require_bound_run(
            row, run_row, cycle_id=cycle_id, source="report-store 同步关联",
        )
        return run_id, run_code

    def _bind_observation_batch(
        self, row: sqlite3.Row, batch: Mapping[str, Any], *, cycle_id: str,
    ) -> dict[str, Any]:
        """为单个锁定观察批次解析唯一验证 RUN；任何歧义/错配/无关联都拒绝。"""
        batch_id = str(batch.get("batch_id") or "").strip()
        task_id = str(batch.get("task_id") or "").strip()
        if not batch_id or not task_id:
            raise ApiError(
                2041, f"观察周期 {cycle_id} 的复测批次缺少批次或任务编号，拒绝关单",
            )
        locator_runs: list[str] = []
        for metric in batch.get("metrics") or []:
            if not isinstance(metric, dict):
                continue
            ref = metric.get("result_ref")
            if not isinstance(ref, str) or not ref.strip():
                continue
            try:
                scheme = urlsplit(ref.strip()).scheme.lower()
            except ValueError as exc:
                raise ApiError(
                    2041, f"观察周期 {cycle_id} 的复测结果引用无法解析，拒绝关单",
                ) from exc
            if scheme != "report-store":
                continue
            parsed = self._parse_report_store_ref(ref)
            if parsed is None:
                raise ApiError(
                    2041, f"观察周期 {cycle_id} 的复测结果引用无法解析，拒绝关单",
                )
            ref_batch, ref_metric, run_values, task_values = parsed
            if ref_batch != batch_id:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的复测结果引用批次与观察批次不一致，拒绝关单",
                )
            metric_id = str(metric.get("metric_id") or "").strip()
            if metric_id and ref_metric and ref_metric != metric_id:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的复测结果引用指标与指标结果不一致，拒绝关单",
                )
            if len(task_values) != 1 or task_values[0] != task_id:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的复测结果引用 task 与观察批次不一致，拒绝关单",
                )
            if len(run_values) != 1 or not run_values[0]:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的复测结果引用缺少唯一 run 参数，拒绝关单",
                )
            if run_values[0] not in locator_runs:
                locator_runs.append(run_values[0])
        if len(locator_runs) > 1:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的复测结果引用指向多个 RUN"
                f"（{', '.join(locator_runs)}），存在多候选，拒绝关单",
            )
        locator_run = locator_runs[0] if locator_runs else None

        locator_is_local = is_report_store_local_run(locator_run)

        # batch_id 作为 run_code 只用于核验/冲突检测或带权威关联的等价映射；不再
        # 无条件把 batch_id 猜成 RUN。若它与直接映射指向不同 RUN，按多候选拒绝。
        if locator_run is not None and locator_run == batch_id:
            batch_rows = self._run_rows_by_code(locator_run)
            locator_rows = batch_rows
        else:
            batch_rows = self._run_rows_by_code(batch_id)
            locator_rows = (
                self._run_rows_by_code(locator_run) if locator_run is not None else []
            )
        if len(batch_rows) > 1:
            raise ApiError(
                2041,
                f"观察周期 {cycle_id} 的观察批次号 {batch_id} 命中多个候选 RUN，"
                "存在多候选，拒绝关单",
            )

        # 权威 batch→RUN 关联优先于 report-store 局部 RUN 字符串：
        #   ① management_run_meta.request_id == sync-report-store:<batch_id>
        #   ② agent_shared_input 物化的 report-store 投影（run_code==batch_id + caliber schema）。
        # report-store_runner 的 result_ref.run 是独立报告库的局部 run_id，来源库可合法
        # 同名（真实两周期运行中观察一、观察二与恢复复测均为 RUN-20261222-0001），
        # 管理库也可能存在同名的历史 RUN（原故障 RUN）；所以局部 RUN 只能用于
        # 无权威关联时的兼容直接映射，且不能覆盖/冲突于权威 batch→RUN 关联。
        sync_binding = self._sync_meta_run_id(
            row, cycle_id=cycle_id, batch_id=batch_id,
        )
        batch_run_id: int | None = None
        batch_run_error: ApiError | None = None
        if batch_rows:
            try:
                batch_run_id = self._require_bound_run(
                    row, batch_rows[0], cycle_id=cycle_id, source="观察批次号",
                )
            except ApiError as exc:
                batch_run_error = exc

        authoritative: dict[str, Any] | None = None
        if sync_binding is not None:
            sync_id, sync_code = sync_binding
            if batch_run_id is not None and sync_id != batch_run_id:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的同步关联 RUN 与观察批次号 RUN 不一致，"
                    "存在多候选，拒绝关单",
                )
            authoritative = {
                "run_id": sync_id, "run_code": sync_code,
                "source": "management_run_meta.request_id",
            }
        elif batch_run_id is not None and self._run_is_report_store_projection(batch_run_id):
            authoritative = {
                "run_id": batch_run_id, "run_code": batch_id,
                "source": "report_store_projection",
            }

        # 直接映射：result_ref 的 run 参数 → 唯一有效管理 RUN。
        direct_id: int | None = None
        collision_ignored = False
        if locator_run is not None:
            original_run_id = self._int_or_none(row["run_id"])
            if len(locator_rows) > 1:
                if authoritative is not None and locator_is_local:
                    collision_ignored = True
                else:
                    raise ApiError(
                        2041,
                        f"观察周期 {cycle_id} 的结果引用 RUN {locator_run} 命中多个候选 RUN，"
                        "存在多候选，拒绝关单",
                    )
            elif locator_rows:
                loc_row = locator_rows[0]
                is_original = (
                    original_run_id is not None and int(loc_row["id"]) == original_run_id
                )
                try:
                    candidate = self._require_bound_run(
                        row, loc_row, cycle_id=cycle_id, source="结果引用 run",
                    )
                except ApiError:
                    if authoritative is not None and locator_is_local and not is_original:
                        collision_ignored = True
                    else:
                        raise
                else:
                    if authoritative is not None and candidate != int(authoritative["run_id"]):
                        if locator_is_local:
                            collision_ignored = True
                        else:
                            raise ApiError(
                                2041,
                                f"观察周期 {cycle_id} 的结果引用 RUN 与观察批次号指向不同候选 RUN，"
                                "存在多候选/错配，拒绝关单",
                            )
                    else:
                        direct_id = candidate
            if direct_id is not None and batch_run_id is not None and direct_id != batch_run_id:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的结果引用 RUN 与观察批次号指向不同候选 RUN，"
                    "存在多候选/错配，拒绝关单",
                )

        if authoritative is not None:
            return {
                "run_id": int(authoritative["run_id"]),
                "run_code": str(authoritative["run_code"]),
                "locator_run": locator_run,
                "source": authoritative["source"],
                "cycle_id": cycle_id,
                "batch_id": batch_id,
                "task_id": task_id,
                "collision_ignored": collision_ignored,
            }
        if direct_id is not None:
            if locator_is_local:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 的结果引用 RUN {locator_run} 是来源报告库局部 RUN 标识，"
                    "不能单独绑定管理 RUN；缺少权威 batch→RUN 关联，拒绝关单",
                )
            return {
                "run_id": direct_id,
                "run_code": str(locator_run),
                "locator_run": locator_run,
                "source": "result_ref.run",
                "cycle_id": cycle_id,
                "batch_id": batch_id,
                "task_id": task_id,
                "collision_ignored": False,
            }
        if batch_run_error is not None:
            raise batch_run_error
        raise ApiError(
            2041,
            f"观察周期 {cycle_id} 的复测批次未映射到可核验的唯一验证 RUN"
            f"（batch_id: {batch_id}；结果引用 run: {locator_run or '无'}），"
            "无权威 batch/task→RUN 关联，拒绝关单",
        )

    def _authoritative_run_ids_for_batch(self, batch_id: str) -> set[int]:
        """Authoritative management RUN ids for a batch (no local RUN guessing).

        Used only by the cross-proposal reuse check so that two proposals whose
        independent report stores happen to share a local ``RUN-...`` id are not
        falsely treated as reusing the same management RUN.
        """
        ids: set[int] = set()
        if not batch_id:
            return ids
        if self._table_exists("management_run_meta"):
            request_id = f"{self._SYNC_RUN_REQUEST_PREFIX}{batch_id}"
            rows = self._connection.execute(
                "SELECT r.id, r.run_code, m.deleted_at FROM run r "
                "JOIN management_run_meta m ON m.run_id = r.id WHERE m.request_id = ?",
                (request_id,),
            ).fetchall()
            for row in rows:
                if row["deleted_at"] is None and str(row["run_code"]) == batch_id:
                    ids.add(int(row["id"]))
        if ids:
            return ids
        rows = self._run_rows_by_code(batch_id)
        if (
            len(rows) == 1
            and rows[0]["deleted_at"] is None
            and self._run_is_report_store_projection(int(rows[0]["id"]))
        ):
            ids.add(int(rows[0]["id"]))
        return ids

    def _ensure_runs_not_claimed_elsewhere(
        self, row: sqlite3.Row, bindings: list[dict[str, Any]], *,
        proposal_ref: str | None,
    ) -> None:
        """跨单/跨提案校验：同一验证 RUN 不得被其他事件或其他提案占用。

        Comparisons are on resolved management RUN ids and batch ids.  Raw
        report-store local RUN strings are never used here: independent report
        stores legitimately reuse the same ``RUN-YYYYMMDD-NNNN`` display name
        (the real two-cycle run used ``RUN-20261222-0001`` for both observation
        cycles and the recovery retest).
        """
        own_event_id = int(row["id"])
        for binding in bindings:
            run_id = int(binding["run_id"])
            other = self._connection.execute(
                "SELECT event_code FROM event WHERE id != ? "
                "AND (run_id = ? OR verification_run_id = ?) ORDER BY id LIMIT 1",
                (own_event_id, run_id, run_id),
            ).fetchone()
            if other is not None:
                raise ApiError(
                    2041,
                    f"观察周期 {binding['cycle_id']} 的验证 RUN 已绑定其他事件"
                    f"（{other['event_code']}），跨单，拒绝关单",
                )
        store = self._formal_store_wired()
        if store is None or proposal_ref is None:
            return
        our_run_ids = {int(item["run_id"]) for item in bindings}
        our_run_codes = {str(item["run_code"]) for item in bindings if item.get("run_code")}
        our_batch_ids = {str(item["batch_id"]) for item in bindings}
        try:
            records = store.list_all()
        except (ProposalPersistenceError, ValueError, sqlite3.Error) as exc:
            raise ApiError(2041, f"无法核验其他提案的复测 RUN 占用：{exc}") from exc
        for record in records:
            if record.proposal_ref == proposal_ref:
                continue
            for event in record.later_events:
                detail = event.detail or {}
                if (
                    event.event_type != "VERIFICATION"
                    or detail.get("phase") != "OBSERVATION"
                ):
                    continue
                batch = detail.get("batch")
                if not isinstance(batch, dict):
                    continue
                other_batch = str(batch.get("batch_id") or "").strip()
                if other_batch and other_batch in our_batch_ids:
                    raise ApiError(
                        2041, "复测批次已被其他提案的观察周期引用（跨提案），拒绝关单",
                    )
                if other_batch and (
                    self._authoritative_run_ids_for_batch(other_batch) & our_run_ids
                ):
                    raise ApiError(
                        2041, "验证 RUN 已被其他提案的观察周期引用（跨提案），拒绝关单",
                    )
                if any(
                    not is_report_store_local_run(code) and code in our_run_codes
                    for code in self._run_codes_for_batch(batch)
                ):
                    raise ApiError(
                        2041, "验证 RUN 已被其他提案的观察周期引用（跨提案），拒绝关单",
                    )

    def _verification_run_bindings(
        self, row: sqlite3.Row, batches: list[dict[str, Any]], *,
        proposal_ref: str | None = None,
    ) -> list[dict[str, Any]]:
        """逐锁定观察周期解析并校验唯一验证 RUN，返回按周期顺序的绑定。"""
        bindings: list[dict[str, Any]] = []
        seen_runs: dict[int, str] = {}
        for batch in batches:
            retest = batch.get("retest") or {}
            cycle_id = str(retest.get("cycle_id") or "")
            binding = self._bind_observation_batch(row, batch, cycle_id=cycle_id)
            run_id = int(binding["run_id"])
            if run_id in seen_runs:
                raise ApiError(
                    2041,
                    f"观察周期 {cycle_id} 与 {seen_runs[run_id]} 绑定同一验证 RUN，"
                    "错周期/多候选，拒绝关单",
                )
            seen_runs[run_id] = cycle_id
            bindings.append(binding)
        self._ensure_runs_not_claimed_elsewhere(row, bindings, proposal_ref=proposal_ref)
        return bindings

    def _verification_run_ids_for_batches(
        self, row: sqlite3.Row, batches: list[dict[str, Any]], *,
        proposal_ref: str | None = None,
    ) -> list[int]:
        return [
            int(binding["run_id"])
            for binding in self._verification_run_bindings(
                row, batches, proposal_ref=proposal_ref,
            )
        ]

    def _is_valid_verification_run(self, row: sqlite3.Row, verification_id: Any) -> bool:
        if verification_id is None:
            return False
        return self._connection.execute(
            "SELECT 1 FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id "
            "WHERE r.id = ? AND r.id IS NOT ? AND r.adapter_id = ? "
            "AND r.status = 'completed' AND (m.run_id IS NULL OR m.deleted_at IS NULL)",
            (verification_id, row["run_id"], row["adapter_id"]),
        ).fetchone() is not None

    def _adapter_code(self, adapter_id: int) -> str | None:
        found = self._connection.execute(
            "SELECT adapter_code FROM adapter WHERE id = ?", (adapter_id,),
        ).fetchone()
        return found[0] if found else None

    def _latest_verification_run(self, row: sqlite3.Row) -> int | None:
        """从同库正式收益确认的 OBSERVATION 批次解析最终周期的唯一复测 RUN。"""
        evidence = self._gain_confirmation_evidence(row)
        if evidence is None:
            return None
        _, batches = evidence
        bindings = self._verification_run_bindings(row, batches)
        return int(bindings[-1]["run_id"]) if bindings else None

    def _reopen_event(self, chg_code: str) -> None:
        """撤销受理后把关联事件恢复为观察中，清空旧复测与关闭时刻。

        仅按同一管理库的正式提案/变更单定位事件；旧独立提案库的 chg_code 不作为
        本库事件重开依据。本方法自身不提交，调用方必须处于写事务中（外层提交）。
        """
        row = None
        if self._table_exists("handoff_proposal_queue"):
            row = self._connection.execute(
                "SELECT COALESCE(c.loop_id, d.loop_id) AS loop_id FROM change_request c "
                "JOIN handoff_proposal_queue q ON q.proposal_id = c.id "
                "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
                "WHERE c.chg_code = ?", (chg_code,),
            ).fetchone()
        if row is None:
            row = self._connection.execute(
                "SELECT loop_id FROM change_request WHERE chg_code = ?", (chg_code,),
            ).fetchone()
        if row is None or row["loop_id"] is None:
            return
        loop = self._connection.execute(
            "SELECT event_id FROM evolution_loop WHERE id = ?", (int(row["loop_id"]),),
        ).fetchone()
        if loop is None or loop["event_id"] is None:
            return
        # 撤销后事件回到观察中并清空旧复测/关闭时刻；即使事件尚未关闭但已被
        # 宿主回填了旧 verification_run_id（例如错配回填后撤销），也必须清掉过期
        # 证据，避免旧 RUN 在后续关单重放中被继续沿用。
        self._connection.execute(
            "UPDATE event SET status = CASE WHEN status = 'closed' THEN 'analyzing' ELSE status END, "
            "verification_run_id = NULL, closed_at = NULL WHERE id = ?",
            (int(loop["event_id"]),),
        )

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
            if row["run_id"] is not None:
                run_row = self._connection.execute(
                    "SELECT run_code FROM run WHERE id = ?", (int(row["run_id"]),),
                ).fetchone()
                data["run_code"] = str(run_row["run_code"]) if run_row is not None else None
            else:
                data["run_code"] = None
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
            existing = row["verification_run_id"]
            if row["status"] == "closed":
                # 重复关单/关闭后重放保持幂等且绝不重绑证据；同库正式治理记录仍
                # 重新核验 RUN 绑定，归档/证据被改后不得再以旧 200 通过。
                if self._formal_store_wired() is not None and self._formal_change_rows(row):
                    evidence = self._gain_confirmation_evidence(row)
                    if evidence is None:
                        raise ApiError(
                            2041,
                            "事件已关闭，但同库正式收益确认证据不可核验，重放拒绝",
                        )
                    record, batches = evidence
                    bindings = self._verification_run_bindings(
                        row, batches, proposal_ref=record.proposal_ref,
                    )
                    target = bindings[-1]
                    if self._int_or_none(existing) != int(target["run_id"]):
                        raise ApiError(
                            2041,
                            "事件已关闭，但现有 verification_run_id 与收益确认最终观察周期的"
                            "验证 RUN 不一致，重放拒绝",
                        )
                return success(
                    {
                        "event_id": row["event_code"],
                        "status": "closed",
                        "verification_run_id": row["verification_run_id"],
                        "closed_at": row["closed_at"],
                    },
                    message="已关闭", meta=meta,
                )
            evidence = self._gain_confirmation_evidence(row)
            if evidence is not None:
                # 同库 FormalProposalStore 是唯一权威：只用已确认收益档案引用的
                # OBSERVATION 批次逐周期解析唯一验证 RUN。已有回填、同适配器
                # completed RUN 或不同于原 RUN 都不能替代本提案/锁定周期/批次/
                # task 到验证 RUN 的可核验唯一绑定。
                record, batches = evidence
                bindings = self._verification_run_bindings(
                    row, batches, proposal_ref=record.proposal_ref,
                )
                target = bindings[-1]
                verification_id = int(target["run_id"])
                existing_id = self._int_or_none(existing)
                if existing is not None and existing_id != verification_id:
                    raise ApiError(
                        2041,
                        "事件已有 verification_run_id 与正式收益确认最终观察周期的验证 RUN "
                        f"不一致，拒绝关单（已有：{existing}，应为：{verification_id}；"
                        f"周期：{target['cycle_id']}，批次：{target['batch_id']}）",
                    )
            else:
                # 旧管理库（未装配同库 formal store）兼容路径：沿用既有校验。
                verification_id = existing
                if verification_id is None and self._proposals is not None:
                    verification_id = self._latest_verification_run(row)
            if not self._is_valid_verification_run(row, verification_id):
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
                data = self._proposals.detail(record)
            else:
                data = self._changes.detail(identifier)
            # Same-order evidence chain: baseline, approvals, receipts, the two
            # locked gain cycles, rollback/recovery retest, archive type/reason
            # and closeout binding.  Additive and same-db only; legacy/proposal_db
            # projections keep their existing readback unchanged.
            trace = build_proposal_evidence_trace(self, identifier)
            if trace is not None:
                data["evidence_chain"] = trace
            return success(data, meta=meta)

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

    #: Post-apply gain observation is only available in hosts that wire a real
    #: verification provider.  Generic management servers fail closed.
    def start_gain_verification(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        raise ApiError(
            3001, "当前部署未配置收益观察编排（需要真实验证提供器与 gain_policy）",
            http_status=503,
        )

    def advance_gain_observation(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        raise ApiError(
            3001, "当前部署未配置收益观察编排（需要真实验证提供器与 gain_policy）",
            http_status=503,
        )

    def record_gain_verdict(self, identifier: str, payload: Any, meta: RequestMeta) -> Response:
        raise ApiError(
            3001, "当前部署未配置收益观察编排（需要真实验证提供器与 gain_policy）",
            http_status=503,
        )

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
                # 旧独立提案库分支没有外层写事务：重开必须是可提交的同库更新，
                # 不得把管理库 connection 留在未提交事务中。
                with self._lock, self._write_transaction():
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

    def _event_for_report(self, identifier: str) -> sqlite3.Row | None:
        """同库定位 R5 报告原始事件（与 Reports 的原始绑定口径保持一致）。"""
        return self._connection.execute(
            "SELECT e.* FROM report p JOIN run r ON r.id = p.run_id "
            "JOIN event e ON e.run_id = p.run_id AND e.adapter_id = r.adapter_id "
            "LEFT JOIN management_run_meta m ON m.run_id = r.id "
            "WHERE p.report_code = ? AND r.status IN ('completed','partial') "
            "AND (m.run_id IS NULL OR m.deleted_at IS NULL) "
            "AND NOT EXISTS (SELECT 1 FROM event v WHERE v.verification_run_id = r.id) "
            "ORDER BY e.id LIMIT 1",
            (identifier,),
        ).fetchone()

    def _formal_archive_context(self, event_row: sqlite3.Row) -> dict[str, Any] | None:
        """报告读模型附加的同库正式收益/恢复/验证上下文（不跨库、不互相冒充）。"""
        formal_rows = self._formal_change_rows(event_row)
        if not formal_rows:
            return None
        event_id = int(event_row["id"])
        recoveries, _ = self._rollback_recovery_entries(event_id=event_id)
        verifications, _ = self._formal_verification_entries(event_id=event_id)
        formal_refs = {str(item["chg_code"]) for item in formal_rows}
        gain_archive = None
        archives = self._connection.execute(
            "SELECT a.*, c.chg_code FROM evolution_archive a "
            "JOIN change_request c ON c.id = a.proposal_id "
            "WHERE a.loop_id IN (SELECT id FROM evolution_loop WHERE event_id = ?) "
            "ORDER BY a.id", (event_id,),
        ).fetchall()
        for archive in archives:
            if str(archive["chg_code"]) not in formal_refs:
                continue
            loop_id = archive["loop_id"]
            gain_archive = {
                "record_type": "gain_archive",
                "kind": "evolution_archive",
                "is_gain_confirmation": str(archive["verdict"]) == "gain_confirmed",
                "source": "evolution_archive",
                "archive_ref": str(archive["chg_code"]).replace("proposal:", "evolution-archive:", 1),
                "proposal_ref": archive["chg_code"],
                "loop_id": f"#{loop_id}" if loop_id is not None else None,
                "verdict_code": archive["verdict"],
                "verdict": "收益成立" if archive["verdict"] == "gain_confirmed" else "收益失效",
                "gain_pp": archive["gain_value"],
                "gain_unit": archive["gain_unit"],
                "closed_at": archive["closed_at"],
                "rollback_at": archive["rollback_at"],
            }
            break
        return {
            "source": "same_db_formal_store",
            "gain_archive": gain_archive,
            "rollback_recovery_archives": recoveries,
            "verification_records": verifications,
            "distinction": (
                "rollback_recovery_archive 是撤销后的恢复验证归档，不是 evolution_archive "
                "收益确认；verification_records 仅列同库正式提案的确认记录，均不跨库冒充"
            ),
        }

    def get_report(self, identifier: str, meta: RequestMeta) -> Response:
        with self._lock:
            data = self._reports.detail(identifier)
            if isinstance(data, dict) and data.get("type") == "R5":
                event = self._event_for_report(identifier)
                if event is not None:
                    context = self._formal_archive_context(event)
                    if context is not None:
                        data["formal_archive"] = context
            return success(data, meta=meta)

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

    # -- N1 formal fresh measurement -------------------------------------

    def _require_measurement_service(self) -> Any:
        measurement = getattr(self, "_measurement_service", None)
        if measurement is None:
            raise ApiError(
                3003,
                "fresh_measurement 未装配：需要可用的真实 Runner 配置、目标探针/新测量 Provider、"
                "已认可的前测基线与独立测量目录；拒绝用历史批次或复制报告库冒充",
            )
        return measurement

    def start_measurement(self, payload: Any, meta: RequestMeta) -> Response:
        meta.require_write()
        measurement = self._require_measurement_service()
        data = measurement.start(payload if payload is not None else {}, meta)
        status = str(data.get("status") or "")
        http_status = 200 if status == "completed" else 202
        message = (
            "新测量已完成：真实 Runner 独立落库、账本/managed RUN 回读可用"
            if status == "completed" else "新测量已受理/运行中；请用同一 request_id 或 task_id 回查"
        )
        return success(data, message=message, meta=meta, http_status=http_status)

    def get_measurement(self, identifier: str, meta: RequestMeta) -> Response:
        measurement = self._require_measurement_service()
        return success(measurement.lookup(identifier, meta), meta=meta)

    def list_measurements(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        measurement = self._require_measurement_service()
        limit, offset = parse_pagination(args)
        return success(measurement.list(limit=limit, offset=offset), meta=meta)

    def evolution_archive(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        """Same-order archive listing with safe filters (T4).

        The authoritative query lives in ``evidence_trace.query_evolution_archive``
        so the management API, closeout and page read the same evidence; the
        historical implementation is retained below as a fallback reference.
        """
        with self._lock:
            return success(query_evolution_archive(self, args), meta=meta)

    def _legacy_evolution_archive(self, args: Mapping[str, Any], meta: RequestMeta) -> Response:
        limit, offset = parse_pagination(args)
        with self._lock:
            total_loops = int(
                self._connection.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0]
            )
            aggregate = self._connection.execute(
                "SELECT COUNT(*) AS closed, "
                "SUM(CASE WHEN verdict = 'falsified' THEN 1 ELSE 0 END) AS falsified, "
                "SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NULL "
                "THEN 1 ELSE 0 END) AS gain_archives, "
                "SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NOT NULL "
                "THEN 1 ELSE 0 END) AS rolled_back_gain, "
                "COALESCE(SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NULL "
                "THEN gain_value ELSE 0 END), 0) AS gain "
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
                falsified = row["verdict"] == "falsified"
                rolled_back = row["rollback_at"] is not None
                items.append({
                    "record_type": "falsified_archive" if falsified else "gain_archive",
                    "kind": "evolution_archive",
                    "is_gain_confirmation": not falsified and not rolled_back,
                    "is_rolled_back": rolled_back,
                    "source": "evolution_archive",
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
            recovery_entries, recovery_total = self._rollback_recovery_entries(
                limit=limit, offset=offset,
            )
            verification_entries, verification_total = self._formal_verification_entries(
                limit=limit, offset=offset,
            )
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
                    "gain_archives": int(aggregate["gain_archives"] or 0),
                    "falsified_archives": int(aggregate["falsified"] or 0),
                    "rolled_back_gain_archives": int(aggregate["rolled_back_gain"] or 0),
                    "archive_total": total,
                    "rollback_recovery_archives": recovery_total,
                    "verification_records": verification_total,
                },
                "items": items,
                # 以下两类是同库正式治理记录，与 evolution_archive 收益档案分开标注，
                # 不写入 evolution_archive、也不从独立提案库跨库投影冒充。
                "rollback_recovery_archives": recovery_entries,
                "verification_records": verification_entries,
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
