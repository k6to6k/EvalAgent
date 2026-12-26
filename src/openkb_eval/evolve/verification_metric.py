"""Evolution 使用的 Metric 适配契约。发布结果由可信 Metric 提供器读回。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from openkb_eval.agent_core.models import DatasetRef, MetricResultStatus

_NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _VerificationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class VerificationScope(_VerificationModel):
    target_id: _NonBlank
    adapter_id: _NonBlank
    track: _NonBlank
    datasets: tuple[DatasetRef, ...] = Field(min_length=1)
    sampling_ref: _NonBlank

    @field_validator("datasets")
    @classmethod
    def _exact_datasets(cls, datasets: tuple[DatasetRef, ...]) -> tuple[DatasetRef, ...]:
        seen: set[str] = set()
        for ref in datasets:
            if (
                not ref.dataset_id.strip() or ref.dataset_id != ref.dataset_id.strip()
                or not ref.dataset_version.strip() or ref.dataset_version != ref.dataset_version.strip()
                or ref.dataset_id in seen or ref.dataset_version.lower() in {"latest", "*"}
            ):
                raise ValueError("复测题库需使用唯一标识和确切版本")
            seen.add(ref.dataset_id)
        return tuple(sorted(datasets, key=lambda ref: ref.dataset_id))


class VerificationMetricResult(_VerificationModel):
    metric_id: _NonBlank
    metric_version: _NonBlank
    unit: _NonBlank
    status: MetricResultStatus
    value: Annotated[FiniteFloat, Field(strict=True)] | None = None
    sample_size: Annotated[int, Field(ge=0, strict=True)] | None = None
    result_ref: _NonBlank | None = None
    reason: _NonBlank | None = None
    dataset_id: _NonBlank | None = None
    ci_lower: FiniteFloat | None = None
    ci_upper: FiniteFloat | None = None
    source_status: str | None = None
    eligible_by_sample_size: bool | None = None

    @model_validator(mode="after")
    def _check_result(self) -> VerificationMetricResult:
        if (self.ci_lower is None) != (self.ci_upper is None) or (
            self.ci_lower is not None and self.ci_lower > self.ci_upper
        ):
            raise ValueError("复测区间必须成对提供且有序")
        if self.status is MetricResultStatus.MEASURABLE:
            if self.value is None or self.result_ref is None or self.sample_size == 0:
                raise ValueError("可测指标需要权威结果引用和有效值")
        else:
            if self.reason is None:
                raise ValueError("不可用的指标状态需要说明原因")
            if self.status in (MetricResultStatus.N_A, MetricResultStatus.FAILED) and self.value is not None:
                raise ValueError("不可测或失败指标不得携带分数")
        return self


class RetestBinding(_VerificationModel):
    proposal_ref: _NonBlank
    cycle_id: _NonBlank
    request_id: _NonBlank


class VerificationMetricBatch(_VerificationModel):
    """已经发布的批次快照。未完成的任务由查询方返回 None。"""

    task_id: _NonBlank
    batch_id: _NonBlank
    scope: VerificationScope
    system_version: _NonBlank
    measured_at: AwareDatetime
    metrics: tuple[VerificationMetricResult, ...] = Field(min_length=1)
    is_mock: StrictBool
    retest: RetestBinding | None = None

    @field_validator("measured_at")
    @classmethod
    def _utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @field_validator("metrics")
    @classmethod
    def _unique_metrics(cls, values: tuple[VerificationMetricResult, ...]) -> tuple[VerificationMetricResult, ...]:
        if len({value.metric_id for value in values}) != len(values):
            raise ValueError("同一批次的指标标识不得重复")
        return tuple(sorted(values, key=lambda value: value.metric_id))

    @property
    def by_metric(self) -> dict[str, VerificationMetricResult]:
        return {item.metric_id: item for item in self.metrics}


class GainThreshold(_VerificationModel):
    metric_id: _NonBlank
    direction: Literal["increase", "decrease"]
    min_delta: Annotated[FiniteFloat, Field(ge=0, strict=True)]


class EvolutionSettings(Protocol):
    """A 侧 AgentSettings.evolution 的配置字段。"""

    observation_periods: int
    on_gain_missed: str
    auto_rollback: bool


class VerificationGainPolicy(_VerificationModel):
    """授权人锁定的收益判定规则，差值使用基线指标的单位。"""

    thresholds: tuple[GainThreshold, ...] = Field(min_length=1)
    observation_periods: Annotated[int, Field(ge=2, strict=True)] = 2
    on_gain_missed: Literal["mark_ineffective"] = "mark_ineffective"
    auto_rollback: StrictBool = False

    @classmethod
    def from_settings(
        cls, settings: EvolutionSettings, thresholds: tuple[GainThreshold, ...],
    ) -> VerificationGainPolicy:
        return cls.model_validate({
            "thresholds": thresholds,
            "observation_periods": settings.observation_periods,
            "on_gain_missed": settings.on_gain_missed,
            "auto_rollback": settings.auto_rollback,
        })

    @field_validator("thresholds")
    @classmethod
    def _unique_thresholds(cls, values: tuple[GainThreshold, ...]) -> tuple[GainThreshold, ...]:
        if len({item.metric_id for item in values}) != len(values):
            raise ValueError("同一指标只可指定一个收益阈值")
        return tuple(sorted(values, key=lambda item: item.metric_id))


class VerificationPlan(_VerificationModel):
    baseline: VerificationMetricBatch
    metric_ids: tuple[_NonBlank, ...] = Field(min_length=1)
    gain_policy: VerificationGainPolicy | None = None

    @field_validator("metric_ids")
    @classmethod
    def _unique_metric_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("复测指标不得重复")
        return tuple(sorted(values))

    @model_validator(mode="after")
    def _validate_gain_metrics(self) -> VerificationPlan:
        if self.gain_policy is not None and not {
            item.metric_id for item in self.gain_policy.thresholds
        }.issubset(self.metric_ids):
            raise ValueError("收益阈值须对应本方案的复测指标")
        return self


class VerificationCycle(_VerificationModel):
    cycle_id: _NonBlank
    starts_at: AwareDatetime
    ends_at: AwareDatetime

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _utc_times(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _check_window(self) -> VerificationCycle:
        if self.starts_at >= self.ends_at:
            raise ValueError("评测周期的结束时间需晚于开始时间")
        return self


class VerificationRequest(_VerificationModel):
    """提交及查询复测的本地参数，原请求与已知任务 ID 都可用于查证。"""

    binding: RetestBinding
    cycle: VerificationCycle
    requested_at: AwareDatetime
    scope: VerificationScope
    system_version: _NonBlank
    source_task_id: _NonBlank
    source_batch_id: _NonBlank
    metric_versions: dict[str, str]
    is_mock: StrictBool
    task_id: _NonBlank | None = None
