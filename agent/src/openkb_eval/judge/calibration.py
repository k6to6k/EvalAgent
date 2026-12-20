"""裁判校准状态：锚定集控制带与 IAA 校准，防裁判漂移。

权威文档 §8.2 风险表（REQ-RISK）：「裁判漂移导致指标失真」→ 对策为
「canary 控制带 + IAA 校准 + PPI 区间」。§3.2.9 要求裁判版本与提示词版本
随报告冻结，跨版本结果不可比。

本模块定义裁判校准的可回滚状态（:class:`JudgeCalibration`）与读写
（:func:`load_calibration` / :func:`dump_calibration`）。校准状态存于 JSON
文件，由 :class:`JudgeCalibrationExecutor` 作为真实变更对象操作。

校准状态字段：
    - ``judge_version``：裁判模型版本（报告中冻结）
    - ``prompt_version``：裁判提示词版本（报告中冻结）
    - ``canary_band``：canary 锚定集控制带 ``{lower, upper}``，越界即判漂移
    - ``iaa_kappa``：IAA 一致性校准 κ 值（测试集声明的 IAA κ）
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CanaryBand(BaseModel):
    """canary 锚定集控制带上下界。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lower: float
    upper: float

    @model_validator(mode="after")
    def _validate(self) -> CanaryBand:
        if self.lower > self.upper:
            raise ValueError("canary 控制带下界不能大于上界")
        return self


class JudgeCalibration(BaseModel):
    """裁判校准的可回滚状态。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    judge_version: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    canary_band: CanaryBand
    iaa_kappa: float | None = None

    @model_validator(mode="after")
    def _validate_kappa(self) -> JudgeCalibration:
        if self.iaa_kappa is not None and not -1.0 <= self.iaa_kappa <= 1.0:
            raise ValueError("IAA κ 须在 [-1, 1] 区间")
        return self


def load_calibration(path: str | Path) -> JudgeCalibration:
    """从 JSON 文件读回校准状态。"""
    calibration_path = Path(path)
    if not calibration_path.is_file():
        raise FileNotFoundError(f"裁判校准文件不存在: {calibration_path}")
    data: Any = json.loads(calibration_path.read_text(encoding="utf-8"))
    return JudgeCalibration.model_validate(data)


def dump_calibration(calibration: JudgeCalibration, path: str | Path) -> None:
    """把校准状态写为 JSON。"""
    Path(path).write_text(
        calibration.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )


def calibration_to_dict(calibration: JudgeCalibration) -> dict[str, Any]:
    """转成可做版本摘要的 dict（供执行器 ``read_state`` 使用）。"""
    return calibration.model_dump(mode="json")


def calibration_from_dict(data: dict[str, Any]) -> JudgeCalibration:
    """从 dict 反序列化（供执行器 ``write_state`` 使用）。"""
    return JudgeCalibration.model_validate(data)


__all__ = [
    "CanaryBand",
    "JudgeCalibration",
    "calibration_from_dict",
    "calibration_to_dict",
    "dump_calibration",
    "load_calibration",
]
