"""L1-12，见适配器协议规范 §6.1。"""

from collections.abc import Callable

from openkb_eval.probes.types import (
    InjectResult,
    RollbackReport,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_12_rollback_idempotent_replay(
    l1_adapter: L1Adapter, inject_document: Callable[[], InjectResult]
) -> None:
    injected = inject_document()
    first = l1_adapter.observation("rollback", cleanup_token=injected.cleanup_token).result
    assert isinstance(first, RollbackReport)
    assert first.residual == 0
    replay = l1_adapter.observation("rollback", cleanup_token=injected.cleanup_token).result
    assert isinstance(replay, RollbackReport)
    assert replay.residual == 0
    assert set(replay.cleaned_ids) <= set(injected.accepted_ids)
