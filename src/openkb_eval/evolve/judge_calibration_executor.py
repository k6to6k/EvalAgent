"""裁判重校准执行器：真实读写裁判校准状态，并可撤销。

权威文档 §3.4.8 的「裁判重校准」变更对象，落到裁判校准状态（:class:`JudgeCalibration`）。
执行器绑定一个校准 JSON 文件，实施时更新校准参数（裁判/提示词版本、canary 控制带、
IAA κ），撤销时回写旧参数。

``change_content`` 约定（扁平 dict，与 ``risk_policy._changed_fields`` 一致）：
    before = {"judge_version": "v1", "prompt_version": "p1",
              "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65}
    after  = {"judge_version": "v2", "prompt_version": "p2",
              "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70}

即 ``before`` / ``after`` 是校准状态的完整扁平视图，``canary_band`` 为嵌套对象。
状态模型：``read_state`` 返回校准状态 dict，``write_state`` 写回 JSON 文件。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openkb_eval.evolve.change_executor import StatefulChangeExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationRequest, ProposalLifecycleError,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.judge.calibration import (
    calibration_from_dict, calibration_to_dict, load_calibration,
)


class JudgeCalibrationExecutor(StatefulChangeExecutor):
    """绑定裁判校准 JSON，真实读写校准参数并支持撤销。"""

    def __init__(self, calibration_path: str | Path, *, target_id: str, component: str = "judge") -> None:
        self._calibration_path = Path(calibration_path)
        if not self._calibration_path.is_file():
            raise ValueError(f"裁判校准文件不存在: {self._calibration_path}")
        super().__init__(target_id=target_id, component=component, journal_path=self._calibration_path)

    # -- 状态读写 ---------------------------------------------------------

    def read_state(self) -> dict[str, Any]:
        """返回校准状态的扁平 dict 视图。"""
        return calibration_to_dict(load_calibration(self._calibration_path))

    def write_state(self, state: dict[str, Any]) -> None:
        """写回校准状态 JSON（先反序列化校验，再规范化写出）。"""
        calibration = calibration_from_dict(state)
        self._replace(calibration.model_dump_json(indent=2))

    # -- 变更校验 ---------------------------------------------------------

    def validate_change(
        self, request: ImplementationRequest, source: ProposalSubmission,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        current = self.read_state()
        # before 必须与当前状态一致（漂移检测前置），after 必须合法。
        before_state = calibration_to_dict(calibration_from_dict({**current, **before}))
        after_state = calibration_to_dict(calibration_from_dict(after))
        if before_state == after_state:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "校准参数未发生实际变化")
        if _normalize(before_state) != _normalize(current):
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", "before 与当前校准状态不符，疑似漂移"
            )
        return before_state, after_state

    def _validate_recorded_payload(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: Any, restore: dict[str, Any],
    ) -> None:
        """Bind historical receipt versions back to the original declared payload."""
        from openkb_eval.evolve.change_executor import digest_state

        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        try:
            normalized_before = calibration_to_dict(
                calibration_from_dict({**restore, **before})
            )
            normalized_after = calibration_to_dict(calibration_from_dict(after))
        except Exception as exc:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "原提案校准参数无效，不能与历史回执核对",
            ) from exc
        if (
            normalized_before != restore
            or digest_state(normalized_before) != receipt.before_version
            or digest_state(normalized_after) != receipt.after_version
            or normalized_before == normalized_after
        ):
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH",
                "原提案 before/after 摘要与历史成功回执或原基线快照不一致",
            )


def _normalize(data: dict[str, Any]) -> str:
    from openkb_eval.evolve.change_executor import digest_state

    return digest_state(data)


__all__ = ["JudgeCalibrationExecutor"]
