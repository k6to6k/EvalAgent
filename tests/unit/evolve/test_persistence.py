"""运行记录持久化测试：追加式、不覆盖历史、两种存储往返一致。"""

from __future__ import annotations

import copy
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Protocol

import pytest

from openkb_eval.agent_core.models import AgentRunLog, AgentRunTerminalState, TriggerInfo, TriggerLevel
from openkb_eval.agent_core.persistence import InMemoryRunLogStore, SqliteRunLogStore
from openkb_eval.evolve.demo import build_runner


class _Store(Protocol):
    def save(self, log: AgentRunLog) -> None: ...
    def get(self, run_id: str) -> AgentRunLog | None: ...
    def list_run_ids(self) -> list[str]: ...


def _make_log(run_id: str) -> AgentRunLog:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return AgentRunLog(
        run_id=run_id,
        trigger=TriggerInfo(level=TriggerLevel.T2, source="test", timestamp=now),
        stages=[],
        terminal_state=AgentRunTerminalState.COMPLETED,
        completed_scope="PERCEIVING",
        rules_version="0.1-example",
    )


@pytest.mark.parametrize("store_factory", ["memory", "sqlite"])
def test_run_log_roundtrip_is_lossless(store_factory: str) -> None:
    with ExitStack() as resources:
        store: _Store = InMemoryRunLogStore() if store_factory == "memory" else resources.enter_context(SqliteRunLogStore())
        log = _make_log(f"RUN-{store_factory}")
        store.save(log)
        restored = store.get(log.run_id)
        assert restored is not None
        assert restored.model_dump() == log.model_dump()
        assert store.list_run_ids() == [log.run_id]


@pytest.mark.parametrize("store_factory", ["memory", "sqlite"])
def test_duplicate_run_id_is_not_overwritten(store_factory: str) -> None:
    """§7.7：纠错通过新记录实现，不覆盖历史事实。"""
    with ExitStack() as resources:
        store: _Store = InMemoryRunLogStore() if store_factory == "memory" else resources.enter_context(SqliteRunLogStore())
        log = _make_log("RUN-DUP")
        store.save(log)
        with pytest.raises(ValueError):
            store.save(log)


def test_missing_run_returns_none() -> None:
    assert InMemoryRunLogStore().get("not-exist") is None
    with SqliteRunLogStore() as store:
        assert store.get("not-exist") is None


def test_runner_persists_run_log(scenario: dict[str, Any], rules_path: Path) -> None:
    """主控运行结束后必须能从存储回读同一条记录。"""
    with SqliteRunLogStore() as store:
        runner, _ = build_runner(
            copy.deepcopy(scenario), rules_path=rules_path, run_id="RUN-P-1", llm_call_limit=10
        )
        runner.store = store
        from openkb_eval.evolve.runlog import RunLogWriter

        runner.writer = RunLogWriter(store)
        result = runner.run(run_id="RUN-P-1", target_id=scenario["target_id"])
        persisted = store.get("RUN-P-1")
        assert persisted is not None
        assert persisted.model_dump() == result.log.model_dump()
        assert persisted.mock_boundary.llm is True
