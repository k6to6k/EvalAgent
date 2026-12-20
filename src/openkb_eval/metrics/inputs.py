"""离线计算输入；来源校验、实际探针调用由装载/编排层负责。"""

from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.probes.types import RetrieveResult


@dataclass(frozen=True)
class RetrievalSample:
    """题目和响应显式绑定。验证标记只能由完成对账的装载器设置。

    gold_chain_verified 验证的是金标准链，不要求检索返回按推理步骤排序。
    source_verified 表示 QA-D7 源题版本、gold、K、来源配比均已对账。
    acl_labels_verified 表示已检查原始响应字段，不能凭 Chunk 的默认值设为 True。
    仅接收成功响应：探针超时、报错不得伪装成 chunks=[] 交给本模块。
    """

    case_id: str
    dataset_id: str
    track: str
    gold_doc_ids: tuple[str, ...]
    relevance_grades: dict[str, int]
    response: RetrieveResult
    evaluation_k: int
    ranking_annotations: dict[str, int] | None = None
    hop_count: int | None = None
    source_verified: bool = False
    gold_chain_verified: bool = False
    acl_supported: bool = False
    acl_labels_verified: bool = False
    acl_context: str | None = None
