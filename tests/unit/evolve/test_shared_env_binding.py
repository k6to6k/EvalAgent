"""T1: portable shared-input binding precedence (CLI > env > yaml > legacy)."""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.evolve.formal_assembly import resolve_runtime_binding


def _settings(tmp_path: Path) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text(
        "version: 1\n"
        "perception:\n  rules_path: rules.yaml\n"
        "services:\n"
        "  target: fastgpt\n"
        "  adapter_id: fg_whitebox\n"
        "  track: PUBLIC\n"
        "  history:\n"
        "    database_path: old.sqlite\n"
        "    run_code: old-anchor\n",
        encoding="utf-8",
    )
    return path


def test_env_shared_input_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_AGENT_SHARED_DB", "env.sqlite")
    monkeypatch.setenv("OPENKB_EVAL_AGENT_SHARED_RUN", "env-anchor")
    binding = resolve_runtime_binding(_settings(tmp_path), root=tmp_path)
    assert Path(binding["shared_path"]) == (tmp_path / "env.sqlite").resolve()
    assert binding["shared_run"] == "env-anchor"


def test_cli_shared_input_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_AGENT_SHARED_DB", "env.sqlite")
    monkeypatch.setenv("OPENKB_EVAL_AGENT_SHARED_RUN", "env-anchor")
    binding = resolve_runtime_binding(
        _settings(tmp_path), root=tmp_path,
        shared_path=str(tmp_path / "cli.sqlite"), shared_run="cli-anchor",
    )
    assert Path(binding["shared_path"]) == (tmp_path / "cli.sqlite").resolve()
    assert binding["shared_run"] == "cli-anchor"


def test_yaml_and_legacy_fallback_without_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENKB_EVAL_AGENT_SHARED_DB", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_AGENT_SHARED_RUN", raising=False)
    binding = resolve_runtime_binding(_settings(tmp_path), root=tmp_path)
    assert Path(binding["shared_path"]) == (tmp_path / "old.sqlite").resolve()
    assert binding["shared_run"] == "old-anchor"


def test_checked_in_agent_yaml_has_no_personal_absolute_shared_path() -> None:
    root = Path(__file__).resolve().parents[3]
    text = (root / "data" / "wiki_e2e" / "agent.yaml").read_text(encoding="utf-8")
    assert "D:/kwn/" not in text and "D:\\kwn\\" not in text
    assert "OPENKB_EVAL_AGENT_SHARED_DB" in text
