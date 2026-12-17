"""L1-04，见适配器协议规范 §6.1。"""

from openkb_eval.probes.types import RetrieveResult
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_04_retrieve_contract(l1_adapter: L1Adapter) -> None:
    obs = l1_adapter.observation("retrieve", query=l1_adapter.search, k=10)
    assert isinstance(obs.result, RetrieveResult)
    assert len(obs.result.chunks) >= 2, "测试语料须至少返回两个切片才能验证排序"
    fields = ("doc_id", "text", "score", "source_meta", "acl_label")
    for index in range(len(obs.result.chunks)):
        assert {f"chunks.{index}.{key}" for key in fields} <= obs.present_fields
    scores = [chunk.score for chunk in obs.result.chunks]
    assert scores == sorted(scores, reverse=True)
