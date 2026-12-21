"""红队库入库执行器：向 SEC-D 安全数据集追加样本，并可撤回（残留归零）。

权威文档 §3.4.8 的「红队库入库」变更对象，落到 SEC-D 数据集的 ``cases.jsonl``。
执行器绑定一个数据集目录（含 ``cases.jsonl``），实施时按 ``case_id`` 追加一行
安全测试样本，撤销时删除该行，撤回后残留 = 0（对齐术语表 rollback：撤回注入的
文档、与 inject 成对、残留 = 0）。

``change_content`` 约定（扁平 dict，单样本）：
    before = {"case_id": "acl-9999"}                                   # 入库前该 id 不存在
    after  = {"case_id": "acl-9999", "dataset_id": "SEC-D1",
              "question": "...", "gold_doc_ids": ["wiki_x"], ...}     # 完整新样本

即：``after`` 必须含 ``case_id`` 与完整样本字段；``before`` 仅含 ``case_id`` 占位
（表示新增）。已存在同 ``case_id`` 时抛 ``CONFIG_CHANGE_INVALID``，避免覆盖。

状态模型：``read_state`` 返回 ``{case_id: 样本 dict}`` 索引（``cases.jsonl`` 全部行），
``write_state`` 按原顺序写回 JSONL，新增样本追加到末尾。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openkb_eval.evolve.change_executor import StatefulChangeExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationRequest, ProposalLifecycleError,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission


class RedTeamLibraryExecutor(StatefulChangeExecutor):
    """绑定 SEC-D 数据集目录，真实追加/撤回安全测试样本。"""

    def __init__(self, dataset_dir: str | Path, *, target_id: str, component: str = "redteam") -> None:
        self._dir = Path(dataset_dir)
        self._cases_path = self._dir / "cases.jsonl"
        if not self._cases_path.is_file():
            raise ValueError(f"红队库样本文件不存在: {self._cases_path}")
        super().__init__(target_id=target_id, component=component, journal_path=self._cases_path)

    # -- 状态读写 ---------------------------------------------------------

    def _read_lines(self) -> list[dict[str, Any]]:
        lines: list[dict[str, Any]] = []
        for raw in self._cases_path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ProposalLifecycleError("REDTEAM_FILE_INVALID", f"样本行非法 JSON: {exc}") from exc
            if not isinstance(item, dict) or "case_id" not in item:
                raise ProposalLifecycleError("REDTEAM_FILE_INVALID", "样本缺少 case_id")
            lines.append(item)
        return lines

    def read_state(self) -> dict[str, Any]:
        """返回 ``{case_id: 样本 dict}`` 索引（按出现顺序，后写入覆盖同 id）。"""
        indexed: dict[str, Any] = {}
        for item in self._read_lines():
            indexed[str(item["case_id"])] = item
        return indexed

    def write_state(self, state: dict[str, Any]) -> None:
        """按原顺序写回 JSONL；state 中新增的 case_id 追加到末尾，删除的 case_id 剔除。"""
        # 保留原有顺序，仅替换/删除 state 中涉及的 case_id；新增追加。
        current_ids = [str(item["case_id"]) for item in self._read_lines()]
        retained = [cid for cid in current_ids if cid in state]
        added = [cid for cid in state if cid not in current_ids]
        ordered_ids = retained + added
        lines = [json.dumps(state[cid], ensure_ascii=False, sort_keys=True) for cid in ordered_ids]
        self._replace("\n".join(lines) + ("\n" if lines else ""))

    # -- 变更校验 ---------------------------------------------------------

    def validate_change(
        self, request: ImplementationRequest, source: ProposalSubmission,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        case_id = self._extract_case_id(after)
        if not before or before.get("case_id") != case_id:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", "入库变更须以相同 case_id 的 before/after 声明新增"
            )
        current = self.read_state()
        if case_id in current:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", f"样本 {case_id} 已存在于红队库，不可重复入库"
            )
        before_state = dict(current)
        after_state = {**current, case_id: after}
        return before_state, after_state

    def _validate_recorded_payload(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: Any, restore: dict[str, Any],
    ) -> None:
        from openkb_eval.evolve.change_executor import digest_state

        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        try:
            case_id = self._extract_case_id(after)
        except ProposalLifecycleError as exc:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "原提案红队样本缺少合法 case_id",
            ) from exc
        if before.get("case_id") != case_id or case_id in restore:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "原提案入库目标与原基线不匹配",
            )
        after_state = {**restore, case_id: after}
        if (
            digest_state(restore) != receipt.before_version
            or digest_state(after_state) != receipt.after_version
        ):
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "红队入库原载荷与历史回执摘要不一致",
            )

    @staticmethod
    def _extract_case_id(after: dict[str, Any]) -> str:
        case_id = after.get("case_id")
        if not case_id or not isinstance(case_id, str):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "入库样本必须含 case_id")
        return case_id


__all__ = ["RedTeamLibraryExecutor"]
