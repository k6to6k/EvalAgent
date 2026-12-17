"""L1-10，见适配器协议规范 §6.1。"""

from collections.abc import Callable

import pytest

from openkb_eval.probes.errors import AUTH_FAILED, ProbeError
from openkb_eval.probes.types import (
    InjectResult,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_10_inject_token_required(
    l1_adapter: L1Adapter, checked_inject: Callable[..., InjectResult]
) -> None:
    before = l1_adapter.corpus()
    for options in ({}, {"auth_token": "invalid-" + l1_adapter.label}):
        with pytest.raises(ProbeError) as error:
            checked_inject(**options)
        assert error.value.code == AUTH_FAILED
        assert l1_adapter.corpus() == before
