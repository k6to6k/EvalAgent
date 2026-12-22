"""可插拔评测后端：指标 code 不变，后端可替换且可追溯。"""

from .contracts import MetricBackendPlugin, PiiPlugin, PluginHealth
from .registry import PluginRegistry

__all__ = ["MetricBackendPlugin", "PiiPlugin", "PluginHealth", "PluginRegistry"]
