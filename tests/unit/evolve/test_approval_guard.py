"""审批人名单与双人会签校验（DECIDED-07 第 7 项）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import (
    AgentSettings,
    Approver,
    EvolutionSettings,
    load_agent_settings,
)
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.approval_guard import (
    REQUIRED_SIGNATURES,
    ApprovalRoster,
    build_approval_role,
    validate_for_startup,
)


def _settings(*pairs: tuple[str, str]) -> AgentSettings:
    return AgentSettings(
        evolution=EvolutionSettings(approvers=tuple(Approver(n, r) for n, r in pairs))
    )


def test_two_distinct_roles_pass() -> None:
    roster = ApprovalRoster.from_settings(_settings(("a", "quality"), ("b", "ops")))
    assert roster.names() == ("a", "b")
    assert roster.role_of("a") == "quality"
    assert roster.role_of("outsider") is None
    assert roster.is_approver("b") is True


def test_one_approver_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        ApprovalRoster.from_settings(_settings(("a", "quality")))
    assert exc.value.error_code == "APPROVAL_ROSTER_INSUFFICIENT"


def test_same_role_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        ApprovalRoster.from_settings(_settings(("a", "quality"), ("b", "quality")))
    assert exc.value.error_code == "APPROVAL_ROLE_NOT_DISTINCT"


def test_duplicate_name_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        ApprovalRoster.from_settings(_settings(("a", "quality"), ("a", "ops")))
    assert exc.value.error_code == "APPROVAL_DUPLICATE"


def test_empty_roster_rejected() -> None:
    with pytest.raises(ConfigError):
        ApprovalRoster.from_settings(AgentSettings())


def test_default_signature_requirement_is_two() -> None:
    assert REQUIRED_SIGNATURES == 2


def test_build_approval_role_returns_callable() -> None:
    role_of = build_approval_role(_settings(("a", "quality"), ("b", "ops")))
    assert role_of("a") == "quality"
    assert role_of("x") is None


def test_validate_for_startup_accepts_example_config() -> None:
    """仓库内样例配置必须能通过启动校验（否则部署照抄样例就会起不来）。"""
    root = Path(__file__).resolve().parents[3]
    example = root / "config" / "agent.example.yaml"
    if not example.is_file():  # pragma: no cover - 打包环境无样例文件
        pytest.skip("样例配置不在当前检出中")
    validate_for_startup(load_agent_settings(example))
