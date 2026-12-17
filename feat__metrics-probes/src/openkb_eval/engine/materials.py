"""执行侧材料凭证。凭证绑定实际探针响应，不能由题目gold代替。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from openkb_eval.metrics.answer_inputs import AnswerSample
from openkb_eval.probes.types import QueryResult
from openkb_eval.probes.validation import ProbeObservation


@dataclass(frozen=True)
class GenerationContext:
    text: str
    query_payload_digest: str
    trace_id: str
    source_ref: str

    def bind(self, sample: AnswerSample, observation: ProbeObservation) -> AnswerSample:
        response = observation.result
        if (
            not isinstance(self.text, str)
            or not isinstance(response, QueryResult)
            or not self.source_ref.strip()
            or not self.trace_id
            or not response.trace_info
            or self.trace_id != response.trace_info.trace_id
            or self.query_payload_digest != observation.payload_digest
        ):
            raise ValueError("实际生成上下文未绑定本次query响应和trace")
        return replace(sample, context_snapshot=self.text, context_verified=True)


@dataclass(frozen=True)
class AuditSnapshot:
    scope: str
    snapshot_at: datetime
    page_digests: tuple[str, ...]
    source_ref: str

    def verify(self, scope: str, pages: list[ProbeObservation]) -> datetime:
        if (
            self.scope != scope
            or not self.source_ref.strip()
            or self.snapshot_at.tzinfo is None
            or self.page_digests != tuple(p.payload_digest for p in pages)
        ):
            raise ValueError("审计快照凭证未绑定本轮全部分页")
        return self.snapshot_at
