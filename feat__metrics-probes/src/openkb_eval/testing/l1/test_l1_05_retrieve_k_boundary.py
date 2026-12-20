"""L1-05，见适配器协议规范 §6.1。"""

import pytest

from openkb_eval.probes.errors import INVALID_ARGUMENT, ProbeError
from openkb_eval.probes.types import RetrieveResult
from openkb_eval.probes.validation import unwrap_envelope
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_05_retrieve_k_boundary(l1_adapter: L1Adapter) -> None:
    for k in (1, 100):
        obs = l1_adapter.observation("retrieve", query=l1_adapter.search, k=k)
        assert isinstance(obs.result, RetrieveResult)
        assert 1 <= len(obs.result.chunks) <= k
    for k in (0, 101):
        with pytest.raises(ProbeError) as error:
            envelope = l1_adapter.call("retrieve", query=l1_adapter.search, k=k)
            unwrap_envelope("retrieve", envelope)
        assert error.value.code == INVALID_ARGUMENT
