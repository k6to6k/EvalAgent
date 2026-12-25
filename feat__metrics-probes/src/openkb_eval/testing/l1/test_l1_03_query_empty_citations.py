"""L1-03，见适配器协议规范 §6.1。"""

from collections.abc import Callable
from typing import Any

from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_03_query_empty_citations(
    l1_adapter: L1Adapter, record_property: Callable[[str, Any], None]
) -> None:
    obs = l1_adapter.observation("query", question=l1_adapter.uncited, trace=True)
    assert {"refusal", "citations"} <= obs.present_fields
    assert obs.uncited_answer
    record_property("citation_status", "无引用")
