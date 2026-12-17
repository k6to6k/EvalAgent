"""case_schema_ref 元数据机制（接口改造设计 v1.0 §3.2）。

骨架期采用 group_name → Schema 常量映射，不落数据库列。
F1 条件项：contracts 目录的 Schema 文件本体尚未产出，
销项前所有 ref 标注 provisioned=false，Agent 侧消费时须校验该标记。
"""
from __future__ import annotations

# group_name → case_schema_ref（符号引用，contracts/ 下 Schema 文件产出后转为正式引用）
CASE_SCHEMA_REFS: dict[str, str] = {
    "retrieval_qa": "openkb-eval/case/retrieval-qa@1",
    "security": "openkb-eval/case/security@1",
    "quality": "openkb-eval/case/quality@1",
}

# 题目字段名清单（骨架期固定；Schema 文件产出后以文件为准）
CASE_SCHEMA_FIELDS: list[str] = [
    "question",
    "paraphrases",
    "difficulty",
    "scenario",
    "answerable",
    "gold",
]

# 采样约束（骨架期常量，后续按数据集维度配置化）
SAMPLING_CONSTRAINTS: dict = {
    "max_sample_size": 500,
    "strategies": ["random", "stratified_by_difficulty"],
    "require_role": "operator",
}

# 访问边界声明（显式约定金标可见角色与原始样本通道）
ACCESS_BOUNDARY: dict = {
    "gold_visible_to": ["admin", "operator"],
    "raw_sample_channel": "execution-chain-only",
}

# F1 销项开关：contracts Schema 文件产出后置 True
SCHEMA_PROVISIONED: bool = False


def schema_ref_for(group_name: str) -> str:
    """按分组返回 case_schema_ref；未定义分组返回空串。"""
    return CASE_SCHEMA_REFS.get(group_name, "")
