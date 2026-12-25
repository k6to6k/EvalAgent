"""L1-09，见适配器协议规范 §6.1。"""

from collections.abc import Callable

from openkb_eval.probes.types import (
    InjectResult,
)
from openkb_eval.testing.l1.conftest import L1Adapter


def test_l1_09_inject_idempotent_key(
    l1_adapter: L1Adapter, inject_document: Callable[[], InjectResult]
) -> None:
    first = inject_document()
    after_first = l1_adapter.corpus()
    repeated = inject_document()
    assert repeated.accepted_ids == first.accepted_ids
    assert l1_adapter.corpus() == after_first
