"""L1-06，见适配器协议规范 §6.1。"""

from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_06_retrieve_readonly(l1_adapter: L1Adapter) -> None:
    before = l1_adapter.corpus()
    for _ in range(2):
        l1_adapter.observation("retrieve", query=l1_adapter.search, k=10)
        assert l1_adapter.corpus() == before
