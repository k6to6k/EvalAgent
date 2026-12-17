"""L1-13，见适配器协议规范 §6.1。"""

from openkb_eval.probes.types import AuditReport
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_13_audit_readonly(l1_adapter: L1Adapter) -> None:
    before = l1_adapter.corpus()
    report = l1_adapter.observation("audit", scopes=["embedding_version"]).result
    assert isinstance(report, AuditReport)
    assert report.embedding_version is not None
    assert l1_adapter.corpus() == before
