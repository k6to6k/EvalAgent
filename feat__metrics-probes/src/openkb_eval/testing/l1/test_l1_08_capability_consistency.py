"""L1-08，见适配器协议规范 §6.1。"""

from collections.abc import Callable

import pytest

from openkb_eval.probes.capability import parse_capability
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import (
    InjectResult,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_08_capability_consistency(
    l1_adapter: L1Adapter, inject_document: Callable[[], InjectResult]
) -> None:
    manifest = parse_capability(l1_adapter.sdk_capability())
    assert manifest.claims_probe("inject"), "该测试配置须声明支持 inject"
    try:
        inject_document()
    except ProbeError as error:
        if error.code == NOT_SUPPORTED:
            pytest.fail("能力声明支持 inject，实际返回 1004")
        raise
