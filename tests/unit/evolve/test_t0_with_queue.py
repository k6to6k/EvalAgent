"""T0 不进入审批队列：给出 run_db 也不应被审批名单拦住。"""
from __future__ import annotations

from pathlib import Path

from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.demo import run_demo


def test_t0_with_run_db_does_not_require_approvers(tmp_path: Path) -> None:
    result = run_demo(
        run_id="RUN-T0-QUEUE",
        run_db=tmp_path / "r.db",
        trigger_level=TriggerLevel.T0,
    )
    assert result.log.terminal_state.value == "NOT_SUPPORTED"
    assert result.log.total_cost.llm_calls == 0
