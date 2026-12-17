"""入库四道校验占位（对齐《接口设计说明书》§7.5 与评测集规范 §3.6）。

骨架阶段仅定义接口与失败项结构；具体校验在 P1b 落地：
1. schema 校验（Pydantic 请求模型天然覆盖）
2. gold 可达性（doc_key 在语料快照中存在）
3. 防泄漏哈希比对
4. 题目指纹去重
任一失败整题退回，返回具体失败项。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CheckFailure:
    """单道校验失败项。"""

    stage: str  # schema | gold_reachability | leak_check | fingerprint_dedup
    reason: str


@dataclass
class AdmissionResult:
    """四道校验结果。"""

    ok: bool = True
    failures: list[CheckFailure] = field(default_factory=list)

    def add_failure(self, stage: str, reason: str) -> None:
        self.ok = False
        self.failures.append(CheckFailure(stage=stage, reason=reason))


def admit_case(payload: dict[str, Any]) -> AdmissionResult:
    """执行四道校验。骨架阶段仅做 schema 必填的最小检查，返回放行。

    P1b 在此接入 gold 可达性 / 防泄漏哈希 / 指纹去重。
    """
    result = AdmissionResult()
    # 骨架占位：question 必填
    if not payload.get("question"):
        result.add_failure("schema", "question 必填")
    return result
