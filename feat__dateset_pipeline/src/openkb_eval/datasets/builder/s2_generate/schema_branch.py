"""102819：QA-D6 REFERENCES schema_version 分支适配（最小实现——生产默认 1.0）。

背景（S3 定向复核 11959）：
- v1.7/schema 1.0：REFERENCES = 任意 → DOC_ID；POLICY→POLICY 无法无损表达。
- 提议 v1.8/schema 2.0：REFERENCES = 任意 → DOC_ID/POLICY（仅 QA-D6 REFERENCES；不静默回写旧样本）。
- v1.8/2.0 尚属规则变更建议——核查无规范负责人冻结记录（git 历史无 v1.8 提交、
  docs 无 v1.8 规范文件、主记录无冻结条目）→ 只准备实现，生产默认仍 1.0。

分支行为：
- schema 1.0（生产默认）：REFERENCES 尾须 DOC_ID——POLICY 尾拒绝。
- schema 2.0（候选，未冻结）：REFERENCES 尾允许 DOC_ID 或 POLICY（仅明确法规/制度名称）；
  错类型（如 ORG/DATE/PERSON 尾）与虚构标识（不在 gold_entities 中解析）不放行。
"""
from __future__ import annotations

from typing import Any

SCHEMA_VERSIONS = ("1.0", "2.0")
DEFAULT_SCHEMA_VERSION = "1.0"  # 生产默认——v1.8/2.0 未冻结前不得切换

#: schema 2.0 候选矩阵（未冻结——仅供准备与测试，不用于生产判定）
SCHEMA_2_0_PENDING = "候选 schema 2.0（v1.8 规则变更建议）——未获规范负责人冻结记录，生产默认仍 1.0"


def check_references_endpoint(
    rel_type: str,
    head_type: str,
    tail_type: str,
    *,
    schema_version: str = DEFAULT_SCHEMA_VERSION,
    tail_resolvable: bool = True,
) -> tuple[bool, str]:
    """REFERENCES 端点按 schema_version 分支校验。

    返回 (allowed, reason)。仅 REFERENCES 有分支差异；其他关系类型沿用
    RELATION_ENDPOINT_TYPES 现行矩阵（调用方负责）。
    """
    if rel_type != "REFERENCES":
        raise ValueError("本函数仅处理 REFERENCES——其他类型走现行矩阵")
    if schema_version not in SCHEMA_VERSIONS:
        return False, f"未知 schema_version {schema_version!r}（支持 {SCHEMA_VERSIONS}）"
    if not tail_resolvable:
        return False, "尾实体无法在 gold_entities 解析（悬空/虚构标识）——两版本均拒绝"
    if schema_version == "1.0":
        if tail_type == "DOC_ID":
            return True, "v1.7/schema 1.0：REFERENCES 尾 DOC_ID 合规"
        return False, (
            f"v1.7/schema 1.0：REFERENCES 尾须 DOC_ID，实际 {tail_type}——"
            "POLICY 尾进入 pending_schema_relations sidecar（SCHEMA_PENDING）"
        )
    # schema 2.0 候选（未冻结）
    if tail_type in ("DOC_ID", "POLICY"):
        if tail_type == "POLICY":
            return True, (
                "候选 schema 2.0：REFERENCES 尾允许 POLICY（仅明确法规/制度名称）"
                "——未冻结前不用于生产判定"
            )
        return True, "候选 schema 2.0：REFERENCES 尾 DOC_ID 保留合规"
    return False, f"候选 schema 2.0：尾类型 {tail_type} 不在 DOC_ID/POLICY——错类型不放行"


def split_relations_by_schema(
    gold_relations: list[dict[str, Any]],
    entity_types: dict[str, str],
    *,
    schema_version: str = DEFAULT_SCHEMA_VERSION,
) -> dict[str, Any]:
    """把关系清单按 schema 分支拆为正式关系与 pending sidecar。

    返回 {relations(矩阵允许), pending_schema_relations(SCHEMA_PENDING),
    excluded_count, denominator_note}。pending 不进入正式关系分母，
    但必须显式报告排除数量。
    """
    relations: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for index, rel in enumerate(gold_relations):
        ht = entity_types.get(rel.get("head", ""))
        tt = entity_types.get(rel.get("tail", ""))
        if rel.get("type") == "REFERENCES":
            allowed, reason = check_references_endpoint(
                "REFERENCES", ht or "", tt or "",
                schema_version=schema_version, tail_resolvable=tt is not None)
            if allowed:
                relations.append(rel)
            else:
                pending.append({
                    "status": "SCHEMA_PENDING",
                    "original_relation_index": index,
                    "head": rel.get("head"), "head_type": ht,
                    "tail": rel.get("tail"), "tail_type": tt,
                    "relation_type": rel.get("type"),
                    "schema_version": schema_version,
                    "reason": reason,
                })
        else:
            relations.append(rel)  # 非 REFERENCES 类型沿用现行矩阵判定（调用方）
    return {
        "relations": relations,
        "pending_schema_relations": pending,
        "excluded_count": len(pending),
        "denominator_note": (
            f"正式关系分母={len(relations)}（不含 pending）；"
            f"排除 {len(pending)} 条 SCHEMA_PENDING——不得靠移出分母宣称关系全部通过"
        ),
    }


def has_freeze_record() -> bool:
    """v1.8/schema 2.0 冻结记录核查（102819-⑤）——当前全部为否。"""
    return False  # git 历史/docs/主记录均无规范负责人 v1.8 冻结记录（102819 核查）
