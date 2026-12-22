from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openkb_eval.plugins.config import (
    build_plugins,
    metric_backends_from_registry,
    pii_from_registry,
)
from openkb_eval.plugins.contracts import PluginHealth
from openkb_eval.plugins.hhem_backend import HhemFaithfulnessBackend
from openkb_eval.plugins.ragas_backend import RagasMetricBackend
from openkb_eval.plugins.registry import PluginRegistry


def _sample(**kw):
    base = dict(
        case_id="c1", question="问题", response=SimpleNamespace(answer="回答"),
        context_snapshot="上下文", context_verified=True, gold_answer="标准答案",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _plugin(plugin_id="x", kind="metric_backend", metric_codes=("faithfulness",)):
    class Fake:
        pass

    p = Fake()
    p.plugin_id = plugin_id
    p.plugin_kind = kind
    p.capabilities = ("TEST",)
    p.metric_codes = metric_codes
    p.version = "1.0.0"
    p.health = lambda: PluginHealth(True)
    p.provenance = lambda: {"plugin_id": plugin_id}
    return p


def test_registry_rejects_duplicate_and_unknown_but_lists_capabilities() -> None:
    reg = PluginRegistry()
    reg.register(_plugin("a"))
    with pytest.raises(ValueError, match="重复"):
        reg.register(_plugin("a"))
    assert reg.for_metric("faithfulness")[0].plugin_id == "a"
    with pytest.raises(KeyError, match="未知"):
        reg.get("missing")


def test_regex_pii_plugin_is_registered_and_preserves_version(monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_PII_BACKEND", "regex")
    for name in ("OPENKB_EVAL_RAGAS_ENABLED", "OPENKB_EVAL_HHEM_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    registry = build_plugins()
    plugin = pii_from_registry(registry)
    assert plugin is not None
    assert plugin.plugin_id == "pii.regex"
    assert plugin.plugin_kind == "pii_detector"
    assert plugin.version
    assert "pii_leak_events" in plugin.metric_codes
    assert metric_backends_from_registry(registry) == {}


def test_multiple_metric_backends_for_same_code_are_rejected() -> None:
    reg = PluginRegistry()
    reg.register(_plugin("a"))
    reg.register(_plugin("b"))
    with pytest.raises(ValueError, match="多个插件后端"):
        metric_backends_from_registry(reg)


def test_ragas_plugin_maps_values_to_existing_metric_result() -> None:
    class FakeMetric:
        async def ascore(self, **kwargs):
            return SimpleNamespace(value=0.75)

    plugin = object.__new__(RagasMetricBackend)
    plugin._metrics = {"faithfulness": FakeMetric()}
    plugin.version = "0.4.4"
    plugin.model = "fake-model"
    plugin.embedding_model = "fake-embed"
    plugin._config_hash = "abc"
    plugin.metric_codes = ("faithfulness",)
    result = plugin.compute("faithfulness", [_sample()])
    assert result.metric_code == "faithfulness"
    assert result.value == pytest.approx(0.75)
    assert result.backend.value == "llm_judge"
    assert result.detail["plugin_provenance"]["plugin_id"] == "ragas"


def test_hhem_plugin_uses_context_and_marks_missing_context_na() -> None:
    plugin = object.__new__(HhemFaithfulnessBackend)
    plugin.version = "hhem-test"
    plugin.model_dir = Path("model")
    plugin._config_hash = "abc"
    plugin.model = object()
    plugin._score = lambda premise, hypothesis: 0.25 if "上下文" in premise else 0.0
    result = plugin.compute("faithfulness", [
        _sample(), _sample(case_id="c2", context_verified=False),
    ])
    assert result.metric_code == "faithfulness"
    assert result.value == pytest.approx(0.25)
    assert result.sample_size == 1
    assert result.detail["plugin_provenance"]["plugin_id"] == "hhem"


def test_hhem_load_failure_degrades_to_na_without_aborting_other_backends(monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_HHEM_ENABLED", "1")
    monkeypatch.setenv("OPENKB_EVAL_FAITHFULNESS_BACKEND", "hhem")
    monkeypatch.setenv("OPENKB_EVAL_HHEM_MODEL_DIR", r"D:\missing\hhem-model")
    monkeypatch.delenv("OPENKB_EVAL_RAGAS_ENABLED", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_PII_BACKEND", raising=False)
    registry = build_plugins({})
    backend = metric_backends_from_registry(registry)["faithfulness"]
    assert backend.plugin_id == "hhem"
    assert backend.version == "unavailable"
    assert backend.health().ok is False
    result = backend.compute("faithfulness", [_sample()])
    assert result.metric_code == "faithfulness"
    assert result.value is None
    assert "插件加载失败" in (result.na_reason or "")
    assert result.detail["plugin_load_failed"] is True
    assert result.detail["plugin_provenance"]["plugin_id"] == "hhem"


def test_pii_load_failure_is_registered_as_explicit_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_PII_BACKEND", "gliner")
    monkeypatch.setenv("OPENKB_EVAL_PII_GLINER_MODEL_DIR", r"D:\missing\gliner-model")
    monkeypatch.delenv("OPENKB_EVAL_HHEM_ENABLED", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_RAGAS_ENABLED", raising=False)
    plugin = pii_from_registry(build_plugins({}))
    assert plugin is not None
    assert plugin.version == "unavailable"
    assert plugin.plugin_id == "pii.gliner"
    assert plugin.unavailable_reason
