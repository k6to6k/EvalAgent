"""``check-config`` 启动前校验入口：失败即非零退出。"""
from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.agent_cli.commands.check_config import main

VALID_APPROVERS = """
evolution:
  approval:
    approvers:
      - {name: reviewer_a, role: quality}
      - {name: reviewer_b, role: ops}
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_config_passes(tmp_path: Path) -> None:
    assert main(str(_write(tmp_path, VALID_APPROVERS))) == 0


def test_missing_approvers_with_run_db_fails(tmp_path: Path) -> None:
    """会写提案库却没有审批人：所有提案会卡死，必须拒绝。"""
    text = "paths:\n  run_db: ./run.db\n"
    assert main(str(_write(tmp_path, text))) == 2


def test_missing_approvers_without_run_db_is_warn_only(tmp_path: Path) -> None:
    """只做诊断、不启用进化闭环：空名单不应被误报成配置失败。"""
    assert main(str(_write(tmp_path, "version: 1\n"))) == 0


def test_same_role_fails(tmp_path: Path) -> None:
    text = """
evolution:
  approval:
    approvers:
      - {name: a, role: quality}
      - {name: b, role: quality}
"""
    assert main(str(_write(tmp_path, text))) == 2


def test_t0_llm_dependency_fails(tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({
        "version": "v1",
        "metrics": [
            {"metric_id": "recall_cross_domain", "trigger_levels": ["T1", "T2", "T3"],
             "backend_type": "deterministic"},
            {"metric_id": "faithfulness", "trigger_levels": ["T0", "T1", "T2", "T3"],
             "backend_type": "llm_judge"},
        ],
    }), encoding="utf-8")
    text = VALID_APPROVERS + f"""
perception:
  registry_path: {registry}
"""
    assert main(str(_write(tmp_path, text))) == 2


def test_t0_valid_registry_passes(tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({
        "version": "v1",
        "metrics": [
            {"metric_id": "recall_cross_domain", "trigger_levels": ["T0", "T1", "T2", "T3"],
             "backend_type": "deterministic"},
            {"metric_id": "faithfulness", "trigger_levels": ["T1", "T2", "T3"],
             "backend_type": "llm_judge"},
        ],
    }), encoding="utf-8")
    text = VALID_APPROVERS + f"""
perception:
  registry_path: {registry}
"""
    assert main(str(_write(tmp_path, text))) == 0
