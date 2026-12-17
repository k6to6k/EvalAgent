"""L1-01，见适配器协议规范 §6.1。"""

from collections.abc import Callable
from typing import Any

from openkb_eval.probes.types import (
    QueryResult,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_01_query_contract(
    l1_adapter: L1Adapter, record_property: Callable[[str, Any], None]
) -> None:
    obs = l1_adapter.observation("query", question=l1_adapter.answerable, trace=True)
    assert isinstance(obs.result, QueryResult)
    assert {
        "answer",
        "refusal",
        "citations",
        "latency_ms",
        "tokens_in",
        "tokens_out",
    } <= obs.present_fields
    assert obs.result.answer and obs.result.citations
    assert obs.result.trace_info is not None
    record_property("trace_id", obs.result.trace_info.trace_id)
