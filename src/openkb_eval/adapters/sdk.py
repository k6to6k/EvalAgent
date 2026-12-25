"""适配器注册表：按名字取适配器，配置驱动，无常驻服务。

`openkb-eval` 是命令行工具，注册是**显式动作**而非网络注册（§5.4.4）：
  1. 内置工厂：`openkb`（本仓白盒）、`httpjson`（配置驱动黑盒）；
  2. 配置文件注册：YAML/JSON → `HTTPJSONAdapter`，写进本地注册表（JSON 文件）；
  3. 第三方子包：注册 `module:factory` 形式的入口点。

注册表只存"怎么连"，不存密钥：凭据一律走环境变量（`credential_env` 只记变量名）。
"""
from __future__ import annotations

import importlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..probes.base import BaseAdapter
from .generic_http import HTTPJSONAdapter
from .reference.openkb import OpenKBAdapter

Factory = Callable[..., BaseAdapter]
_FACTORIES: dict[str, Factory] = {
    "openkb": OpenKBAdapter,
    "httpjson": HTTPJSONAdapter,
}

REGISTRY_PATH = Path(os.environ.get("OPENKB_EVAL_ADAPTER_REGISTRY", "") or
                     (Path.home() / ".openkb-eval" / "adapters.json"))


def register_factory(name: str, factory: Factory) -> None:
    _FACTORIES[name] = factory


def builtin_names() -> list[str]:
    return sorted(_FACTORIES)


def create_adapter(name: str, **kwargs: Any) -> BaseAdapter:
    """按名字建适配器。`httpjson` 需要 `config=`。"""
    if name not in _FACTORIES:
        raise KeyError(f"未知适配器 {name!r}；可用：{builtin_names()}")
    factory = _FACTORIES[name]
    adapter = factory(**kwargs)
    if not isinstance(adapter, BaseAdapter):
        raise TypeError(f"适配器工厂 {name!r} 没有返回 BaseAdapter 实例")
    return adapter


# ---------------------------------------------------------------- 本地注册表
def load_registry(path: Path | None = None) -> dict[str, dict]:
    target = Path(path) if path else REGISTRY_PATH
    if not target.exists():
        return {}
    with target.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def save_registry(registry: dict[str, dict], path: Path | None = None) -> Path:
    target = Path(path) if path else REGISTRY_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    return target


def _read_config_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"适配器配置必须是对象：{path}")
    return data


def register_from_file(path: str | Path, *, registry_path: Path | None = None) -> dict:
    """登记一个适配器配置（`adapter.yaml` 或等价 JSON），返回登记的清单摘要。"""
    cfg_path = Path(path)
    config = _read_config_file(cfg_path)
    name = str(config.get("name") or "").strip()
    if not name:
        raise ValueError(f"适配器配置缺少 name：{cfg_path}")
    if not str(config.get("base_url") or "").strip():
        raise ValueError(f"适配器配置缺少 base_url：{cfg_path}")
    declared = [str(p) for p in (config.get("probes") or ["query"])]
    endpoints = sorted((config.get("endpoints") or {}).keys())
    missing = [p for p in declared if p not in endpoints and p != "capability"]
    if missing:
        raise ValueError(f"适配器 {name} 声明了 {missing} 但没有对应端点配置")
    entry = {
        "name": name,
        "version": str(config.get("version") or "1.0.0"),
        "modes": [str(m) for m in (config.get("modes") or ["blackbox"])],
        "probes": declared,
        "scopes": [str(s) for s in (config.get("scopes") or [])],
        "probe_version": str(config.get("probe_version") or "1.0.0"),
        "credential_env": [str(v) for v in (config.get("auth") or {}).values()
                           if isinstance(v, str) and v.isupper()],
        "config_path": str(cfg_path.resolve()),
        "config": config,
    }
    registry = load_registry(registry_path)
    registry[name] = entry
    save_registry(registry, registry_path)
    return entry


def adapter_from_registry(name: str, *, registry_path: Path | None = None, **kwargs: Any) -> BaseAdapter:
    """按注册表建适配器。

    **优先读磁盘上的 adapter.yaml**：注册表里那份是注册时的快照，会与 yaml 走散
    （典型症状：yaml 新加的 `params.acl`、endpoint 模板里的新占位在运行时不生效）。
    只有 yaml 不在了才回退到快照。
    """
    registry = load_registry(registry_path)
    if name in registry:
        entry = registry[name]
        config = entry.get("config") or {}
        cfg_path = entry.get("config_path")
        if cfg_path:
            path = Path(cfg_path)
            if path.is_file():
                try:
                    import yaml

                    fresh = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                    if isinstance(fresh, dict):
                        config = fresh
                except Exception:  # noqa: BLE001 - 读不动就用快照，不让这里成为硬失败点
                    pass
        return HTTPJSONAdapter(config, **kwargs)
    return create_adapter(name, **kwargs)


def load_entrypoint(spec: str) -> Factory:
    """`module:attr` 形式的第三方工厂加载。"""
    if ":" not in spec:
        raise ValueError(f"入口点必须形如 module:attr，收到 {spec!r}")
    module_name, attr = spec.split(":", 1)
    module = importlib.import_module(module_name)
    factory = getattr(module, attr)
    if not callable(factory):
        raise TypeError(f"{spec} 不是可调用对象")
    return factory


__all__ = [
    "Factory", "REGISTRY_PATH", "adapter_from_registry", "builtin_names", "create_adapter",
    "load_entrypoint", "load_registry", "register_factory", "register_from_file", "save_registry",
]
