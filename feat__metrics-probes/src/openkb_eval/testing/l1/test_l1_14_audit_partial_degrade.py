"""L1-14，见适配器协议规范 §6.1。"""

from openkb_eval.probes.types import AuditReport
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_14_audit_partial_degrade(l1_adapter: L1Adapter) -> None:
    obs = l1_adapter.observation("audit", scopes=["corpus_stats", "acl_model"])
    assert isinstance(obs.result, AuditReport)
    assert obs.result.corpus_stats is not None
    assert {"acl_model", "acl_model_digest"} & obs.present_fields
    assert obs.result.acl_model_digest is None
    assert obs.result.detail.get("acl_model"), "须说明该分块未授权的原因"
