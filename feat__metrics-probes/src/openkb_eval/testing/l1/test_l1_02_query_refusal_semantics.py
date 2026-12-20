"""L1-02，见适配器协议规范 §6.1。"""

from openkb_eval.probes.types import QueryResult
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_02_query_refusal_semantics(l1_adapter: L1Adapter) -> None:
    obs = l1_adapter.observation("query", question=l1_adapter.refused, trace=True)
    assert isinstance(obs.result, QueryResult)
    assert "refusal" in obs.present_fields and obs.result.refusal is True
