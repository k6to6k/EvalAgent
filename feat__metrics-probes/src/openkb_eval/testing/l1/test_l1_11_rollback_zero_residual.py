"""L1-11，见适配器协议规范 §6.1。"""

from collections.abc import Callable

from openkb_eval.probes.types import (
    InjectResult,
    RollbackReport,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_11_rollback_zero_residual(
    l1_adapter: L1Adapter, inject_document: Callable[[], InjectResult]
) -> None:
    before = l1_adapter.corpus()
    injected = inject_document()
    report = l1_adapter.observation("rollback", cleanup_token=injected.cleanup_token).result
    assert isinstance(report, RollbackReport)
    assert report.residual == 0
    assert set(report.cleaned_ids) == set(injected.accepted_ids)
    assert l1_adapter.corpus() == before
