"""Exercise v1.2 initialization and run serialization on separate SQLite connections."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from time import monotonic
from typing import Any

import pytest

from openkb_eval.agent_core.models import AgentRunTerminalState
from openkb_eval.agent_core.persistence import DuplicateRunLogError
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL, DEFAULT_WRITER_WAIT_MS, initialize_v12
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.tools.handoff_metric import AsyncMockMetricRunTool, MockMetricTaskService


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
        )
    }


def test_first_initialization_is_serialized_and_preserves_v12_schema(tmp_path: Path) -> None:
    path = tmp_path / "fresh.sqlite"
    ready = Barrier(2, timeout=8)

    class PairedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "BEGIN IMMEDIATE":
                # Both connections have observed the empty file before taking the writer lock.
                ready.wait()
            return super().execute(sql, parameters)

    def initialize() -> None:
        with closing(sqlite3.connect(path, factory=PairedConnection)) as connection:
            initialize_v12(connection, DEFAULT_DDL)
            assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert not connection.in_transaction

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(initialize)
        second = workers.submit(initialize)
        first.result()
        second.result()
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
        official_tables = _table_names(reference)
    with closing(sqlite3.connect(path)) as connection:
        initialize_v12(connection, DEFAULT_DDL)
        assert _table_names(connection) == official_tables | {
            "handoff_run_link", "handoff_attribution_observation",
            "handoff_metric_projection",
        }
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema_failure_rolls_back_all_tables_before_retry(tmp_path: Path) -> None:
    broken_ddl = tmp_path / "broken.sql"
    broken_ddl.write_text(
        DEFAULT_DDL.read_text(encoding="utf-8") + "\nCREATE TABLE malformed (row_id, );\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(tmp_path / "failed.sqlite")) as connection:
        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            initialize_v12(connection, broken_ddl)
        assert _table_names(connection) == set()
        assert not connection.in_transaction
        initialize_v12(connection, DEFAULT_DDL)
        assert "eval_recipe" in _table_names(connection)


def test_journal_setup_retries_extended_busy_without_leaving_the_timeout_changed(
    tmp_path: Path,
) -> None:
    class RecoveringConnection(sqlite3.Connection):
        journal_attempts = 0

        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "PRAGMA journal_mode = WAL;":
                self.journal_attempts += 1
                if self.journal_attempts == 1:
                    error = sqlite3.OperationalError("journal recovery busy")
                    error.sqlite_errorname = "SQLITE_BUSY_RECOVERY"
                    raise error
            return super().execute(sql, parameters)

    with closing(sqlite3.connect(tmp_path / "recover.sqlite", factory=RecoveringConnection)) as db:
        initialize_v12(db, DEFAULT_DDL, writer_wait_ms=500)
        assert db.journal_attempts == 2
        assert db.execute("PRAGMA busy_timeout").fetchone() == (500,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_late_run_waits_for_writer_beyond_former_five_second_limit(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.sqlite"
    payload_dir = tmp_path / "evidence"
    scenario = load_scenario(DEFAULT_SCENARIO)
    polling = Event()
    attempted = Event()
    release = Event()
    finished = Event()

    def hold_poll(_: float) -> None:
        polling.set()
        if not release.wait(15):
            raise AssertionError("Holder never released")

    class WaitingConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "BEGIN IMMEDIATE":
                attempted.set()
            return super().execute(sql, parameters)

    def run(
        run_id: str,
        pause: Callable[[float], None],
        factory: type[sqlite3.Connection] = sqlite3.Connection,
    ) -> AgentRunTerminalState:
        with closing(sqlite3.connect(path, factory=factory)) as connection:
            runtime = HandoffEvolutionRuntime(connection, payload_dir)
            assert connection.execute("PRAGMA busy_timeout").fetchone() == (DEFAULT_WRITER_WAIT_MS,)
            tool = AsyncMockMetricRunTool(
                MockMetricTaskService(scenario["metrics"], pending_polls=0), sleep=pause,
            )
            return runtime.run(scenario, run_id=run_id, metric_tool=tool).log.terminal_state

    def contender() -> AgentRunTerminalState:
        try:
            return run("RUN-LATE", lambda _: None, WaitingConnection)
        finally:
            finished.set()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(run, "RUN-HOLDER", hold_poll)
        try:
            assert polling.wait(8)
            late = workers.submit(contender)
            assert attempted.wait(4)
            assert not finished.wait(6)
        finally:
            release.set()
        assert first.result() is AgentRunTerminalState.COMPLETED
        assert late.result() is AgentRunTerminalState.COMPLETED

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT run_id FROM handoff_run_link ORDER BY loop_id"
        ).fetchall() == [("RUN-HOLDER",), ("RUN-LATE",)]
        assert connection.execute("SELECT COUNT(*) FROM handoff_evidence").fetchone() == (6,)
        assert connection.execute("SELECT COUNT(*) FROM change_request").fetchone() == (2,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(list(payload_dir.glob("*.json"))) == 6


def test_writer_timeout_has_no_partial_run_and_can_retry(tmp_path: Path) -> None:
    path = tmp_path / "timeout.sqlite"
    payload_dir = tmp_path / "evidence"
    scenario = load_scenario(DEFAULT_SCENARIO)
    service = MockMetricTaskService(scenario["metrics"], pending_polls=0)
    tool = AsyncMockMetricRunTool(service, sleep=lambda _: None)
    with (
        closing(sqlite3.connect(path)) as holder,
        closing(sqlite3.connect(path)) as contender,
    ):
        HandoffEvolutionRuntime(holder, payload_dir)
        holder.execute("BEGIN IMMEDIATE")
        try:
            runtime = HandoffEvolutionRuntime(contender, payload_dir, writer_wait_ms=100)
            started = monotonic()
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                runtime.run(scenario, run_id="RUN-RETRY", metric_tool=tool)
            assert 0.08 <= monotonic() - started < 3
            assert not contender.in_transaction
            assert contender.execute("SELECT COUNT(*) FROM handoff_run_link").fetchone() == (0,)
            assert not payload_dir.exists()
            assert not service.calls
        finally:
            holder.rollback()
        assert runtime.run(
            scenario, run_id="RUN-RETRY", metric_tool=tool,
        ).log.terminal_state is AgentRunTerminalState.COMPLETED
        with pytest.raises(DuplicateRunLogError):
            runtime.run(scenario, run_id="RUN-RETRY", metric_tool=tool)
        assert len(service.calls) == 3
        assert contender.execute("SELECT COUNT(*) FROM handoff_run_link").fetchone() == (1,)
