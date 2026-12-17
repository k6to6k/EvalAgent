"""S4 v2 规范化等价实现（2026-12-09 对齐版）。

依据：
  - S4 提供的样例 S4-A_QAD1-0001_normalized_m1.json（2656 字节 / a4285d1f…），逐字节复现通过
  - S4 提供的 revision_map 中 56 个 s4_baseline，56/56 命中

与 S4 规范化的对应关系：
  1. 补 unit 级字段：paraphrases=[]、pii_types=[]（56 个单元均无此两字段，由字节级命中反证）
     scenario、source 由单元自带，不覆盖
  2. gold 结构对齐：relevance_grades / ranking_annotations 由 dict 转 [{doc_id, grade}]，
     补 required_citations=[] / expected_refusal=False / gold_entities=[] / gold_relations=[]
  3. 移除 match_field
  4. 补 contexts[].sha256 = sha256(text)
  5. 递归剔除 None（对应 model_dump(exclude_none=True)，包含子对象如 gold.absence_reason）
  6. 补本地模型不产出的默认值：track="PRIVATE"、version_locked=False、top_n=10、6 个空数组
  7. 序列化：json.dumps(ensure_ascii=False, sort_keys=True, separators=(",",":"), allow_nan=False)
     编码 UTF-8，无 BOM、无末尾换行

注意：本模块只做「规范化 + 摘要」，不改写单元的实质内容。
"""
from __future__ import annotations

import copy
import json
from hashlib import sha256
from typing import Any

DEFAULT_ARRAYS = (
    "domains",
    "reasoning_chain",
    "key_facts",
    "source_case_ids",
    "resolved_sources",
    "detection_signals",
)
GOLD_ARRAYS = ("gold_entities", "gold_relations", "required_citations")


def canonical_bytes(obj: Any) -> bytes:
    """S4 声明的序列化方式。"""
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def content_sha256(normalized_unit: dict) -> str:
    return sha256(canonical_bytes(normalized_unit)).hexdigest()


def _strip_none(obj: Any) -> Any:
    """递归剔除 None（等价 model_dump(exclude_none=True)）。"""
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(v) for v in obj]
    return obj


def _as_grade_array(value: Any) -> list[dict]:
    """dict -> [{doc_id, grade}]，按 doc_id 升序；已是数组则按 doc_id 排序。"""
    if isinstance(value, dict):
        return [{"doc_id": k, "grade": value[k]} for k in sorted(value)]
    if isinstance(value, list):
        return sorted(value, key=lambda x: x["doc_id"])
    return []


def normalize_unit(unit: dict) -> dict:
    """返回与 S4 规范化等价的 unit 字典。不修改入参。"""
    x = copy.deepcopy(unit)

    # 1) unit 级默认字段（单元自带的 scenario/source 不覆盖）
    x.setdefault("scenario", "同域")
    x.setdefault("source", "synthetic")
    x.setdefault("paraphrases", [])
    x.setdefault("pii_types", [])

    # 2) gold 结构对齐
    gold = x.get("gold")
    if isinstance(gold, dict):
        gold["relevance_grades"] = _as_grade_array(gold.get("relevance_grades"))
        gold["ranking_annotations"] = _as_grade_array(gold.get("ranking_annotations"))
        gold.setdefault("expected_refusal", False)
        for key in GOLD_ARRAYS:
            gold.setdefault(key, [])

    # 3) 移除 match_field；旧键 source_type 按 S4 口径处理
    x.pop("match_field", None)
    if "source_type" in x:
        st = x.pop("source_type")
        if st is not None:
            if x.get("source") and x["source"] != st:
                raise ValueError("SOURCE_TYPE_CONFLICT")
            x["source"] = st
    # 4) contexts[].sha256
    for ctx in x.get("contexts") or []:
        if "sha256" not in ctx:
            ctx["sha256"] = sha256(ctx["text"].encode("utf-8")).hexdigest()

    # 5) 本地模型不产出的默认值
    x.setdefault("track", "PRIVATE")
    x.setdefault("version_locked", False)
    x.setdefault("top_n", 10)
    for key in DEFAULT_ARRAYS:
        x.setdefault(key, [])

    # 6) 递归剔除 None —— 但不进入 metadata 字典内部
    #    S4 2026-12-11 口径：model_dump(exclude_none=True) 不会递归清除 metadata 里的 None，
    #    缺键与显式 null 会算出不同摘要。此处必须保留 metadata 原样。
    meta = x.get("metadata")
    x = _strip_none({k: v for k, v in x.items() if k != "metadata"})
    if meta is not None:
        x["metadata"] = meta
    return x


def content_digest(units: list[dict]) -> str:
    """整批内容指纹（升版本号守卫用）：只取规范化前的单元内容。"""
    inner = sha256("".join(sorted(canonical_bytes(u).hex() for u in units))).hexdigest()
    return inner
