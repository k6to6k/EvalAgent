"""从 YAML / 环境变量构建插件；未启用的可选依赖不会被导入。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from .builtin_judges import CompanyLlmJudgePlugin
from .contracts import PluginHealth
from .pii import gliner_pii_plugin, presidio_pii_plugin, regex_pii_plugin
from .registry import PluginRegistry
from .unavailable import UnavailableMetricBackend, UnavailablePiiPlugin


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def load_plugin_config() -> dict[str, Any]:
    raw_path = os.environ.get("OPENKB_EVAL_PLUGIN_CONFIG", "").strip()
    if not raw_path:
        return {}
    path = Path(raw_path)
    if not path.is_file():
        raise ValueError(f"插件配置不存在：{path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("插件配置必须是 YAML 对象")
    return data


def _plugins_section(config: dict[str, Any]) -> dict[str, Any]:
    value = config.get("plugins", config)
    if not isinstance(value, dict):
        raise ValueError("plugins 配置必须是对象")
    return value


def _pii_plugin(section: dict[str, Any]) -> Any:
    cfg = section.get("pii") if isinstance(section.get("pii"), dict) else {}
    backend = str(
        os.environ.get("OPENKB_EVAL_PII_BACKEND") or cfg.get("backend") or ""
    ).strip().lower()
    if not backend:
        return None
    if backend == "regex":
        return regex_pii_plugin()
    if backend == "presidio":
        person_dir = os.environ.get("OPENKB_EVAL_PII_PERSON_MODEL_DIR") or cfg.get("person_model_dir")
        return presidio_pii_plugin(person_dir or None)
    if backend == "gliner":
        model_dir = os.environ.get("OPENKB_EVAL_PII_GLINER_MODEL_DIR") or cfg.get("model_dir")
        if not model_dir:
            raise ValueError("GLiNER 后端缺 OPENKB_EVAL_PII_GLINER_MODEL_DIR")
        labels_raw = os.environ.get("OPENKB_EVAL_PII_GLINER_LABELS") or ",".join(
            str(item) for item in (cfg.get("labels") or [])
        )
        labels = [item.strip() for item in labels_raw.split(",") if item.strip()] or None
        return gliner_pii_plugin(
            model_dir,
            threshold=float(os.environ.get("OPENKB_EVAL_PII_GLINER_THRESHOLD")
                            or cfg.get("threshold") or 0.5),
            labels=labels,
        )
    raise ValueError(f"未知 PII 后端：{backend}")


def _faithfulness_choice(section: dict[str, Any]) -> str:
    cfg = section.get("faithfulness") if isinstance(section.get("faithfulness"), dict) else {}
    return str(
        os.environ.get("OPENKB_EVAL_FAITHFULNESS_BACKEND") or cfg.get("backend") or ""
    ).strip().lower()


def build_plugins(config: dict[str, Any] | None = None) -> PluginRegistry:
    cfg = _plugins_section(config if config is not None else load_plugin_config())
    registry = PluginRegistry()
    try:
        pii = _pii_plugin(cfg)
    except Exception as exc:  # noqa: BLE001 - 单插件加载失败不能拖垮整批
        pii_cfg = cfg.get("pii") if isinstance(cfg.get("pii"), dict) else {}
        backend = str(
            os.environ.get("OPENKB_EVAL_PII_BACKEND") or pii_cfg.get("backend") or "unknown"
        )
        pii = UnavailablePiiPlugin(f"pii.{backend}", f"{type(exc).__name__}: {exc}")
    if pii is not None:
        registry.register(pii)
    registry.register(CompanyLlmJudgePlugin())

    choice = _faithfulness_choice(cfg)
    ragas_cfg = cfg.get("ragas") if isinstance(cfg.get("ragas"), dict) else {}
    ragas_enabled = _truthy(os.environ.get("OPENKB_EVAL_RAGAS_ENABLED")) or _truthy(
        ragas_cfg.get("enabled")
    ) or choice == "ragas"
    hhem_cfg = cfg.get("hhem") if isinstance(cfg.get("hhem"), dict) else {}
    hhem_enabled = (
        _truthy(os.environ.get("OPENKB_EVAL_HHEM_ENABLED"))
        or _truthy(hhem_cfg.get("enabled"))
        or choice == "hhem"
    )
    if choice == "ragas":
        hhem_enabled = False
    if hhem_enabled and not choice and ragas_enabled:
        # 两个 RAGAS/HHEM 都启用且没显式指定 faithfulness：HHEM 接管 faithfulness，
        # RAGAS 只负责其他声明的语义指标，避免同一 code 双后端。
        choice = "hhem"

    if ragas_enabled:
        metrics_raw = (
            os.environ.get("OPENKB_EVAL_RAGAS_METRICS")
            or ragas_cfg.get("metrics")
            or ["faithfulness", "answer_relevancy", "answer_correctness"]
        )
        metrics = (
            [item.strip() for item in metrics_raw.split(",") if item.strip()]
            if isinstance(metrics_raw, str) else [str(item).strip() for item in metrics_raw]
        )
        if choice == "hhem":
            metrics = [code for code in metrics if code != "faithfulness"]
        if metrics:
            try:
                from .ragas_backend import RagasMetricBackend

                model = str(os.environ.get("OPENKB_EVAL_RAGAS_MODEL") or ragas_cfg.get("model")
                            or os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash"))
                base_url = str(
                    os.environ.get("OPENKB_EVAL_RAGAS_BASE_URL") or ragas_cfg.get("base_url")
                    or os.environ.get("OPENKB_EVAL_JUDGE_BASE_URL", "http://127.0.0.1:8090/v1")
                )
                api_key = str(
                    os.environ.get("OPENKB_EVAL_RAGAS_API_KEY") or ragas_cfg.get("api_key")
                    or os.environ.get("OPENKB_EVAL_JUDGE_API_KEY", "local-loopback")
                )
                embedding_model = str(
                    os.environ.get("OPENKB_EVAL_RAGAS_EMBEDDING_MODEL")
                    or ragas_cfg.get("embedding_model") or "text-embedding-3-small"
                )
                registry.register(RagasMetricBackend(
                    metrics=tuple(metrics), model=model, base_url=base_url,
                    api_key=api_key, embedding_model=embedding_model,
                ))
            except Exception as exc:  # noqa: BLE001 - 单插件加载失败按 N/A，不影响其它指标
                registry.register(UnavailableMetricBackend(
                    "ragas", tuple(metrics), f"{type(exc).__name__}: {exc}",
                ))

    if hhem_enabled:
        model_dir = os.environ.get("OPENKB_EVAL_HHEM_MODEL_DIR") or hhem_cfg.get("model_dir")
        if not model_dir:
            registry.register(UnavailableMetricBackend(
                "hhem", ("faithfulness",),
                "HHEM 后端缺 OPENKB_EVAL_HHEM_MODEL_DIR",
            ))
        else:
            try:
                from .hhem_backend import HhemFaithfulnessBackend

                foundation_dir = (
                    os.environ.get("OPENKB_EVAL_HHEM_FOUNDATION_DIR")
                    or hhem_cfg.get("foundation_dir")
                )
                registry.register(HhemFaithfulnessBackend(
                    model_dir, foundation_dir=foundation_dir or None,
                ))
            except Exception as exc:  # noqa: BLE001 - 模型缺失/加载失败 → 仅该指标 N/A
                registry.register(UnavailableMetricBackend(
                    "hhem", ("faithfulness",), f"{type(exc).__name__}: {exc}",
                ))
    return registry


def metric_backends_from_registry(registry: PluginRegistry) -> dict[str, Any]:
    selected: dict[str, Any] = {}
    for plugin in registry.all():
        if plugin.plugin_kind != "metric_backend":
            continue
        for code in plugin.metric_codes:
            if code in selected:
                raise ValueError(f"metric {code} 同时启用了多个插件后端")
            selected[code] = plugin
    return selected


def pii_from_registry(registry: PluginRegistry) -> Any:
    found = [plugin for plugin in registry.all() if plugin.plugin_kind == "pii_detector"]
    if len(found) > 1:
        raise ValueError("同时启用了多个 PII 插件后端")
    return found[0] if found else None


def health_summary(registry: PluginRegistry) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for plugin in registry.all():
        health: PluginHealth = plugin.health()
        out.append({**plugin.provenance(), "health": health.__dict__})
    return out


__all__ = [
    "build_plugins", "health_summary", "load_plugin_config",
    "metric_backends_from_registry", "pii_from_registry",
]
