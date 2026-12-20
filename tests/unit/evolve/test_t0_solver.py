"""T0 清单求解与「零 LLM 依赖」校验（REQ-F-16）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.agent_core.agent_settings import AgentSettings, PerceptionSettings
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.t0_solver import (
    BACKEND_DETERMINISTIC,
    BACKEND_LLM_JUDGE,
    MetricCapability,
    build_snapshot,
    load_registry_from_json,
    resolve_for_settings,
    solve_all_levels,
    solve_level,
)


def _cap(code: str, levels: set[str], backend: str = BACKEND_DETERMINISTIC) -> MetricCapability:
    return MetricCapability(
        metric_id=code, trigger_levels=frozenset(levels), backend_type=backend
    )


def _full_levels() -> list[MetricCapability]:
    """每个级别至少一项，满足「清单不得为空」。"""
    return [
        _cap("recall_cross_domain", {"T0", "T1", "T2", "T3"}),
        _cap("faithfulness", {"T1", "T2", "T3"}, BACKEND_LLM_JUDGE),
    ]


def test_solve_all_levels_returns_sorted_ids() -> None:
    snapshot = build_snapshot(_full_levels(), version="v-test")
    resolution = solve_all_levels(snapshot)
    assert resolution.t0_metrics == ("recall_cross_domain",)
    assert resolution.levels["T1"] == ("faithfulness", "recall_cross_domain")
    assert resolution.registry_version == "v-test"
    assert len(resolution.registry_digest) == 16


def test_t0_with_llm_judge_is_rejected() -> None:
    snapshot = build_snapshot([
        _cap("recall_cross_domain", {"T0", "T1"}),
        _cap("faithfulness", {"T0", "T1"}, BACKEND_LLM_JUDGE),
    ])
    with pytest.raises(ConfigError) as exc:
        solve_all_levels(snapshot)
    assert exc.value.error_code == "T0_LLM_DEPENDENCY"
    assert "faithfulness" in exc.value.message


def test_empty_level_is_rejected_not_silently_passed() -> None:
    snapshot = build_snapshot([_cap("recall_cross_domain", {"T0", "T1", "T2"})])
    with pytest.raises(ConfigError) as exc:
        solve_all_levels(snapshot)
    assert exc.value.error_code == "LEVEL_RESOLUTION_EMPTY"
    assert "T3" in exc.value.message


def test_unknown_level_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        _cap("x", {"T9"})
    assert exc.value.error_code == "METRIC_REGISTRY_INVALID"


def test_unknown_backend_rejected() -> None:
    with pytest.raises(ConfigError):
        _cap("x", {"T1"}, "magic")


def test_duplicate_metric_rejected() -> None:
    with pytest.raises(ConfigError):
        build_snapshot([_cap("x", {"T1"}), _cap("x", {"T2"})])


def test_digest_changes_when_levels_change() -> None:
    a = build_snapshot([_cap("m", {"T1"}), _cap("n", {"T1"})]).digest()
    b = build_snapshot([_cap("m", {"T1", "T2"}), _cap("n", {"T1"})]).digest()
    assert a != b


def test_load_registry_from_json_accepts_aliases(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "version": "v1.9-seed",
        "metrics": [
            {"metric_code": "recall_cross_domain", "trigger_levels": ["T0", "T1"],
             "backend_type": "deterministic"},
            {"code": "faithfulness", "trigger_levels": ["T1"], "backend_type": "llm_judge"},
        ],
    }), encoding="utf-8")
    snapshot = load_registry_from_json(path)
    assert snapshot.version == "v1.9-seed"
    assert snapshot.find("recall_cross_domain") is not None
    assert snapshot.find("faithfulness").backend_type == BACKEND_LLM_JUDGE


def test_load_registry_invalid_json_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_registry_from_json(path)
    assert exc.value.error_code == "METRIC_REGISTRY_INVALID"


def test_resolution_is_serializable(tmp_path: Path) -> None:
    snapshot = build_snapshot(_full_levels(), version="v1")
    resolution = solve_all_levels(snapshot)
    written = resolution.write_json(tmp_path / "out" / "levels.json")
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["levels"]["T0"] == ["recall_cross_domain"]
    assert payload["registry_version"] == "v1"
    assert payload["registry_digest"] == resolution.registry_digest


def test_solve_level_unknown_level() -> None:
    snapshot = build_snapshot(_full_levels())
    assert solve_level(snapshot, "T2") == ("faithfulness", "recall_cross_domain")
    with pytest.raises(ConfigError):
        solve_level(snapshot, "T9")


def test_disabled_flag_without_registry_is_noop() -> None:
    settings = AgentSettings(perception=PerceptionSettings(t0_solve_enabled=False))
    assert resolve_for_settings(settings) is None


def test_disabled_flag_with_registry_is_rejected(tmp_path: Path) -> None:
    """配了注册表却关掉求解，等于静默关掉 T0 校验，必须拒绝。"""
    settings = AgentSettings(
        perception=PerceptionSettings(registry_path=str(tmp_path / "x.json"), t0_solve_enabled=False)
    )
    with pytest.raises(ConfigError) as exc:
        resolve_for_settings(settings)
    assert exc.value.error_code == "CONFIG_INVALID"


def test_resolve_for_settings_skips_without_registry() -> None:
    """注册表接口未就绪时允许启动，但不得声称已校验。"""
    settings = AgentSettings(perception=PerceptionSettings(registry_path=""))
    assert resolve_for_settings(settings) is None


def test_resolve_for_settings_validates_when_configured(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "version": "v1",
        "metrics": [
            {"metric_id": "recall_cross_domain", "trigger_levels": ["T0", "T1", "T2", "T3"],
             "backend_type": "deterministic"},
            {"metric_id": "faithfulness", "trigger_levels": ["T1", "T2", "T3"],
             "backend_type": "llm_judge"},
        ],
    }), encoding="utf-8")
    settings = AgentSettings(perception=PerceptionSettings(registry_path=str(path)))
    resolution = resolve_for_settings(settings)
    assert resolution is not None
    assert resolution.t0_metrics == ("recall_cross_domain",)


def test_resolve_for_settings_rejects_llm_in_t0(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({
        "version": "v1",
        "metrics": [
            {"metric_id": "recall_cross_domain", "trigger_levels": ["T1", "T2", "T3"],
             "backend_type": "deterministic"},
            {"metric_id": "faithfulness", "trigger_levels": ["T0", "T1", "T2", "T3"],
             "backend_type": "llm_judge"},
        ],
    }), encoding="utf-8")
    settings = AgentSettings(perception=PerceptionSettings(registry_path=str(path)))
    with pytest.raises(ConfigError) as exc:
        resolve_for_settings(settings)
    assert exc.value.error_code == "T0_LLM_DEPENDENCY"
