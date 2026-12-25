import random
from unittest.mock import Mock

import pytest

from openkb_eval.adapters.generic_http import _RawCaller
from openkb_eval.core.errors import InternalFailure
from openkb_eval.probes.transport import ProbeTransport, RetryPolicy, TimeoutMatrix


@pytest.mark.parametrize("probe", ["inject", "rollback"])
def test_probe_transport_never_retries_write_probes(probe: str) -> None:
    transport = ProbeTransport(
        "http://127.0.0.1:9", retry=RetryPolicy(max_retries=3, jitter=0.0),
        sleep=lambda _: None,
    )
    transport.send_once = Mock(side_effect=InternalFailure("boom", probe_name=probe))
    with pytest.raises(InternalFailure):
        transport.send(probe, "POST", f"/probe/v1/{probe}", {})
    assert transport.send_once.call_count == 1
    assert transport.retry_log == []


def test_probe_transport_still_retries_read_probes() -> None:
    transport = ProbeTransport(
        "http://127.0.0.1:9", retry=RetryPolicy(max_retries=3, jitter=0.0),
        sleep=lambda _: None,
    )
    transport.send_once = Mock(side_effect=InternalFailure("boom", probe_name="query"))
    with pytest.raises(InternalFailure):
        transport.send("query", "POST", "/probe/v1/query", {})
    assert transport.send_once.call_count == 4


@pytest.mark.parametrize("probe", ["inject", "rollback"])
def test_httpjson_adapter_raw_caller_never_retries_write_probes(probe: str) -> None:
    caller = _RawCaller(
        client=Mock(), timeouts=TimeoutMatrix(),
        retry=RetryPolicy(max_retries=3, jitter=0.0), sleep=lambda _: None,
        rng=random.Random(0),
    )
    caller._once = Mock(side_effect=InternalFailure("boom", probe_name=probe))
    with pytest.raises(InternalFailure):
        caller.request(probe, "POST", "http://127.0.0.1:9/probe/v1/" + probe)
    assert caller._once.call_count == 1
    assert caller.retry_log == []
