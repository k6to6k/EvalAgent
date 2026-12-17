"""QA-D1 自然语言答案要点草案（verification facts）。

接口版本 v1（需求 84450，《S2→S3 首轮诊断交接接口 v1》已确认）：
- verification_facts.json 为**单个 JSON 对象**（UTF-8，非 JSONL）：
  `{case_id: ["语义完整可独立验证的事实字符串", ...], ...}`；
- 键集合与去重后入选候选完全一致（1:1，无遗漏/无孤立）；
- 值为**非空字符串数组**；每条保留条件、数值、单位、时间和否定词；
  不写推理过程/模型指令/已验证结论；gold_spans 不能替代要点；
- 顶层只放 case_id，**不混入元数据**；草案元数据（schema_version/source/
  review_status/sha256）放 generation_summary.verification_facts；
- 不在 trace 中重复存储要点（AnswerPoint 仅在生成期作为证据依据校验载体）。

历史兼容：v0 结构（{schema_version,status,provider,facts:[{case_id,answer_points:
[{point,doc_id,span}]}]}）为 84329 轮草案，已按新接口废弃；旧产物不回填不覆盖。
内部仍保留 AnswerPoint 结构用于生成期"每条要点必须有输入证据依据"的校验，
落盘时收敛为纯字符串（point 文本）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

FACTS_FILENAME = "verification_facts.json"
#: 接口 v1：顶层纯对象，case_id → 非空字符串数组
FACTS_INTERFACE_VERSION = "1.0"
FACTS_SOURCE = "model_generated"
FACTS_REVIEW_STATUS = "unverified_draft"


class AnswerPoint(BaseModel):
    """单条答案要点（生成期内部载体）：自然语言要点 + 输入证据依据。

    落盘为纯字符串（point）；doc_id/span 仅用于生成期证据依据校验，不进入
    verification_facts.json（接口 v1 顶层不混元数据）。
    """

    model_config = ConfigDict(extra="forbid")

    point: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)  # 依据文档（须在候选证据范围内）
    span: str = Field(min_length=1)  # 依据片段（逐字取自证据原文，S2 已校验子串匹配）


class CaseFacts(BaseModel):
    """单条候选的答案要点（内部结构，落盘时收敛为 case_id→[str]）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    answer_points: list[AnswerPoint] = Field(min_length=1)


def render_facts_mapping(facts: list[CaseFacts]) -> dict[str, list[str]]:
    """内部结构 → 接口 v1 纯对象：{case_id: [point 文本, ...]}。"""
    return {entry.case_id: [p.point for p in entry.answer_points] for entry in facts}


def write_facts_file(facts: list[CaseFacts], out_dir: Path) -> tuple[Path, str]:
    """按接口 v1 落盘 verification_facts.json（单个 JSON 对象）。

    返回 (文件路径, 文件最终落盘字节的 SHA256)——summary 元数据需记录该哈希。
    """
    path = Path(out_dir) / FACTS_FILENAME
    mapping = render_facts_mapping(facts)
    data = json.dumps(mapping, ensure_ascii=False, indent=2) + "\n"
    # 93035 写盘纪律（93161 补齐）：显式 LF，防 Windows CRLF 翻译；
    # 摘要仍以最终落盘字节复算（read_bytes），与本函数既有语义一致。
    path.write_text(data, encoding="utf-8", newline="\n")
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, sha256


def load_facts_file(path: Path) -> dict[str, list[str]]:
    """读取接口 v1 文件（兼容校验：顶层必须为对象且值为非空字符串数组）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("verification_facts.json 顶层必须是 JSON 对象（接口 v1）")
    for key, value in payload.items():
        if not isinstance(key, str) or not key:
            raise ValueError("verification_facts.json 键必须为非空字符串 case_id")
        if not isinstance(value, list) or not value:
            raise ValueError(f"verification_facts.json[{key}] 必须为非空字符串数组")
        if not all(isinstance(item, str) and item.strip() for item in value):
            raise ValueError(f"verification_facts.json[{key}] 含非字符串或空串元素")
    return payload


def check_facts_consistency(
    candidate_case_ids: list[str], facts_mapping: dict[str, list[str]]
) -> dict[str, object]:
    """答案要点与入选候选 1:1 一致性检查（无遗漏 / 无孤立 / 无编号不一致 / 值非空）。"""
    cand_set = list(dict.fromkeys(candidate_case_ids))
    fact_ids = list(facts_mapping.keys())
    fact_set = set(fact_ids)
    cand_only = [cid for cid in cand_set if cid not in fact_set]  # 遗漏
    orphan = [cid for cid in fact_ids if cid not in set(cand_set)]  # 孤立
    duplicated = sorted({cid for cid in fact_ids if fact_ids.count(cid) > 1})
    empty_values = [cid for cid, v in facts_mapping.items() if not v]
    return {
        "one_to_one": not cand_only and not orphan and not duplicated and not empty_values,
        "candidates": len(cand_set),
        "facts_entries": len(fact_ids),
        "missing_in_facts": cand_only,
        "orphan_facts": orphan,
        "duplicated_case_ids": duplicated,
        "empty_fact_values": empty_values,
    }


__all__ = [
    "FACTS_FILENAME",
    "FACTS_INTERFACE_VERSION",
    "FACTS_REVIEW_STATUS",
    "FACTS_SOURCE",
    "AnswerPoint",
    "CaseFacts",
    "check_facts_consistency",
    "load_facts_file",
    "render_facts_mapping",
    "write_facts_file",
]
