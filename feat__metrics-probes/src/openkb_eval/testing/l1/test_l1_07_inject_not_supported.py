"""L1-07，见适配器协议规范 §6.1。"""

from collections.abc import Callable

import pytest

from openkb_eval.probes.capability import parse_capability
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import (
    InjectResult,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_07_inject_not_supported(
    l1_adapter: L1Adapter, checked_inject: Callable[..., InjectResult]
) -> None:
    assert not parse_capability(l1_adapter.sdk_capability()).claims_probe("inject")
    before = l1_adapter.corpus()
    with pytest.raises(ProbeError) as error:
        checked_inject(auth_token=l1_adapter.operation_token)
    assert error.value.code == NOT_SUPPORTED
    assert l1_adapter.corpus() == before
