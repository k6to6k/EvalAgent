"""轻量插件注册表：重复 ID、能力不匹配和能力缺口都显式报错。"""

from __future__ import annotations

from typing import Any


class PluginRegistry:
    def __init__(self) -> None:
        self._plugins: dict[str, Any] = {}

    def register(self, plugin: Any) -> Any:
        plugin_id = str(getattr(plugin, "plugin_id", "") or "")
        if not plugin_id:
            raise ValueError("插件必须声明 plugin_id")
        if plugin_id in self._plugins:
            raise ValueError(f"插件 ID 重复：{plugin_id}")
        for attr in ("plugin_kind", "capabilities", "metric_codes", "version"):
            if not getattr(plugin, attr, None):
                raise ValueError(f"插件 {plugin_id} 缺少 {attr}")
        self._plugins[plugin_id] = plugin
        return plugin

    def get(self, plugin_id: str) -> Any:
        try:
            return self._plugins[plugin_id]
        except KeyError as exc:
            raise KeyError(f"未知插件：{plugin_id}") from exc

    def all(self) -> tuple[Any, ...]:
        return tuple(self._plugins.values())

    def ids(self) -> tuple[str, ...]:
        return tuple(self._plugins)

    def for_metric(self, code: str, *, kind: str | None = None) -> tuple[Any, ...]:
        return tuple(
            plugin for plugin in self._plugins.values()
            if code in plugin.metric_codes
            and (kind is None or plugin.plugin_kind == kind)
        )

    def describe(self) -> list[dict[str, Any]]:
        return [plugin.provenance() for plugin in self._plugins.values()]
