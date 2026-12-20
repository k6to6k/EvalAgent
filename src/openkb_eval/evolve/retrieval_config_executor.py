"""检索配置执行器：真实读写检索配置状态文件，并可撤销。

权威文档 §3.4.8 的「阈值调整」族在检索侧的落地：把被测系统（探针边车）的检索
配置（``retrieve_top_k`` / ``per_doc_dedup`` / ``multi_hop_mode`` 等）作为**真实可回滚
对象**。执行器绑定一个 JSON 状态文件（``results/wiki_retrieval_config.json``），
实施时更新配置、撤销时回写旧配置；探针边车 ``openkb_llama/store.py`` 每请求读取该
文件，使「生效→撤销→复测」产生可观察的真实效果。

``change_content`` 约定（扁平 dict，键可为 before/after 的子集并集）：
    before = {"multi_hop_mode": "single_shot", "per_doc_dedup": false,
              "query_decomposition": false, "rerank_enabled": false, "retrieve_top_k": 5}
    after  = {"multi_hop_mode": "iterative", "per_doc_dedup": true,
              "query_decomposition": true, "rerank_enabled": true, "retrieve_top_k": 20,
              "max_hop": 2, "score_tiebreak_eps": 0.01}

状态模型：``read_state`` 返回状态文件 dict（缺失返回内置默认），``write_state`` 原子
写回 JSON。``before`` 须与当前状态在它指定的键上一致（漂移检测前置）；``after`` 只
允许白名单键且类型受限；``after_state = {**current, **after}``、``before_state = current``。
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

#: 初始检索配置（探针边车默认，与 store.py 的缺省行为一致）。
_DEFAULT_STATE: dict[str, Any] = {
    "multi_hop_mode": "single_shot",
    "per_doc_dedup": False,
    "query_decomposition": False,
    "rerank_enabled": False,
    "retrieve_top_k": 5,
}

#: 允许写入的检索配置键，及（类型谓词，说明）。
_ALLOWED: dict[str, tuple[Any, str]] = {
    "retrieve_top_k": (int, "正整数"),
    "per_doc_dedup": (bool, "布尔"),
    "multi_hop_mode": (str, "single_shot/iterative"),
    "max_hop": (int, "正整数"),
    "query_decomposition": (bool, "布尔"),
    "rerank_enabled": (bool, "布尔"),
    "score_tiebreak_eps": (float, "非负浮点"),
}


class RetrievalConfigExecutor(StatefulChangeExecutor):
    """绑定检索配置 JSON，真实读写并支持撤销。"""

    def __init__(
        self, config_path: str | Path, *, target_id: str, component: str = "retrieval",
    ) -> None:
        self._config_path = Path(config_path)
        if not self._config_path.is_file():
            raise ValueError(f"检索配置文件不存在: {self._config_path}")
        super().__init__(target_id=target_id, component=component, journal_path=self._config_path)

    # -- 状态读写 ---------------------------------------------------------

    def read_state(self) -> dict[str, Any]:
        if not self._config_path.is_file():
            return dict(_DEFAULT_STATE)
        data = json.loads(self._config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "检索配置状态须为对象")
        return {k: v for k, v in data.items() if k in _ALLOWED}

    def write_state(self, state: dict[str, Any]) -> None:
        self._replace(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2))

    # -- 变更校验 ---------------------------------------------------------

    @staticmethod
    def _check_value(key: str, value: Any) -> None:
        if key not in _ALLOWED:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", f"检索配置含未授权键 {key}"
            )
        kind, hint = _ALLOWED[key]
        if isinstance(value, bool) and kind is not bool:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", f"{key} 须为{hint}")
        if not isinstance(value, kind):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", f"{key} 须为{hint}")
        if key in ("retrieve_top_k", "max_hop") and int(value) <= 0:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", f"{key} 须为正整数")
        if key == "multi_hop_mode" and value not in ("single_shot", "iterative"):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "multi_hop_mode 须为 single_shot/iterative")
        if key == "score_tiebreak_eps" and float(value) < 0:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "score_tiebreak_eps 须非负")

    def validate_change(
        self, request: ImplementationRequest, source: ProposalSubmission,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        before = source.proposal.change_content.before or {}
        after = source.proposal.change_content.after or {}
        if not isinstance(before, dict) or not isinstance(after, dict):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "检索配置变更须为 before/after 对象")
        for key, value in after.items():
            self._check_value(key, value)
        current = self.read_state()
        # 漂移检测：before 在其声明的键上须与当前状态一致（防越权改未对齐的基线）。
        for key, value in before.items():
            if key not in current or current[key] != value:
                raise ProposalLifecycleError(
                    "CONFIG_CHANGE_INVALID", "before 与当前检索配置不符，疑似漂移"
                )
        before_state = current
        after_state = {**current, **after}
        if before_state == after_state:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "检索配置未发生实际变化")
        return before_state, after_state


__all__ = ["RetrievalConfigExecutor"]
