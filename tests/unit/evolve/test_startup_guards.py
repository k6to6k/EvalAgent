"""二期启动闸口的端到端回归：只要会进审批队列，就必须有合法审批名单。"""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import AgentSettings, Approver, EvolutionSettings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.demo import run_demo


def _settings(*pairs: tuple[str, str]) -> AgentSettings:
    return AgentSettings(
        evolution=EvolutionSettings(approvers=tuple(Approver(n, r) for n, r in pairs))
    )


def test_run_db_without_settings_is_rejected(tmp_path: Path) -> None:
    """不传 settings 也不能悄悄跳过校验——空名单会让提案永久卡住。"""
    with pytest.raises(ConfigError) as exc:
        run_demo(run_id="RUN-GUARD-1", run_db=tmp_path / "r.db", mock=True)
    assert exc.value.error_code == "APPROVAL_ROSTER_INSUFFICIENT"


def test_proposal_db_without_settings_is_rejected(tmp_path: Path) -> None:
    """proposal_db 同样会写入待审批队列，不能只校验 run_db。"""
    with pytest.raises(ConfigError) as exc:
        run_demo(run_id="RUN-GUARD-2", proposal_db=tmp_path / "p.db", mock=True)
    assert exc.value.error_code == "APPROVAL_ROSTER_INSUFFICIENT"


def test_pure_mock_run_does_not_require_approvers(tmp_path: Path) -> None:
    """只跑一次诊断、不写提案库时不应被审批名单拦住。"""
    result = run_demo(run_id="RUN-GUARD-3", mock=True)
    assert result.log.terminal_state.value == "COMPLETED"


def test_run_db_with_same_role_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        run_demo(
            run_id="RUN-GUARD-4",
            run_db=tmp_path / "r.db",
            settings=_settings(("a", "quality"), ("b", "quality")),
            mock=True,
        )
    assert exc.value.error_code == "APPROVAL_ROLE_NOT_DISTINCT"


def test_run_db_with_valid_roster_succeeds(tmp_path: Path) -> None:
    result = run_demo(
        run_id="RUN-GUARD-5",
        run_db=tmp_path / "r.db",
        settings=_settings(("a", "quality"), ("b", "ops")),
        mock=True,
    )
    assert result.log.terminal_state.value == "COMPLETED"
