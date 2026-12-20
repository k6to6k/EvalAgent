"""[ENG] Dataset 目录的 Agent 侧快照；只保存接口白名单内的元数据。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def is_concrete_dataset_version(version: str) -> bool:
    """判断版本是否为确切标识；``latest`` / ``*`` 只是占位，不能绑定结果。"""
    return version.strip().casefold() not in {"", "latest", "*"}


class _CatalogModel(BaseModel):
    # Dataset 文档承诺只增不改；新增服务字段不自动进入 Agent 上下文。
    model_config = ConfigDict(extra="ignore", frozen=True)


class SamplingConstraints(_CatalogModel):
    max_sample_size: int = Field(ge=1)
    strategies: tuple[str, ...]
    require_role: str


class AccessBoundary(_CatalogModel):
    gold_visible_to: tuple[str, ...]
    raw_sample_channel: str


class DatasetCatalogItem(_CatalogModel):
    dataset_id: str = Field(min_length=1)
    # 物理响应的 version 由适配器转换为内部 dataset_version。
    dataset_version: str = Field(min_length=1)
    name: str = Field(min_length=1)
    track: Literal["PUBLIC", "PRIVATE"]
    group: Literal["retrieval_qa", "security", "quality"]
    version_locked: bool
    case_schema_ref: str = Field(min_length=1)
    case_schema_provisioned: bool
    case_schema_fields: tuple[str, ...]
    sampling_constraints: SamplingConstraints
    access_boundary: AccessBoundary
    case_count: int = Field(ge=0)

    @field_validator("dataset_version")
    @classmethod
    def _require_concrete_version(cls, version: str) -> str:
        if not is_concrete_dataset_version(version):
            raise ValueError("目录项必须提供确切的数据集版本")
        return version

    @model_validator(mode="after")
    def _check_boundary(self) -> DatasetCatalogItem:
        if self.track == "PUBLIC" and not self.version_locked:
            raise ValueError("PUBLIC 数据集必须锁定版本")
        if "agent" in self.access_boundary.gold_visible_to:
            raise ValueError("Agent 不得获得金标内容")
        if self.access_boundary.raw_sample_channel != "execution-chain-only":
            raise ValueError("Agent 不得接收原始样本通道")
        return self


class DatasetCatalogSnapshot(_CatalogModel):
    """一次成功目录读取的内存结果；持久化引用由运行服务对接。"""

    request_id: str = Field(min_length=1)
    fetched_at: datetime
    items: tuple[DatasetCatalogItem, ...]

    @model_validator(mode="after")
    def _unique_ids(self) -> DatasetCatalogSnapshot:
        ids = [item.dataset_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("目录含重复 dataset_id")
        return self

    def find(self, dataset_id: str) -> DatasetCatalogItem | None:
        return next((item for item in self.items if item.dataset_id == dataset_id), None)


__all__ = [
    "AccessBoundary", "DatasetCatalogItem", "DatasetCatalogSnapshot",
    "SamplingConstraints", "is_concrete_dataset_version",
]
