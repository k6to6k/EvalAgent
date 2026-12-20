"""智能体接口的 JSON Schema 与一个够用的校验器。

Schema 是**契约的唯一来源**：CLI、HTTP、文档都从这里取，避免三处各写一份。
校验器只实现契约用到的 JSON Schema 子集（type / required / properties /
additionalProperties / items / enum / pattern / 长度 / 数值范围 / format），
不引入 `jsonschema` 依赖。

约定：
    * 所有时间一律 ISO 8601 带时区（`date-time`）；日期用 `YYYY-MM-DD`（`date`）；
    * 未知字段默认拒绝（`additionalProperties: false`），让拼错的字段当场暴露；
    * 生成字段（`proposal_id` / `status` / `created_at` …）由评测侧填，Agent 提交
      `proposal_input` / `case_input` 即可。
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import Any

AGENT_SCHEMA_VERSION = "1.0"

ROOT_CAUSES: tuple[str, ...] = ("data", "retrieval", "extraction", "config")
ROOT_CAUSE_LABELS = {
    "data": "数据",
    "retrieval": "检索",
    "extraction": "抽取",
    "config": "配置",
}
CONFIDENCE: tuple[str, ...] = ("low", "medium", "high")
RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high")
PROPOSAL_STATUSES: tuple[str, ...] = (
    "pending", "approved", "rejected", "verified", "falsified", "rolled_back",
)
PROPOSAL_ACTIONS: tuple[str, ...] = (
    "draft", "approve", "reject", "rollback", "verify", "falsify",
)
DIRECTIONS: tuple[str, ...] = (">=", "<=")
PERCEPTION_RULES: dict[str, str] = {
    "consecutive_decline": "同一指标连续 3 个评测周期变差，且末次 CI 已越过目标线",
    "light_turn_red": "任一指标状态灯由绿/黄转为红",
    "control_band": "控制带指标连续 2 次越出 ±2σ（需显式配置指标）",
    "zero_tolerance": "零容忍项（M1-13 越权返回 / M1-14 敏感信息泄漏）命中数 ≥ 1",
    "data_incident": "变更日志出现『数据事故』标注",
    "report_missing": "周报超过 24 小时未送达（需周报目录已启用）",
}

_REF_PATTERN = r"^(SNAP|CHG|MCH|RUN|R5|EVT|CASE)-[A-Za-z0-9._:-]+$"
_METRIC_PATTERN = r"^(M[123]-\d{2}|P-\d{2}|B:[A-Za-z0-9_.@:-]+)$"

_TRIGGER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["rule", "metrics", "window", "evidence_refs"],
    "properties": {
        "rule": {"type": "string", "enum": list(PERCEPTION_RULES)},
        "event_id": {"type": ["string", "null"], "pattern": r"^EVT-\d{8}-\d{4}$"},
        "metrics": {
            "type": "array", "minItems": 1, "maxItems": 50,
            "items": {"type": "string", "pattern": _METRIC_PATTERN},
        },
        "window": {
            "type": ["object", "string"],
            "additionalProperties": False,
            "required": ["from", "to"],
            "properties": {
                "from": {"type": "string", "format": "date-time"},
                "to": {"type": "string", "format": "date-time"},
            },
        },
        "evidence_refs": {
            "type": "array", "minItems": 1, "maxItems": 200,
            "items": {"type": "string", "pattern": _REF_PATTERN},
        },
        "summary": {"type": "string", "maxLength": 500},
    },
}

_ROOT_CAUSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["category", "detail"],
    "properties": {
        "category": {"type": "string", "enum": list(ROOT_CAUSES)},
        "detail": {"type": "string", "minLength": 2, "maxLength": 1000},
        "evidence_refs": {
            "type": "array", "maxItems": 200,
            "items": {"type": "string", "pattern": _REF_PATTERN},
        },
    },
}

_EXPECTED_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["metric_id", "target"],
    "properties": {
        "metric_id": {"type": "string", "pattern": _METRIC_PATTERN},
        "target": {"type": "number", "minimum": 0},
        "direction": {"type": "string", "enum": list(DIRECTIONS)},
        "note": {"type": "string", "maxLength": 500},
    },
}

_CHANGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target", "summary", "rollback_plan", "expected_outcome"],
    "properties": {
        "target": {"type": "string", "minLength": 2, "maxLength": 300},
        "summary": {"type": "string", "minLength": 4, "maxLength": 1000},
        "rollback_plan": {"type": "string", "minLength": 4, "maxLength": 1000},
        "expected_outcome": _EXPECTED_SCHEMA,
        "actions": {
            "type": "array", "maxItems": 20,
            "items": {
                "type": "object",
                "required": ["kind"],
                "properties": {
                    "kind": {"type": "string", "minLength": 1, "maxLength": 40},
                    "description": {"type": "string", "maxLength": 500},
                    "path": {"type": "string", "maxLength": 300},
                },
            },
        },
    },
}

PROPOSAL_INPUT_SCHEMA: dict = {
    "title": "evolution_proposal_input",
    "type": "object",
    "additionalProperties": False,
    "required": ["trigger", "root_cause", "confidence", "risk", "change"],
    "properties": {
        "schema_version": {"type": "string", "enum": [AGENT_SCHEMA_VERSION]},
        "kb": {"type": "string", "minLength": 1, "maxLength": 100},
        "trigger": _TRIGGER_SCHEMA,
        "root_cause": _ROOT_CAUSE_SCHEMA,
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        "risk": {"type": "string", "enum": list(RISK_LEVELS)},
        "change": _CHANGE_SCHEMA,
        "llm_trace": {"type": "object"},
        "verification_deadline": {"type": "string", "format": "date"},
    },
}

PROPOSAL_SCHEMA: dict = {
    "title": "evolution_proposal",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "proposal_id", "kb", "status", "created_at",
        "verification_deadline", "trigger", "root_cause", "confidence", "risk", "change",
    ],
    "properties": {
        **PROPOSAL_INPUT_SCHEMA["properties"],
        "proposal_id": {"type": "string", "pattern": r"^PROP-\d{8}-\d{4}$"},
        "status": {"type": "string", "enum": list(PROPOSAL_STATUSES)},
        "created_at": {"type": "string", "format": "date-time"},
        "verification_deadline": {"type": "string", "format": "date"},
        "flags": {"type": "array", "items": {"type": "string"}},
        "approved_by": {"type": ["string", "null"]},
        "approved_at": {"type": ["string", "null"]},
        "applied_change_id": {"type": ["string", "null"], "pattern": r"^APL-\d{8}-\d{4}$"},
        "decision_note": {"type": "string"},
        "verified_effect": {"type": ["object", "null"]},
        "verified_at": {"type": ["string", "null"]},
        "falsified_at": {"type": ["string", "null"]},
        "rolled_back_at": {"type": ["string", "null"]},
        "history": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["at", "action", "from", "to"],
                "properties": {
                    "at": {"type": "string", "format": "date-time"},
                    "action": {"type": "string", "enum": list(PROPOSAL_ACTIONS)},
                    "from": {"type": "string", "enum": list(PROPOSAL_STATUSES)},
                    "to": {"type": "string", "enum": list(PROPOSAL_STATUSES)},
                    "by": {"type": "string"},
                    "note": {"type": "string"},
                },
            },
        },
    },
}

CASE_INPUT_SCHEMA: dict = {
    "title": "attribution_case_input",
    "type": "object",
    "additionalProperties": False,
    "required": ["trigger", "evidence", "root_cause", "confidence"],
    "properties": {
        "schema_version": {"type": "string", "enum": [AGENT_SCHEMA_VERSION]},
        "kb": {"type": "string", "minLength": 1, "maxLength": 100},
        "proposal_id": {"type": "string", "pattern": r"^PROP-\d{8}-\d{4}$"},
        "trigger": _TRIGGER_SCHEMA,
        "evidence": {"type": "object"},
        "root_cause": _ROOT_CAUSE_SCHEMA,
        "confidence": {"type": "string", "enum": list(CONFIDENCE)},
        "llm_trace": {"type": "object"},
        "outcome": {"type": "string", "enum": list(PROPOSAL_STATUSES)},
        "verified_effect": {"type": "object"},
    },
}

CASE_SCHEMA: dict = {
    "title": "attribution_case",
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "case_id", "kb", "created_at", "outcome"],
    "properties": {
        **CASE_INPUT_SCHEMA["properties"],
        "case_id": {"type": "string", "pattern": r"^CASE-\d{8}-\d{4}$"},
        "created_at": {"type": "string", "format": "date-time"},
    },
}

SNAPSHOT_SCHEMA: dict = {
    "title": "metric_snapshot",
    "type": "object",
    "additionalProperties": True,
    "required": [
        "schema_version", "snapshot_id", "run_id", "kb", "source", "metric_id",
        "metric_name", "point", "ci_lower", "ci_upper", "interval_method",
        "sample_size", "target", "direction", "light", "na_reason",
        "window", "run_at", "created_at", "dataset_version",
    ],
    "properties": {
        "schema_version": {"type": "string"},
        "snapshot_id": {"type": "string", "pattern": r"^SNAP-\d{8}-\d{4}$"},
        "run_id": {"type": "string"},
        "kb": {"type": "string"},
        "source": {"type": "string", "enum": ["runs", "bench"]},
        "metric_id": {"type": "string"},
        "metric_name": {"type": "string"},
        "tier": {"type": "string"},
        "point": {"type": ["number", "null"]},
        "ci_lower": {"type": ["number", "null"]},
        "ci_upper": {"type": ["number", "null"]},
        "interval_method": {"type": ["string", "null"]},
        "sample_size": {"type": "integer", "minimum": 0},
        "target": {"type": ["number", "null"]},
        "direction": {"type": ["string", "null"]},
        "light": {"type": ["string", "null"]},
        "light_reason": {"type": ["string", "null"]},
        "na_reason": {"type": ["string", "null"]},
        "window": {"type": "string"},
        "run_at": {"type": "string", "format": "date-time"},
        "created_at": {"type": "string", "format": "date-time"},
        "dataset_version": {"type": "string"},
        "dataset": {"type": "object"},
        "system": {"type": "object"},
        "versions": {"type": "object"},
        "source_file": {"type": "string"},
    },
}

APPLIED_CHANGE_SCHEMA: dict = {
    "title": "applied_change",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version", "change_id", "proposal_id", "kb", "kind", "status",
        "target", "summary", "rollback_plan", "applied_at", "approved_by",
    ],
    "properties": {
        "schema_version": {"type": "string"},
        "change_id": {"type": "string", "pattern": r"^APL-\d{8}-\d{4}$"},
        "proposal_id": {"type": "string", "pattern": r"^PROP-\d{8}-\d{4}$"},
        "kb": {"type": "string"},
        "kind": {"type": "string", "enum": ["apply", "rollback", "verify"]},
        "status": {"type": "string",
                   "enum": ["applied", "rolled_back", "verified", "falsified"]},
        "target": {"type": "string"},
        "summary": {"type": "string"},
        "rollback_plan": {"type": "string"},
        "applied_at": {"type": "string", "format": "date-time"},
        "approved_by": {"type": "string"},
        "note": {"type": "string"},
        "rollback_of": {"type": ["string", "null"]},
        "verified_effect": {"type": ["object", "null"]},
    },
}

_SCHEMAS = {
    "proposal": PROPOSAL_SCHEMA,
    "proposal_input": PROPOSAL_INPUT_SCHEMA,
    "case": CASE_SCHEMA,
    "case_input": CASE_INPUT_SCHEMA,
    "snapshot": SNAPSHOT_SCHEMA,
    "applied_change": APPLIED_CHANGE_SCHEMA,
}


# ---------------------------------------------------------------- 校验器
_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def schema(name: str) -> dict:
    """取一份 JSON Schema 的深拷贝（调用方可以随意改，不影响契约）。"""
    key = str(name)
    if key not in _SCHEMAS:
        raise KeyError(f"未知 schema {name!r}；可用：{', '.join(sorted(_SCHEMAS))}")
    return copy.deepcopy(_SCHEMAS[key])


def schema_names() -> tuple[str, ...]:
    return tuple(sorted(_SCHEMAS))


def validate(instance: Any, schema_obj: dict, *, path: str = "$") -> list[str]:
    """返回问题列表；空列表表示通过。不抛异常，便于一次性报出全部问题。"""
    problems: list[str] = []

    expected_types = schema_obj.get("type")
    if expected_types is not None:
        types = expected_types if isinstance(expected_types, list) else [expected_types]
        if not any(_TYPE_CHECKS.get(t, lambda _v: True)(instance) for t in types):
            problems.append(f"{path}: 类型应为 {'/'.join(types)}，实际 {_type_name(instance)}")
            return problems

    enum = schema_obj.get("enum")
    if enum is not None and instance not in enum:
        problems.append(f"{path}: 取值 {instance!r} 不在 {list(enum)} 中")

    if isinstance(instance, str):
        pattern = schema_obj.get("pattern")
        if pattern is not None and re.search(pattern, instance) is None:
            problems.append(f"{path}: 不匹配格式 {pattern}")
        min_len = schema_obj.get("minLength")
        if min_len is not None and len(instance) < int(min_len):
            problems.append(f"{path}: 长度至少 {min_len}")
        max_len = schema_obj.get("maxLength")
        if max_len is not None and len(instance) > int(max_len):
            problems.append(f"{path}: 长度最多 {max_len}")
        fmt = schema_obj.get("format")
        if fmt == "date":
            try:
                datetime.strptime(instance, "%Y-%m-%d")
            except ValueError:
                problems.append(f"{path}: 应为 YYYY-MM-DD 日期")
        elif fmt == "date-time":
            try:
                parsed = datetime.fromisoformat(instance.replace("Z", "+00:00"))
            except ValueError:
                problems.append(f"{path}: 应为 ISO 8601 日期时间")
            else:
                if parsed.tzinfo is None:
                    problems.append(f"{path}: 日期时间必须带时区（如 +08:00 / Z）")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema_obj.get("minimum")
        if minimum is not None and instance < minimum:
            problems.append(f"{path}: 不能小于 {minimum}")
        maximum = schema_obj.get("maximum")
        if maximum is not None and instance > maximum:
            problems.append(f"{path}: 不能大于 {maximum}")

    if isinstance(instance, list):
        min_items = schema_obj.get("minItems")
        if min_items is not None and len(instance) < int(min_items):
            problems.append(f"{path}: 至少需要 {min_items} 项")
        max_items = schema_obj.get("maxItems")
        if max_items is not None and len(instance) > int(max_items):
            problems.append(f"{path}: 最多 {max_items} 项")
        item_schema = schema_obj.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(instance):
                problems.extend(validate(item, item_schema, path=f"{path}[{i}]"))

    if isinstance(instance, dict):
        required = schema_obj.get("required") or []
        for key in required:
            if key not in instance:
                problems.append(f"{path}.{key}: 缺少必填字段")
        properties = schema_obj.get("properties") or {}
        additional = schema_obj.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                problems.extend(validate(value, properties[key], path=f"{path}.{key}"))
            elif additional is False:
                problems.append(f"{path}.{key}: 未知字段（不被契约接受）")
            elif isinstance(additional, dict):
                problems.extend(validate(value, additional, path=f"{path}.{key}"))
    return problems


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__
