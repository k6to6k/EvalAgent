"""Mock 被测系统与测试装置（真实 HTTP，不依赖网络出口）。"""
from .delay_proxy import ProxyState, create_proxy
from .harness import ServerThread, free_port
from .legacy_server import (
    SHAPE_A_CONFIG,
    SHAPE_B_CONFIG,
    LegacyState,
    create_shape_a,
    create_shape_b,
)
from .probe_server import MockState, create_mock_app

__all__ = [
    "MockState", "ProxyState", "SHAPE_A_CONFIG", "SHAPE_B_CONFIG", "ServerThread",
    "LegacyState", "create_mock_app", "create_proxy", "create_shape_a", "create_shape_b",
    "free_port",
]
