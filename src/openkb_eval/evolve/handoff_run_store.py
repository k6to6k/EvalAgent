"""SQLite v1.2 projections for the isolated five-stage Mock run."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from openkb_eval.agent_core.models import (
    AgentRunLog,
    AgentRunTerminalState,
    Attribution,
    AttributionStatus,
    EvalRecipe,
    EvidenceRef,
    MetricWindowEntry,
    RootCauseClass,
    StageName,
    TriggerLevel,
)
from openkb_eval.agent_core.persistence import DuplicateRunLogError
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.handoff_catalog_store import DefinitionGap, definition_row
from openkb_eval.evolve.handoff_projection import MetricProjection, ProjectionGap, project_metric
from openkb_eval.evolve.handoff_report_store import (
    probe_health_rows,
    report_for_run,
    run_log_entries,
)
from openkb_eval.evolve.metric_ids import to_code
from openkb_eval.evolve.rules import DegradationRule, RuleSet, ThresholdType
from openkb_eval.evolve.stages.base import StageOutcome

DEFAULT_DDL = Path(__file__).with_name("sqlite_v1_3.sql")
DEFAULT_WRITER_WAIT_MS = 30_000

_REQUIRED_COLUMNS = {
    "event": {"id", "event_code", "metric_window_json", "outcome"},
    "evolution_loop": {"id", "loop_code", "perception_json", "terminal_state"},
    "eval_recipe": {"id", "steps_json", "validation_status"},
    "attribution_record": {"id", "evidence_chain_json"},
    "change_request": {"id", "attribution_id"},
    "proposal_lifecycle_event": {"proposal_id", "event_type"},
    "evolution_archive": {"loop_id", "proposal_id"},
    "probe_call": {"run_id", "probe", "status"},
    "evidence": {"payload_ref", "payload_digest", "related_run_id"},
    "run": {"run_code", "adapter_id"},
}
_RUN_SCHEMA = {
    "handoff_run_link": """
        CREATE TABLE IF NOT EXISTS handoff_run_link (
            loop_id INTEGER PRIMARY KEY REFERENCES evolution_loop(id) ON DELETE CASCADE,
            run_id TEXT NOT NULL UNIQUE,
            trigger_batch_id INTEGER NOT NULL REFERENCES run(id),
            log_json TEXT
        )
    """,
    "handoff_attribution_observation": """
        CREATE TABLE IF NOT EXISTS handoff_attribution_observation (
            loop_id INTEGER NOT NULL REFERENCES evolution_loop(id) ON DELETE CASCADE,
            round INTEGER NOT NULL,
            attribution_id INTEGER REFERENCES attribution_record(id) ON DELETE SET NULL,
            stage_status TEXT NOT NULL,
            source_attribution_id TEXT,
            source_root_cause TEXT,
            errors_json TEXT NOT NULL,
            unprojected_json TEXT,
            PRIMARY KEY(loop_id, round)
        )
    """,
    "handoff_metric_projection": """
        CREATE TABLE IF NOT EXISTS handoff_metric_projection (
            recipe_id INTEGER NOT NULL REFERENCES eval_recipe(id) ON DELETE CASCADE,
            round INTEGER NOT NULL,
            metric_code TEXT NOT NULL,
            run_id INTEGER REFERENCES run(id) ON DELETE SET NULL,
            dataset_id INTEGER REFERENCES dataset(id) ON DELETE SET NULL,
            status TEXT NOT NULL CHECK (status IN ('projected','partial','unprojected')),
            reason TEXT,
            PRIMARY KEY(recipe_id, round, metric_code)
        )
    """,
}
_SQL_PREFIX = re.compile(r"\A(?:\s|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)
_PRAGMA_NAME = re.compile(r"PRAGMA\s+(?:main\s*\.\s*)?([a-z_][a-z0-9_]*)", re.IGNORECASE)
_TRANSACTION_COMMAND = re.compile(r"(BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE)\b", re.IGNORECASE)

_STAGE_NUMBER = {stage: index for index, stage in enumerate(StageName, start=1)}
_NORMAL_STOPS = {
    AgentRunTerminalState.COMPLETED.value,
    AgentRunTerminalState.NO_INCIDENT.value,
    AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
    "OK",
}


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False)


def _user_tables(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
        )
    }


def _check_v12_columns(connection: sqlite3.Connection) -> None:
    for table, columns in _REQUIRED_COLUMNS.items():
        present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if not columns.issubset(present):
            raise ValueError(f"模拟需要交接包 SQLite v1.2 DDL：{table} 缺少 {sorted(columns - present)}")


def _ddl_statements(sql: str) -> Iterator[str]:
    """Use SQLite's parser to preserve semicolons in strings and trigger bodies."""
    start = 0
    for delimiter in re.finditer(";", sql):
        end = delimiter.end()
        if sqlite3.complete_statement(sql[start:end]):
            statement = _SQL_PREFIX.sub("", sql[start:end], count=1)
            if statement:
                yield statement
            start = end
    remainder = _SQL_PREFIX.sub("", sql[start:], count=1)
    if remainder:
        yield remainder


def _configure_journal(
    connection: sqlite3.Connection, statement: str, writer_wait_ms: int,
) -> None:
    # journal_mode can raise SQLITE_BUSY immediately while another opener sets WAL.
    # A zero SQLite busy timeout here keeps the retry loop within its own deadline.
    deadline = monotonic() + writer_wait_ms / 1000
    connection.execute("PRAGMA busy_timeout = 0")
    try:
        while True:
            try:
                connection.execute(statement).fetchall()
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - monotonic()
                busy = getattr(exc, "sqlite_errorname", "").startswith("SQLITE_BUSY")
                if (not busy and str(exc) != "database is locked") or remaining <= 0:
                    raise
                sleep(min(0.01, remaining))
    finally:
        connection.execute(f"PRAGMA busy_timeout = {writer_wait_ms}")


def _setup_empty_database(
    connection: sqlite3.Connection, ddl: Path, writer_wait_ms: int,
) -> list[str]:
    """Apply connection settings separately from the transactional schema."""
    statements: list[str] = []
    for statement in _ddl_statements(ddl.read_text(encoding="utf-8")):
        pragma = _PRAGMA_NAME.match(statement)
        name = pragma[1].lower() if pragma else None
        if name in {"foreign_keys", "busy_timeout"}:
            continue
        if name == "journal_mode":
            _configure_journal(connection, statement, writer_wait_ms)
        elif name in {"synchronous", "cache_size"}:
            connection.execute(statement)
        else:
            if _TRANSACTION_COMMAND.match(statement):
                raise ValueError("v1.2 DDL 的事务由初始化入口管理")
            statements.append(statement)
    return statements


def initialize_v12(
    connection: sqlite3.Connection, ddl: Path, *, writer_wait_ms: int = DEFAULT_WRITER_WAIT_MS,
) -> None:
    """Validate v1.2 and initialize an empty database under its SQLite writer lock."""
    if connection.in_transaction:
        raise ValueError("初始化 v1.2 前请结束现有事务")
    if type(writer_wait_ms) is not int or not 0 <= writer_wait_ms <= 2_147_483_647:
        raise ValueError("SQLite 写入等待毫秒数必须是 0 至 2147483647 的整数")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {writer_wait_ms}")

    tables = _user_tables(connection)
    ddl_statements = None
    if tables:
        _check_v12_columns(connection)
        if _RUN_SCHEMA.keys() <= tables:
            return
    else:
        ddl_statements = _setup_empty_database(connection, ddl, writer_wait_ms)

    connection.execute("BEGIN IMMEDIATE")
    try:
        # A competing connection can finish initialization while we wait for the writer.
        tables = _user_tables(connection)
        if not tables:
            if ddl_statements is None:
                raise ValueError("v1.2 表结构在初始化期间发生变化")
            for statement in ddl_statements:
                connection.execute(statement)
        _check_v12_columns(connection)
        for table, statement in _RUN_SCHEMA.items():
            if table not in tables:
                connection.execute(statement)
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _window_snapshot(window: MetricWindowEntry) -> dict[str, Any]:
    first, last = window.points[0], window.points[-1]
    return {
        **window.model_dump(mode="json"),
        "from": first.period,
        "to": last.period,
        "baseline": first.value,
        "current": last.value,
        "computed_at": last.computed_at.isoformat() if last.computed_at else None,
        "ci_lower": last.ci_lower,
        "ci_upper": last.ci_upper,
    }


def _comparison_line(window: MetricWindowEntry, rule: DegradationRule) -> float:
    if rule.threshold_type in (ThresholdType.DOWN_BY_PP, ThresholdType.WEEKLY_DOWN_BY_PP):
        # 周趋势与累计降幅同类：以窗口首点为基准线。
        return window.points[-rule.window_periods].value - rule.threshold_value / 100
    if rule.threshold_type is ThresholdType.CONSECUTIVE_DOWN:
        # The preceding measured point is the comparator for the final link of the trend.
        return window.points[-2].value
    return rule.threshold_value


class HandoffRunStore:
    """Write observed phase products and the RunLog on the caller's connection.

    ``is_mock=False`` 时使用真实身份（不写 ``MOCK-`` 前缀、不使用 ``mock://`` 端点），
    以 ``system_code`` / ``adapter_code`` / ``operator`` 入参登记被测系统与适配器；
    为 ``True`` 时保持原有 Mock 夹具行为，避免改变既有验收库与测试期望。
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        target_id: str,
        level: TriggerLevel,
        llm_call_limit: int,
        probes: tuple[str, ...],
        adapter_id: int | None = None,
        baseline_run_id: int | None = None,
        is_mock: bool = True,
        system_code: str | None = None,
        adapter_code: str | None = None,
        adapter_name: str | None = None,
        endpoint: str | None = None,
        mode: str = "blackbox",
        operator: str | None = None,
    ) -> None:
        if not connection.in_transaction:
            raise RuntimeError("HandoffRunStore requires the caller's transaction")
        if mode not in {"blackbox", "greybox", "whitebox"}:
            raise ValueError(f"适配器接入模式非法：{mode}")
        self.connection = connection
        self.run_id = run_id
        self.level = level
        self.llm_call_limit = llm_call_limit
        self.is_mock = is_mock
        self.event_id: int | None = None
        self.recipe_ids: dict[int, int] = {}
        self.probe_batches: dict[int, int] = {}
        self.plan_ref: str | None = None
        #: 口径/目标线未落库的原因；随 run_log 一起留痕，不静默丢弃。
        self.catalog_gaps: list[str] = []
        if connection.execute(
            "SELECT 1 FROM handoff_run_link WHERE run_id = ?", (run_id,)
        ).fetchone():
            raise DuplicateRunLogError(f"运行记录已存在：{run_id}")
        now = utcnow().isoformat()
        self.operator = operator or ("mock-handoff" if is_mock else "agent")
        if adapter_id is not None:
            row = connection.execute(
                "SELECT adapter_code, name FROM adapter WHERE id = ?", (adapter_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"适配器不存在：{adapter_id}")
            self.adapter_id = int(adapter_id)
            self.adapter_code = str(row[0])
            self.adapter_name = str(row[1])
            self.system_id = connection.execute(
                "SELECT system_id FROM adapter WHERE id = ?", (self.adapter_id,)
            ).fetchone()[0]
        else:
            system_code = system_code or (
                f"MOCK-HANDOFF-{target_id}" if is_mock else target_id
            )
            system_id = connection.execute(
                """
                INSERT INTO system(system_code, name, operator, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(system_code) DO UPDATE SET updated_at = excluded.updated_at
                RETURNING id
                """,
                (system_code, target_id[:64], self.operator, now, now),
            ).fetchone()[0]
            self.adapter_code = adapter_code or (
                f"MOCK-HANDOFF-ADAPTER-{target_id}" if is_mock else f"{target_id}-adapter"
            )
            self.adapter_name = adapter_name or ("handoff-mock" if is_mock else self.adapter_code)
            self.endpoint = endpoint or ("mock://handoff" if is_mock else f"probe://{target_id}")
            self.adapter_id = connection.execute(
                """
                INSERT INTO adapter(adapter_code, system_id, name, mode, endpoint,
                                    probes_available, negotiation_status, operator, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'done', ?, ?, ?)
                ON CONFLICT(adapter_code) DO UPDATE SET probes_available = excluded.probes_available,
                                                        updated_at = excluded.updated_at
                RETURNING id
                """,
                (
                    self.adapter_code, system_id, self.adapter_name, mode, self.endpoint,
                    _json(probes), self.operator, now, now,
                ),
            ).fetchone()[0]
            self.system_id = int(system_id)
        if baseline_run_id is not None:
            row = connection.execute(
                "SELECT adapter_id FROM run WHERE id = ?", (baseline_run_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"基线批次不存在：{baseline_run_id}")
            if row[0] is not None and int(row[0]) != self.adapter_id:
                raise ValueError("基线批次与当前适配器不一致")
            self.trigger_batch_id = int(baseline_run_id)
        else:
            baseline_code = (
                f"MOCK-BASELINE-{run_id}" if is_mock else f"{run_id}-BASELINE"
            )
            self.trigger_batch_id = self._new_batch(baseline_code, status="completed")
        self.loop_id = connection.execute(
            """
            INSERT INTO evolution_loop(loop_code, level, trigger_desc, llm_limit, started_at)
            VALUES (?, ?, ?, ?, ?) RETURNING id
            """,
            (
                f"LOOP-{run_id}", level.value,
                "Mock metric_drop" if is_mock else "metric_drop", llm_call_limit, now,
            ),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO handoff_run_link(loop_id, run_id, trigger_batch_id) VALUES (?, ?, ?)",
            (self.loop_id, run_id, self.trigger_batch_id),
        )

    def _new_batch(self, batch_code: str, *, status: str, level: TriggerLevel | None = None) -> int:
        now = utcnow().isoformat()
        row = self.connection.execute(
            """
            INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
                            level, trigger_mode, status, progress, llm_call_limit, operator,
                            created_at, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                batch_code, self.adapter_id, self.adapter_code, self.adapter_name,
                (level or self.level).value,
                status, int(status in {"completed", "partial"}), self.llm_call_limit,
                self.operator, now, now,
                now if status in {"completed", "failed", "partial"} else None,
            ),
        ).fetchone()
        return int(row[0])

    def probe_batch(self, round_no: int) -> int:
        if round_no not in self.probe_batches:
            prefix = "MOCK-ACTION" if self.is_mock else "ACTION"
            self.probe_batches[round_no] = self._new_batch(
                f"{prefix}-{self.run_id}-r{round_no}", status="running",
            )
        return self.probe_batches[round_no]

    def _finish_probe_batch(self, round_no: int, *, action_status: str) -> None:
        if round_no not in self.probe_batches:
            return
        status = {"ACTION_OK": "completed", "PARTIAL": "partial"}.get(action_status, "failed")
        self.connection.execute(
            "UPDATE run SET status = ?, progress = 1, finished_at = ? WHERE id = ?",
            (status, utcnow().isoformat(), self.probe_batches[round_no]),
        )

    # -- v1.3 题库与指标投影 ------------------------------------------------

    def upsert_metric_definitions(
        self, definitions: Mapping[str, Mapping[str, Any]], capabilities: Mapping[str, Any],
    ) -> list[str]:
        """登记指标口径；返回未能落库的 ``metric_code: 原因``。

        口径是配置事实：注册表没有的指标不落（无法确定触发级别），
        缺公式的也不落——不拿空串冒充「已声明口径」。
        """
        gaps: list[str] = []
        # 注册表可能用页面别名（same_domain_recall），口径用规范编码；两边都归一后再匹配。
        normalized = {to_code(code): capability for code, capability in capabilities.items()}
        for code, definition in definitions.items():
            row = definition_row(definition, normalized.get(to_code(code)))
            if isinstance(row, DefinitionGap):
                gaps.append(f"{row.metric_code}: {row.reason}")
                continue
            self.connection.execute(
                """
                INSERT INTO metric_definition(metric_code, name, layer, dimension, formula,
                    formula_source, depends_probes, backend_type, trigger_levels,
                    min_sample_size, is_trend_only, ci_method, display_order, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(metric_code) DO UPDATE SET
                    name = excluded.name, layer = excluded.layer,
                    dimension = excluded.dimension, formula = excluded.formula,
                    formula_source = excluded.formula_source,
                    depends_probes = excluded.depends_probes,
                    backend_type = excluded.backend_type,
                    trigger_levels = excluded.trigger_levels,
                    min_sample_size = excluded.min_sample_size,
                    is_trend_only = excluded.is_trend_only, ci_method = excluded.ci_method,
                    display_order = excluded.display_order, is_active = 1
                """,
                (code, *row[1]),
            )
        return gaps

    def upsert_metric_targets(
        self, rows: list[Mapping[str, Any]], *, system_id: int, effective_from: str,
    ) -> int:
        """登记目标线快照；同系统同指标同生效时刻只保留一条。

        目标线会变，运行记录里的口径必须可回溯到「当时生效的那一版」，因此按
        ``(metric_code, system_id, effective_from)`` 去重而不是覆盖历史。
        """
        written = 0
        for row in rows:
            code = row.get("metric_code")
            value = row.get("target_value")
            relation = row.get("target_relation", "gte")
            tolerance = row.get("tolerance_pp", 0.0)
            if not isinstance(code, str) or not code.strip():
                raise ValueError("目标线缺少 metric_code")
            if type(value) not in (int, float) or isinstance(value, bool):
                raise ValueError(f"目标线 {code} 的 target_value 必须是数字")
            if relation not in {"gte", "lte", "eq"}:
                raise ValueError(f"目标线 {code} 的方向非法：{relation}")
            if type(tolerance) not in (int, float) or tolerance < 0:
                raise ValueError(f"目标线 {code} 的容差必须是非负数")
            exists = self.connection.execute(
                """SELECT 1 FROM metric_target WHERE metric_code = ? AND system_id = ?
                   AND effective_from = ?""",
                (code, system_id, effective_from),
            ).fetchone()
            if exists is not None:
                continue
            self.connection.execute(
                """
                INSERT INTO metric_target(metric_code, system_id, target_value, target_relation,
                    tolerance_pp, baseline_note, effective_from)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    code, system_id, float(value), relation, float(tolerance),
                    row.get("baseline_note"), effective_from,
                ),
            )
            written += 1
        return written

    def register_dataset(
        self,
        *,
        dataset_code: str,
        version: str,
        name: str | None = None,
        track: str = "PRIVATE",
        group_name: str = "retrieval_qa",
        dimension: str = "quality",
        total_cases: int = 0,
        version_locked: bool = False,
        is_current: bool = True,
    ) -> int:
        """登记题库版本并返回 ``dataset.id``；同 (code, version) 幂等。

        数据集版本是历史快照：再次登记同一版本时不覆盖既有统计，只复用主键。
        """
        if not dataset_code.strip() or not version.strip():
            raise ValueError("数据集编号与版本不能为空")
        if track not in {"PUBLIC", "PRIVATE"}:
            raise ValueError(f"数据集轨道非法：{track}")
        if group_name not in {"retrieval_qa", "security", "quality"}:
            raise ValueError(f"数据集分组非法：{group_name}")
        if dimension not in {"quality", "security"}:
            raise ValueError(f"数据集维度非法：{dimension}")
        if type(total_cases) is not int or total_cases < 0:
            raise ValueError("数据集题量必须为非负整数")
        row = self.connection.execute(
            "SELECT id FROM dataset WHERE dataset_code = ? AND version = ?",
            (dataset_code, version),
        ).fetchone()
        if row is not None:
            return int(row[0])
        now = utcnow().isoformat()
        if is_current:
            # 同一 dataset_code 只允许一个当前版本（部分唯一索引）。
            self.connection.execute(
                "UPDATE dataset SET is_current = 0 WHERE dataset_code = ? AND is_current = 1",
                (dataset_code,),
            )
        return int(self.connection.execute(
            """
            INSERT INTO dataset(dataset_code, version, name, dimension, track, group_name,
                total_cases, annotated_cases, pending_cases, leak_check_hits, deleted_cases,
                version_locked, is_current, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?) RETURNING id
            """,
            (
                dataset_code, version, name or dataset_code, dimension, track, group_name,
                total_cases, int(version_locked), int(is_current), now, now,
            ),
        ).fetchone()[0])

    def bind_dataset(
        self,
        run_id: int,
        dataset_id: int,
        *,
        dataset_code: str,
        dataset_version: str,
        case_total: int = 0,
        case_done: int = 0,
        status: str = "queued",
    ) -> None:
        """把批次与题库版本绑定；``UNIQUE(run_id, dataset_id)`` 下幂等更新完成度。"""
        if status not in {"queued", "running", "completed", "na"}:
            raise ValueError(f"批次题库状态非法：{status}")
        if type(case_total) is not int or type(case_done) is not int or case_done < 0:
            raise ValueError("题目数与完成数必须为整数")
        if case_done > case_total:
            raise ValueError("已完成题数不得超过题目总数")
        self.connection.execute(
            """
            INSERT INTO run_dataset(run_id, dataset_id, dataset_code, dataset_version,
                case_total, case_done, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, dataset_id) DO UPDATE SET
                case_total = excluded.case_total, case_done = excluded.case_done,
                status = excluded.status
            """,
            (
                run_id, dataset_id, dataset_code, dataset_version,
                case_total, case_done, status,
            ),
        )

    def record_run_metric(
        self,
        run_id: int,
        *,
        metric_code: str,
        value: float | None,
        value_unit: str = "ratio",
        ci_lower: float | None = None,
        ci_upper: float | None = None,
        ci_level: float = 0.95,
        sample_size: int = 0,
        failed_count: int = 0,
        target_value: float | None = None,
        delta_value: float | None = None,
        status_light: str = "na",
        light_reason: str | None = None,
        na_reason: str | None = None,
        na_recover_hint: str | None = None,
        caliber_json: str,
        judge_calls: int = 0,
        computed_at: str | None = None,
    ) -> int:
        """写入或更新该批次该指标的结果。

        ``caliber_json`` 由调用方提供完整口径声明（公式/来源/CI 方法）；本方法不做补造，
        缺失即报错，避免把「没口径」写成看似合规的记录。
        """
        if not metric_code.strip():
            raise ValueError("指标编码不能为空")
        if value_unit not in {"ratio", "count", "ms"}:
            raise ValueError(f"指标单位非法：{value_unit}")
        if status_light not in {"green", "yellow", "red", "trend", "na"}:
            raise ValueError(f"指标状态灯非法：{status_light}")
        if status_light == "na" and not (isinstance(na_reason, str) and na_reason.strip()):
            raise ValueError("N/A 指标必须给出原因")
        if type(judge_calls) is not int or judge_calls < 0:
            raise ValueError("裁判调用数必须为非负整数")
        if type(sample_size) is not int or sample_size < 0:
            raise ValueError("样本量必须为非负整数")
        if not isinstance(caliber_json, str) or not caliber_json.strip():
            raise ValueError("口径声明不能为空：run_metric.caliber_json 为必填")
        json.loads(caliber_json)  # 必须是合法 JSON 文本
        computed_at = computed_at or utcnow().isoformat()
        row = self.connection.execute(
            """
            INSERT INTO run_metric(run_id, metric_code, value, value_unit, ci_lower, ci_upper,
                ci_level, sample_size, failed_count, target_value, delta_value, status_light,
                light_reason, na_reason, na_recover_hint, caliber_json, judge_calls, computed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, metric_code) DO UPDATE SET
                value = excluded.value, value_unit = excluded.value_unit,
                ci_lower = excluded.ci_lower, ci_upper = excluded.ci_upper,
                ci_level = excluded.ci_level, sample_size = excluded.sample_size,
                failed_count = excluded.failed_count, target_value = excluded.target_value,
                delta_value = excluded.delta_value, status_light = excluded.status_light,
                light_reason = excluded.light_reason, na_reason = excluded.na_reason,
                na_recover_hint = excluded.na_recover_hint,
                caliber_json = excluded.caliber_json, judge_calls = excluded.judge_calls,
                computed_at = excluded.computed_at
            RETURNING id
            """,
            (
                run_id, metric_code, value, value_unit, ci_lower, ci_upper, ci_level,
                sample_size, failed_count, target_value, delta_value, status_light,
                light_reason, na_reason, na_recover_hint, caliber_json, judge_calls, computed_at,
            ),
        ).fetchone()
        return int(row[0])

    def record_case_results(
        self,
        run_id: int,
        dataset_id: int,
        *,
        metric_code: str,
        rows: list[dict[str, Any]],
    ) -> int:
        """写入逐题判定；``UNIQUE(run_id, case_code, metric_code)`` 下幂等。

        每行至少含 ``case_code`` 与 ``result``（pass/fail/na）。``case_hash_snapshot``
        由调用方提供时写入，缺失保留 NULL（接口当前不返回题目哈希）。
        """
        written = 0
        for row in rows:
            code = row.get("case_code")
            result = row.get("result")
            if not isinstance(code, str) or not code.strip():
                raise ValueError("逐题结果缺少 case_code")
            if result not in {"pass", "fail", "na"}:
                raise ValueError(f"逐题结果状态非法：{result!r}")
            self.connection.execute(
                """
                INSERT INTO case_result(run_id, dataset_id, case_code, metric_code, result,
                    hit_count, gold_count, score, fail_summary, judge_confidence,
                    case_hash_snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, case_code, metric_code) DO UPDATE SET
                    result = excluded.result, hit_count = excluded.hit_count,
                    gold_count = excluded.gold_count, score = excluded.score,
                    fail_summary = excluded.fail_summary
                """,
                (
                    run_id, dataset_id, code, metric_code, result,
                    row.get("hit_count"), row.get("gold_count"), row.get("score"),
                    row.get("fail_summary"), row.get("judge_confidence"),
                    row.get("case_hash_snapshot"),
                ),
            )
            written += 1
        return written

    def project_metric_result(
        self,
        *,
        recipe_id: int,
        round_no: int,
        batch_run_id: int,
        payload: Mapping[str, Any],
        total_cases: int | None = None,
        case_rows: list[dict[str, Any]] | None = None,
        case_gap: str | None = None,
    ) -> int | None:
        """把一次 ``metric.run`` 结果投影成 ``dataset`` / ``run_dataset`` / ``run_metric``。

        投影不了（缺必填字段、状态口径不明）时，在 ``handoff_metric_projection``
        留下 ``unprojected`` 与原因并返回 ``None``——不伪造一行看似合规的记录，
        也不让整轮因此中断。逐题明细按需追加；未传时记为 ``partial``，表示
        「指标级已落表、逐题尚缺」；``case_gap`` 用来记录调用方查逐题失败的原因。
        """
        recipe = self.connection.execute(
            "SELECT loop_id, round, validation_status FROM eval_recipe WHERE id = ?",
            (recipe_id,),
        ).fetchone()
        if recipe is None or tuple(recipe) != (self.loop_id, round_no, "PASSED"):
            raise ValueError("指标投影须关联本轮已通过校验的计划")
        row = self.connection.execute(
            "SELECT adapter_id FROM run WHERE id = ?", (batch_run_id,)
        ).fetchone()
        if row is None or row[0] != self.adapter_id:
            raise ValueError("指标批次不属于当前适配器")
        raw_code = payload.get("metric_id") if isinstance(payload, Mapping) else None
        key_code = (
            to_code(raw_code) if isinstance(raw_code, str) and raw_code.strip() else "<unknown>"
        )
        try:
            projection = project_metric(payload)
        except ProjectionGap as exc:
            self._record_projection(recipe_id, round_no, key_code, None, None, "unprojected", str(exc))
            return None
        dataset_id = self.ensure_metric_dataset(projection, total_cases=total_cases)
        self.bind_dataset(
            batch_run_id, dataset_id,
            dataset_code=projection.dataset_code,
            dataset_version=projection.dataset_version,
            # 批次口径 = 本次实际评测的题量；题库总量留在 dataset.total_cases。
            case_total=projection.selected_count,
            case_done=projection.selected_count,
            status="completed",
        )
        values = dict(projection.values)
        if values.get("target_value") is None:
            # 明确的目标线快照来源：当时生效的 metric_target；没有就是 NULL，不虚构。
            values["target_value"] = self.active_target(values["metric_code"], batch_run_id)
        run_metric_id = self.record_run_metric(
            batch_run_id, caliber_json=projection.caliber_json, **values,
        )
        if case_rows:
            self.record_case_results(
                batch_run_id, dataset_id,
                metric_code=projection.values["metric_code"], rows=case_rows,
            )
            gap = None
        else:
            gap = case_gap or "逐题未投影：本次结果未附逐题明细"
        self._record_projection(
            recipe_id, round_no, projection.values["metric_code"],
            batch_run_id, dataset_id, "partial" if gap else "projected", gap,
        )
        return run_metric_id

    def ensure_metric_dataset(
        self, projection: MetricProjection, *, total_cases: int | None = None,
    ) -> int:
        """登记指标结果所属题库版本。

        ``dataset.total_cases`` 优先用目录快照题量；拿不到时退到本次选中题量。
        同一版本不覆盖既有统计——数据集版本是历史快照。
        """
        security = projection.dataset_code.upper().startswith("SEC")
        row = self.connection.execute(
            "SELECT id FROM dataset WHERE dataset_code = ? AND version = ?",
            (projection.dataset_code, projection.dataset_version),
        ).fetchone()
        if row is not None:
            return int(row[0])
        return self.register_dataset(
            dataset_code=projection.dataset_code,
            version=projection.dataset_version,
            total_cases=max(projection.selected_count, total_cases or 0),
            group_name="security" if security else "retrieval_qa",
            dimension="security" if security else "quality",
        )

    def active_target(self, metric_code: str, run_id: int) -> float | None:
        """取该批次启动时刻生效的目标线（系统级优先于全局）；无则返回 None。"""
        started = self.connection.execute(
            "SELECT COALESCE(started_at, created_at) FROM run WHERE id = ?", (run_id,)
        ).fetchone()
        if started is None:
            return None
        for system_id in (self.system_id, None):
            row = self.connection.execute(
                """
                SELECT target_value FROM metric_target
                WHERE metric_code = ? AND system_id IS ? AND effective_from <= ?
                  AND (effective_to IS NULL OR effective_to > ?)
                ORDER BY effective_from DESC, id DESC LIMIT 1
                """,
                (metric_code, system_id, started[0], started[0]),
            ).fetchone()
            if row is not None:
                return float(row[0])
        return None

    def record_projection_failure(
        self, *, recipe_id: int, round_no: int, metric_code: str, reason: str,
    ) -> None:
        """投影过程本身出错时留痕；指标步骤的业务结果不受影响。"""
        self._record_projection(
            recipe_id, round_no, metric_code, None, None, "unprojected", reason[:500],
        )

    def _record_projection(
        self,
        recipe_id: int,
        round_no: int,
        metric_code: str,
        run_id: int | None,
        dataset_id: int | None,
        status: str,
        reason: str | None,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO handoff_metric_projection
                (recipe_id, round, metric_code, run_id, dataset_id, status, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(recipe_id, round, metric_code) DO UPDATE SET
                run_id = excluded.run_id, dataset_id = excluded.dataset_id,
                status = excluded.status, reason = excluded.reason
            """,
            (recipe_id, round_no, metric_code, run_id, dataset_id, status, reason),
        )

    def metric_batch(
        self, batch_code: str, *, status: str = "completed", level: TriggerLevel | None = None,
    ) -> int:
        if status not in {"completed", "partial", "failed"}:
            raise ValueError(f"指标批次状态没有 SQLite v1.2 对应值：{status}")
        effective_level = level or self.level
        row = self.connection.execute(
            "SELECT id, adapter_id, status, level FROM run WHERE run_code = ?", (batch_code,)
        ).fetchone()
        if row is not None:
            if row[1] != self.adapter_id:
                raise ValueError(f"Mock 批次与当前适配器不一致：{batch_code}")
            if (row[2], row[3]) != (status, effective_level.value):
                raise ValueError(f"指标批次状态或触发级别与历史记录不一致：{batch_code}")
            return int(row[0])
        return self._new_batch(batch_code, status=status, level=effective_level)

    def capture_event(self, ctx: RunContext, ruleset: RuleSet) -> None:
        incident = ctx.incident
        if incident is None or ctx.perception is None:
            return
        if self.event_id is not None:
            event_code = self.connection.execute(
                "SELECT event_code FROM event WHERE id = ?", (self.event_id,)
            ).fetchone()[0]
            if event_code != incident.incident_id:
                raise ValueError("同一 Mock 循环的感知事件标识改变")
            return
        match = next(result for result in ctx.perception.rule_results if result.matched)
        rule = next(
            rule for rule in ruleset.rules
            if rule.rule_id == match.rule_id and rule.rule_version == match.rule_version
        )
        window = next(
            window for window in incident.metric_window
            if (window.metric_id, window.scope_key) == (match.metric_id, match.scope_key)
        )
        current = window.points[-1].value
        target = _comparison_line(window, rule)
        self.event_id = self.connection.execute(
            """
            INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value,
                target_value, breach_value, breach_desc, duration_desc, level, created_at,
                target_id, trigger_type, metric_ids_json, metric_window_json, dataset_versions_json,
                rule_refs_json, evidence_refs_json, capability_snapshot_ref, summary, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INCIDENT')
            RETURNING id
            """,
            (
                incident.incident_id, window.metric_id, self.adapter_id, self.trigger_batch_id,
                current, target, current - target, match.reason,
                f"{window.points[-rule.window_periods].period}–{window.points[-1].period}",
                self.level.value, incident.triggered_at.isoformat(), incident.target_id,
                incident.trigger_type.value, _json(incident.metric_ids),
                _json([_window_snapshot(item) for item in incident.metric_window]),
                _json(incident.dataset_versions), _json(incident.rule_refs),
                _json(incident.evidence_refs), incident.capability_snapshot_ref, incident.summary,
            ),
        ).fetchone()[0]
        self.connection.execute(
            "UPDATE evolution_loop SET event_id = ?, trigger_desc = ? WHERE id = ?",
            (self.event_id, incident.summary, self.loop_id),
        )

    def capture_recipe(
        self, ctx: RunContext, recipe: EvalRecipe, errors: tuple[str, ...],
    ) -> None:
        if self.event_id is None:
            raise RuntimeError("计划写入需要先记录感知事件")
        version = self.connection.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM eval_recipe WHERE event_id = ?",
            (self.event_id,),
        ).fetchone()[0]
        code = f"{ctx.run_id}-r{ctx.round}-v{version}"
        body = recipe.model_dump(mode="json")
        row = self.connection.execute(
            """
            INSERT INTO eval_recipe(recipe_code, event_id, loop_id, round, version, intent,
                steps_json, dataset_refs_json, sampling_intent_json, execution_policy_ref,
                rationale, validation_status, validation_errors_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (
                code, self.event_id, self.loop_id, ctx.round, version, recipe.intent,
                _json(body["steps"]), _json(body["dataset_refs"]), _json(body["sampling_intent"]),
                recipe.execution_policy_ref, recipe.rationale, "FAILED" if errors else "PASSED",
                _json(errors) if errors else None, utcnow().isoformat(),
            ),
        ).fetchone()
        self.connection.execute(
            "UPDATE event SET status = 'analyzing' WHERE id = ? AND status = 'open'",
            (self.event_id,),
        )
        if not errors:
            self.recipe_ids[ctx.round] = int(row[0])
            self.plan_ref = code

    def capture_attribution(
        self,
        ctx: RunContext,
        outcome: StageOutcome,
        evidence_codes: dict[str, str],
        read_evidence: Callable[[str], dict[str, Any]],
    ) -> int | None:
        data = ctx.attribution_output.attribution if ctx.attribution_output is not None else None
        root = data.root_cause_class if data is not None else None
        errors = list(outcome.extra.get("errors", ()))
        attribution_id = None
        unprojected = None
        if data is not None:
            projection_errors = self._evidence_binding_errors(data, evidence_codes, read_evidence)
            if (data.status is AttributionStatus.SUFFICIENT_EVIDENCE) != (root is not None):
                projection_errors.append(
                    "SQLite v1.2 要求归因状态为 SUFFICIENT_EVIDENCE 当且仅当有正式根因"
                )
            if projection_errors:
                errors.extend(projection_errors)
                unprojected = data.model_dump_json()
            else:
                root_code = root.value if root is not None else None
                if root is RootCauseClass.CONFIG_PROMPT:
                    root_code = "CONFIG"
                attribution_id = self._write_attribution(ctx, root_code, evidence_codes)
        self.connection.execute(
            """
            INSERT INTO handoff_attribution_observation(loop_id, round, attribution_id, stage_status,
                source_attribution_id, source_root_cause, errors_json, unprojected_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.loop_id, ctx.round, attribution_id, outcome.status,
                data.attribution_id if data is not None else None,
                root.value if root is not None else None, _json(errors), unprojected,
            ),
        )
        return attribution_id

    @staticmethod
    def _evidence_binding_errors(
        data: Attribution,
        evidence_codes: dict[str, str],
        read_evidence: Callable[[str], dict[str, Any]],
    ) -> list[str]:
        errors = []
        for entry in data.evidence_chain:
            evidence_code = evidence_codes.get(entry.evidence_id)
            if evidence_code is None:
                errors.append(f"证据 {entry.evidence_id} 缺少本轮归档记录")
                continue
            archived = EvidenceRef.model_validate(read_evidence(evidence_code)["evidence"])
            for field in ("evidence_id", "source", "locator"):
                if getattr(archived, field) != getattr(entry, field):
                    errors.append(f"证据 {entry.evidence_id} 的 {field} 与归档不一致")
        return errors

    def _write_attribution(
        self, ctx: RunContext, root_code: str | None, evidence_codes: dict[str, str],
    ) -> int:
        if self.event_id is None or ctx.attribution_output is None:
            raise RuntimeError("正式归因需要感知事件与归因正文")
        data = ctx.attribution_output.attribution
        chain = []
        for item in data.evidence_chain:
            entry = item.model_dump(mode="json")
            entry["evidence_code"] = evidence_codes[item.evidence_id]
            chain.append(entry)
        row = self.connection.execute(
            """
            INSERT INTO attribution_record(attribution_code, event_id, loop_id, round, status,
                root_cause_class, hypothesis, evidence_chain_json, contradicting_json,
                missing_evidence_json, confidence_note, needs_further_probe, proposed_checks_json,
                source_run_ids_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (
                f"{data.attribution_id}-r{ctx.round}", self.event_id, self.loop_id, ctx.round,
                data.status.value, root_code, data.hypothesis, _json(chain),
                _json(data.contradicting_evidence), _json(data.missing_evidence),
                data.confidence_note, int(data.needs_further_probe), _json(data.proposed_checks),
                _json(data.source_run_ids), utcnow().isoformat(),
            ),
        ).fetchone()
        self.connection.execute(
            "UPDATE event SET attribution_class = ? WHERE id = ?",
            (root_code.lower() if root_code else None, self.event_id),
        )
        return int(row[0])

    def save(self, log: AgentRunLog) -> None:
        if log.run_id != self.run_id or self.get(log.run_id) is not None:
            raise DuplicateRunLogError(f"运行记录已存在或作用域不同：{log.run_id}")
        for record in log.stages:
            if record.stage is StageName.ACTING:
                self._finish_probe_batch(record.round, action_status=record.status)
        last = log.stages[-1]
        if last.status == "QUEUED":
            stage_status = "waiting_approval"
        else:
            stage_status = "done" if last.phase_status in _NORMAL_STOPS else "failed"
        body = log.model_dump(mode="json")
        progress = {
            "round": last.round, "status": last.status, "runner_llm_call_limit": self.llm_call_limit,
        }
        self.connection.execute(
            """
            UPDATE evolution_loop SET stage = ?, stage_status = ?, stage_progress = ?,
                plan_ref = ?, llm_calls = ?, llm_limit = ?, llm_exhausted = ?, finished_at = ?,
                terminal_state = ?, completed_scope = ?, stages_json = ?, total_cost_json = ?,
                mock_boundary_json = ?, rules_version = ?, perception_json = ?
            WHERE id = ?
            """,
            (
                _STAGE_NUMBER[last.stage], stage_status, _json(progress), self.plan_ref,
                log.total_cost.llm_calls, self.llm_call_limit or max(40, log.total_cost.llm_calls),
                int(self.llm_call_limit > 0 and log.total_cost.llm_calls >= self.llm_call_limit),
                last.ended_at.isoformat(), log.terminal_state.value, log.completed_scope,
                _json(body["stages"]), _json(body["total_cost"]), _json(body["mock_boundary"]),
                log.rules_version, _json(body["perception"]) if log.perception is not None else None,
                self.loop_id,
            ),
        )
        self.connection.execute(
            "UPDATE handoff_run_link SET log_json = ? WHERE loop_id = ?",
            (log.model_dump_json(), self.loop_id),
        )
        self._write_run_report(log)
        self._write_run_log(log)
        self._write_probe_health()

    # -- 阶段三/五：报告、流水与探针健康度 ----------------------------------

    def _write_run_report(self, log: AgentRunLog) -> None:
        """为本次诊断生成一份 R5 元数据，并按本轮已归档证据绑定顺序。"""
        projection = report_for_run(log, run_code=self.run_id, loop_code=f"LOOP-{self.run_id}")
        exists = self.connection.execute(
            "SELECT 1 FROM report WHERE report_code = ?", (projection.report_code,)
        ).fetchone()
        if exists is not None:
            return
        report_id = self.connection.execute(
            """
            INSERT INTO report(report_code, report_type, title, period, adapter_id, run_id,
                verdict, summary, exit_code, content_format, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'markdown', ?, ?)
            RETURNING id
            """,
            (
                projection.report_code, projection.report_type, projection.title,
                log.stages[-1].ended_at.strftime("%Y-%m-%d"), self.adapter_id,
                self.trigger_batch_id, projection.verdict, projection.summary,
                projection.exit_code,
                "published" if projection.verdict in {"pass", "red_1"} else "draft",
                utcnow().isoformat(),
            ),
        ).fetchone()[0]
        # 证据顺序 = 本轮真实归档顺序（handoff_step_result.step_id + evidence.id）。
        rows = self.connection.execute(
            """
            SELECT e.id FROM evidence e
            JOIN handoff_evidence h ON h.evidence_id = e.id
            JOIN handoff_step_result s ON s.id = h.step_result_id
            WHERE s.recipe_id IN (
                SELECT id FROM eval_recipe WHERE loop_id = ? ORDER BY round
            )
            ORDER BY s.recipe_id, s.step_id
            """,
            (self.loop_id,),
        ).fetchall()
        seen: set[int] = set()
        seq = 0
        for (evidence_id,) in rows:
            if evidence_id in seen:
                continue
            seen.add(evidence_id)
            seq += 1
            self.connection.execute(
                "INSERT INTO report_evidence(report_id, evidence_id, seq) VALUES (?, ?, ?)",
                (report_id, evidence_id, seq),
            )

    def _write_run_log(self, log: AgentRunLog) -> None:
        """阶段级执行流水；seq 从既有最大值续接，与管理端写入合流不冲突。"""
        row = self.connection.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM run_log WHERE run_id = ?", (self.trigger_batch_id,),
        ).fetchone()
        seq = int(row[0])
        for entry in run_log_entries(log):
            seq += 1
            self.connection.execute(
                "INSERT INTO run_log(run_id, seq, ts, probe, level, message) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self.trigger_batch_id, seq, entry["ts"], entry["probe"],
                    entry["level"], entry["message"],
                ),
            )

    def _write_probe_health(self) -> None:
        """本批次探针调用聚合；已有同窗口快照时跳过，避免重复运行叠加。"""
        # 探针落在各轮动作批次，不在基线批次上。
        rows = probe_health_rows(
            self.connection, (self.trigger_batch_id, *sorted(self.probe_batches.values())),
        )
        if not rows:
            return
        window_end = utcnow()
        window_start = self.connection.execute(
            "SELECT created_at FROM run WHERE id = ?", (self.trigger_batch_id,)
        ).fetchone()[0]
        for row in rows:
            exists = self.connection.execute(
                """SELECT 1 FROM adapter_probe_health WHERE adapter_id = ? AND probe = ?
                   AND window_start = ?""",
                (self.adapter_id, row["probe"], window_start),
            ).fetchone()
            if exists is not None:
                continue
            self.connection.execute(
                """
                INSERT INTO adapter_probe_health(adapter_id, probe, window_start, window_end,
                    call_total, call_ok, call_retry, success_rate, p50_ms, p95_ms,
                    timeout_rate, degraded)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.adapter_id, row["probe"], window_start, window_end.isoformat(),
                    row["call_total"], row["call_ok"], row["call_retry"],
                    row["success_rate"], row["p50_ms"], row["p95_ms"],
                    row["timeout_rate"], row["degraded"],
                ),
            )

    def get(self, run_id: str) -> AgentRunLog | None:
        row = self.connection.execute(
            "SELECT log_json FROM handoff_run_link WHERE run_id = ?", (run_id,)
        ).fetchone()
        return AgentRunLog.model_validate_json(row[0]) if row and row[0] is not None else None

    def list_run_ids(self) -> list[str]:
        return [
            row[0] for row in self.connection.execute(
                "SELECT run_id FROM handoff_run_link WHERE log_json IS NOT NULL ORDER BY loop_id"
            )
        ]
