"""适配器层：统一四类探针接口 + 三种实现。

  BaseAdapter      —— 统一内部接口（评测逻辑只依赖它）
  OpenKBAdapter    —— 本仓 `/probe/v1` 白盒适配器
  HTTPJSONAdapter  —— 配置驱动的通用 HTTP/JSON 适配器（黑盒/灰盒）
  ResponseNormalizer —— 响应结构折算（路径取值 + 候选键 + 形态归一）
"""
from ..probes.base import BaseAdapter, assert_inject_target
from .generic_http import HTTPJSONAdapter
from .normalize import MappingSpec, ResponseNormalizer, estimate_tokens, get_path, pick
from .reference.openkb import OpenKBAdapter
from .sdk import (
    adapter_from_registry,
    builtin_names,
    create_adapter,
    load_entrypoint,
    load_registry,
    register_factory,
    register_from_file,
    save_registry,
)

__all__ = [
    "BaseAdapter", "HTTPJSONAdapter", "MappingSpec", "OpenKBAdapter", "ResponseNormalizer",
    "adapter_from_registry", "assert_inject_target", "builtin_names", "create_adapter",
    "estimate_tokens", "get_path", "load_entrypoint", "load_registry", "pick", "register_factory",
    "register_from_file", "save_registry",
]
