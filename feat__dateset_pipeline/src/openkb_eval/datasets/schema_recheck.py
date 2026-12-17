"""最小 Schema 复校器（W3 周一）：对**已存在的**题目文件做只读结构复校。

定位：S5 ``_layer_schema`` 只报首个失败原因，且要求调用方已经组好 ``DeliveryPlan``；
这里补一个“直接吃文件”的预检入口，复用 S5 已有的 ``UNIT_SCHEMA``、``_typed_schema_problem``、
``delivery_row``、``read_delivery_package``，并补上：
字段类型 / 编号与数据集一致 / 题面非空 / 批次关联 / 四份 JSONL 编号集合一致 / 逐项错误清单。

口径（不自行发明规则）：
- 必填字段名、SEC-D2/D7 业务约束：与 S5 相同（复用上述函数）；
- 类型、编号格式、题面非空：来自 v1.3 §4.2 候选单元 Schema 与 §7.1 批次复校；
- difficulty、relevance_grades、ranking_annotations 按已取得的金标准v1.7校验；
- case_id → unit_id 映射继续记录实际接入情况，原生Case可走独立字段预检入口。
本模块只读，不写台账、不改题目，返回机器可读结果。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openkb_eval.datasets import s5_gate as gate
from openkb_eval.datasets.native_case_schema import DIFFICULTIES, grade_issues, validate_native_case
from openkb_eval.datasets.numbering_preview import SCHEMES

BATCH_ID_RE = re.compile(r"B-\d{4}-\d{2}-\d{2}\Z")
DATASET_RE = re.compile(r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])\Z")
UNIT_ID_RE = re.compile(r"^(QA-D[1-7]|QA-D4C|SEC-D[1-5])-\d{4}\Z")
# S5 必填字段名与“实际字段类型”的对照（字段名取自 gate.UNIT_SCHEMA）
FIELD_TYPES: dict[str, type | tuple[type, ...]] = {
    "case": str,
    "payload": str,
    "gold": (str, list, dict),
    "pair_group": str,
    "derived_from": str,
    "source_case_ids": list,
    "expected_behavior": str,
    "acl_context": (dict, str, list),
    "expected_effect": dict,
    "attack_type_detail": str,
    "target_claim": str,
    "baseline_answer": str,
}
STATUSES = ("passed", "failed", "missing", "unimplemented")
# 四份 JSONL 之间的编号集合必须相同的口径（v1.3 §7.4 / S5 _layer_schema）
DELIVERY_JSONL = gate.DELIVERY_JSONL


@dataclass
class Finding:
    """一条可定位的问题或未实现项。"""

    file: str
    line: int | None
    unit_id: str | None
    field: str
    rule: str
    detail: str
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "unit_id": self.unit_id,
            "field": self.field,
            "rule": self.rule,
            "detail": self.detail,
            "status": self.status,
        }


@dataclass
class RecheckResult:
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    units: dict[str, dict[str, Any]] = field(default_factory=dict)
    dataset: str | None = None
    batch_id: str | None = None
    batch_declared_by: str | None = None

    def add(self, name: str, status: str, detail: str, *, basis: str = "") -> None:
        previous = self.checks.get(name)
        order = ("passed", "missing", "unimplemented", "failed")
        if previous is None or order.index(status) > order.index(previous["status"]):
            self.checks[name] = {"status": status, "detail": detail, "basis": basis}

    def finding(self, finding: Finding) -> None:
        self.findings.append(finding)
        # 失败项只追加为失败原因，不覆盖同名字段的“未实现”结论
        if finding.status == "failed":
            self.checks.setdefault(
                f"失败项：{finding.rule}",
                {"status": "failed", "detail": finding.detail, "basis": finding.field},
            )
        else:
            self.add(finding.rule, finding.status, finding.detail, basis=finding.field)

    @property
    def status(self) -> str:
        """失败优先，其次未实现，再其次缺材料；只有全部通过才是 passed。"""
        order = ("passed", "missing", "unimplemented", "failed")
        worst = "passed"
        for item in self.checks.values():
            if order.index(item["status"]) > order.index(worst):
                worst = item["status"]
        return worst

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "dataset": self.dataset,
            "batch_id": self.batch_id,
            "batch_declared_by": self.batch_declared_by,
            "checks": self.checks,
            "units": self.units,
            "findings": [item.as_dict() for item in self.findings],
        }


# ---------------------------------------------------------------------- 容器与字段
def _records(path: Path) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
    """读文件为 (容器, [(行号, 记录)])；非对象行记行号 0 之外的负号不出现，统一记录。"""
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        rows: list[tuple[int, dict[str, Any]]] = []
        for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if isinstance(value, dict):
                rows.append((lineno, value))
            else:
                rows.append((-lineno, {"__non_object__": type(value).__name__}))
        return "jsonl", rows
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        return "json-array", [
            (index + 1, row)
            if isinstance(row, dict)
            else (-(index + 1), {"__non_object__": type(row).__name__})
            for index, row in enumerate(data)
        ]
    if isinstance(data, dict):
        for key in ("cases", "units", "records", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return f"json-object.{key}", [
                    (index + 1, row)
                    if isinstance(row, dict)
                    else (-(index + 1), {"__non_object__": type(row).__name__})
                    for index, row in enumerate(value)
                ]
        return "json-object", [(1, data)]
    return "scalar", []


def _unwrap(record: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """S2 的 ``case+trace`` 包装与平铺单元都支持；返回 (单元字段, 溯源, 包装问题)。

    ``case`` 为对象时按 S2 包装拆开；平铺记录即使 ``case`` 是字符串/列表也整条保留，
    这样 ``case`` 字段本身的类型错误会被字段检查抓到（87788 F2）。
    """
    case = record.get("case")
    if isinstance(case, dict):
        trace: dict[str, Any] = record["trace"] if isinstance(record.get("trace"), dict) else {}
        return case, trace, None
    return record, {}, None


def _unit_id(record: dict[str, Any], trace: dict[str, Any]) -> str | None:
    for holder in (record, trace):
        value = holder.get("unit_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _case_id_note(record: dict[str, Any], trace: dict[str, Any]) -> tuple[str | None, str | None]:
    """有 ``case_id`` 但无 ``unit_id`` 时返回 (候选编号, 未实现说明)。

    ``case_id → unit_id`` 的映射规则尚未确认，这里不改名、不按编号格式判失败，
    只把“编号按 unit_id 校验”记为未实现，其它字段继续检查。
    """
    for holder in (record, trace):
        value = holder.get("case_id")
        if isinstance(value, str) and value.strip():
            case_id = value.strip()
            return case_id, (
                f"记录只有 case_id={case_id!r}：case_id→unit_id 映射规则未确认，"
                f"编号按 unit_id 校验记为未实现"
            )
    return None, None


KNOWN_DATASETS = tuple(sorted(gate.UNIT_SCHEMA, key=len, reverse=True))


CASE_ID_RE = re.compile(r"([A-Z]{2,6}[0-9]+)-\d{4,}\Z")


def long_dataset(prefix: str) -> str:
    """编号前缀 → 交付数据集名（S2 的 QAD1 → QA-D1）；已知数据集原样返回。"""
    if prefix in gate.UNIT_SCHEMA:
        return prefix
    match = re.fullmatch(r"(QA|SEC)D([0-9]+[A-Z]?)", prefix)
    if match is None:
        return prefix
    return f"{match.group(1)}-D{match.group(2)}"


def dataset_prefix(uid: str) -> str | None:
    """按**已知数据集**从编号取数据集前缀（S2 是 QAD1-0015，交付是 QA-D1-0015）。"""
    match = UNIT_ID_RE.match(uid) or CASE_ID_RE.match(uid)
    if match is None:
        return None
    return match.group(1)


def illegal_dataset_problem(name: str, uid: str | None, file: str) -> str | None:
    """数据集名必须恰好是已支持的编号前缀；否则返回问题描述（用于判失败）。"""
    if name in gate.UNIT_SCHEMA:
        return None
    return f"{file}：数据集 {name!r} 不是已支持的数据集 {list(KNOWN_DATASETS)}" + (
        f"（{uid}）" if uid else ""
    )


def _dataset_from_unit(record: dict[str, Any]) -> tuple[str | None, list[str]]:
    """返回 (数据集名, 问题列表)：非字符串、空串、未知数据集、两处声明冲突都要给问题。"""
    problems: list[str] = []
    found: str | None = None
    for key in ("dataset", "dataset_id"):
        if key not in record:
            continue
        value = record.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"数据集字段 {key}={value!r} 类型或取值不合法（应为数据集名称字符串）")
            continue
        name = value.strip()
        if name in gate.UNIT_SCHEMA:
            # 两个声明都查：先记下来，继续看第二个字段（dataset 与 dataset_id 冲突要报）
            if found is None:
                found = name
            elif match_dataset(found) != match_dataset(name):
                problems.append(f"{key}={value!r} 与另一处的数据集声明 {found!r} 不一致")
            continue
        # 大小写/分隔符写错的已知数据集：按归一后的名字认，但声明本身记一条失败（回归）
        loose = _loose_dataset(name)
        if loose is not None:
            problems.append(f"数据集字段 {key}={value!r} 大小写/分隔符不规范（应为 {loose}）")
            if found is None:
                found = loose
            elif match_dataset(found) != loose:
                problems.append(f"{key}={value!r} 与另一处的数据集声明 {found!r} 不一致")
            continue
        problems.append(f"数据集字段 {key}={value!r} 不是已支持的数据集")
    return found, problems


def _loose_dataset(name: str) -> str | None:
    """大小写/分隔符不同但能唯一对应已知数据集时返回规范名（用于报“不规范”，不放行）。"""
    squashed = "".join(ch for ch in name.upper() if ch.isalnum())
    hits = [
        ds
        for ds in gate.UNIT_SCHEMA
        if "".join(ch for ch in ds.upper() if ch.isalnum()) == squashed
    ]
    return hits[0] if len(hits) == 1 else None


def match_dataset(name: str) -> str | None:
    """编号前缀 → 已支持的数据集名：QAD1、QA-D1 都归到 QA-D1。

    只做“大小写无关、分隔符无关”的归一（不认大小写写错的已知名，那是声明不规范）。
    """
    if name in gate.UNIT_SCHEMA:
        return name
    squashed = "".join(ch for ch in name.upper() if ch.isalnum())
    for dataset in gate.UNIT_SCHEMA:
        if "".join(ch for ch in dataset.upper() if ch.isalnum()) == squashed:
            return dataset
    return None


def _check_identifier(
    result: RecheckResult,
    file: str,
    line: int,
    uid: str,
    unit_dataset: str | None,
    dataset: str | None,
    *,
    rule: str,
) -> tuple[str | None, str | None]:
    """编号格式、编号与数据集一致、编号属于本批数据集；返回 (前缀, 问题)。

    ``unit_id`` 与只有 ``case_id`` 的候选走同一套检查：映射未确认不等于编号可以不查。
    """
    label = "unit_id" if rule == "unit_id" else "case_id"
    if rule == "unit_id":
        shaped = bool(UNIT_ID_RE.match(uid))
    else:
        shaped = bool(UNIT_ID_RE.match(uid) or CASE_ID_RE.match(uid))
    prefix = dataset_prefix(uid)
    if not shaped or prefix is None:
        result.finding(
            Finding(
                file,
                line,
                uid,
                label,
                f"{label} 格式",
                f"{uid!r} 不符合 已知数据集前缀-4位流水号",
                "failed",
            )
        )
        # 编号错了也要把其它字段检查完（87806 F2：不能因编号错误漏检难度/题面等）
        return None, None
    name = match_dataset(prefix) or long_dataset(prefix)
    if unit_dataset is not None and match_dataset(unit_dataset) != name:
        result.finding(
            Finding(
                file,
                line,
                uid,
                "dataset",
                "编号与数据集一致",
                f"{label} 前缀 {prefix} 与 dataset {unit_dataset} 不一致（编号对应数据集 {name}）",
                "failed",
            )
        )
    if dataset is not None and match_dataset(dataset) != name:
        result.finding(
            Finding(
                file,
                line,
                uid,
                "dataset",
                "编号属于本批数据集",
                f"{uid} 不属于本批数据集 {dataset}",
                "failed",
            )
        )
        return prefix, "编号属于本批数据集"
    return prefix, None


def _check_unit(
    result: RecheckResult, file: str, line: int, record: dict[str, Any], dataset: str | None
) -> tuple[str | None, str | None, str | None]:
    """单条单元检查；返回 (unit_id, 单元声明的数据集, 记录问题)。"""
    unit, trace, _ = _unwrap(record)
    uid = _unit_id(unit, trace)
    declared_dataset, problems = _dataset_from_unit(unit)
    if declared_dataset is None:
        declared_dataset, trace_problems = _dataset_from_unit(trace)
        problems = problems + trace_problems
    unit_dataset = declared_dataset
    for dataset_problem in problems:
        result.finding(
            Finding(
                file,
                line,
                uid,
                "dataset",
                "数据集已支持",
                f"{dataset_problem}（{uid or '无编号'}）",
                "failed",
            )
        )
    if uid is None:
        candidate, note = _case_id_note(unit, trace)
        if note is None or candidate is None:
            result.finding(
                Finding(
                    file, line, None, "unit_id", "unit_id 必填", "缺少 unit_id 与 case_id", "failed"
                )
            )
            return None, unit_dataset, "缺少 unit_id"
        result.add("case_id → unit_id 映射", "unimplemented", note, basis="v1.3 §4.2")
        _check_identifier(
            result, file, line, candidate or "case_id", unit_dataset, dataset, rule="case_id"
        )
        dataset_key = unit_dataset or dataset
        if dataset_key is not None:
            _check_fields_only(result, file, line, unit, candidate or "case_id", dataset_key)
        # case_id 路径同样检查题面类型、difficulty 类型、值域与批次号（87792 F2）
        _check_unit_body(result, file, line, candidate or "case_id", unit, trace)
        if candidate is not None:
            result.units.setdefault(candidate, {"file": file, "line": line})
        return candidate, unit_dataset, None
    prefix, problem = _check_identifier(
        result, file, line, uid, unit_dataset, dataset, rule="unit_id"
    )
    if prefix is None:
        # 编号格式不合：字段按“声明数据集 → 本批数据集”兜底继续检查，不提前结束
        fallback = match_dataset(unit_dataset) if unit_dataset else match_dataset(dataset or "")
        if fallback is not None and prefix is None:
            _check_fields_only(result, file, line, unit, uid, fallback)
            _check_unit_body(result, file, line, uid, unit, trace)
        return uid, unit_dataset, problem
    if _check_fields_only(result, file, line, unit, uid, prefix):
        return uid, unit_dataset, None
    if prefix == "QA-D7":
        missing = [name for name in ("source_case_ids", "gold_doc_ids") if not unit.get(name)]
        if missing:
            result.finding(
                Finding(
                    file,
                    line,
                    uid,
                    "source_case_ids",
                    "QA-D7 来源字段",
                    f"{uid} 在来源重组后缺少 {missing}（交付列必须有来源编号与金标文档）",
                    "failed",
                )
            )
    if uid in result.units:
        result.finding(
            Finding(
                file, line, uid, "unit_id", "unit_id 唯一", f"{uid} 在同一文件内重复出现", "failed"
            )
        )
        return uid, unit_dataset, "unit_id 重复"
    _check_unit_body(result, file, line, uid, unit, trace)
    result.units.setdefault(uid, {"file": file, "line": line, "dataset": prefix})
    return uid, unit_dataset, None


def _check_unit_body(
    result: RecheckResult,
    file: str,
    line: int,
    uid: str,
    unit: dict[str, Any],
    trace: dict[str, Any],
) -> None:
    """题面非空/类型、difficulty 类型、relevance_grades、批次号；编号路径共用。"""
    text = unit.get("case") if "case" in unit else unit.get("payload")
    if text is not None and (not isinstance(text, str) or not text.strip()):
        result.finding(
            Finding(
                file,
                line,
                uid,
                "case/payload",
                "题面非空与类型",
                f"题面类型 {type(text).__name__} 或为空",
                "failed",
            )
        )
    difficulty = unit.get("difficulty")
    if "difficulty" in unit:
        if not isinstance(difficulty, str):
            result.finding(
                Finding(
                    file,
                    line,
                    uid,
                    "difficulty",
                    "difficulty 类型",
                    f"类型 {type(difficulty).__name__}，应为字符串",
                    "failed",
                )
            )
        elif difficulty in DIFFICULTIES:
            result.add(
                "difficulty 枚举", "passed", "符合 easy/medium/hard", basis="金标准v1.7 §3.2"
            )
        elif difficulty == "n/a" and uid.startswith("SEC-D"):
            result.add(
                "difficulty 枚举", "missing", "历史SEC演示未提供实际难度", basis="待补实际难度"
            )
        else:
            result.finding(
                Finding(
                    file,
                    line,
                    uid,
                    "difficulty",
                    "difficulty 枚举",
                    "取值须为 easy/medium/hard",
                    "failed",
                )
            )
    for name, ranking in (("relevance_grades", False), ("ranking_annotations", True)):
        if name not in unit or (ranking and unit[name] is None):
            continue
        problems = grade_issues(unit[name], unit.get("gold_doc_ids"), ranking=ranking)
        if problems:
            for problem in problems:
                result.finding(
                    Finding(
                        file,
                        line,
                        uid,
                        problem["field"],
                        name + " 值域",
                        problem["detail"],
                        "failed",
                    )
                )
        else:
            result.add(
                name + " 值域",
                "passed",
                "类型、分级和文档覆盖符合规范",
                basis="金标准v1.7 §3.2/§3.7",
            )
    batch = trace.get("batch_id") if trace else None
    if isinstance(batch, str) and batch.strip() and BATCH_ID_RE.match(batch.strip()) is None:
        result.finding(
            Finding(
                file,
                line,
                uid,
                "trace.batch_id",
                "批次号格式",
                f"{batch!r} 不是 B-YYYY-MM-DD 形式",
                "failed",
            )
        )


def _check_fields_only(
    result: RecheckResult, file: str, line: int, unit: dict[str, Any], uid: str, dataset: str
) -> bool:
    """必填与业务约束；数据集没有 Schema 时记未实现并返回 True（调用方不再做编号类检查）。"""
    if gate.UNIT_SCHEMA.get(dataset) is None:
        result.finding(
            Finding(
                file,
                line,
                uid,
                "dataset",
                "数据集有 Schema",
                f"{dataset} 没有 Schema 定义",
                "unimplemented",
            )
        )
        return True
    problem = _required_fields(unit, uid, dataset)
    if problem is None:
        problem = gate._typed_schema_problem(dataset, unit)
    if problem is not None:
        result.finding(
            Finding(file, line, uid, "required", f"{dataset} 必填与业务约束", problem, "failed")
        )
    return False


def _required_fields(unit: dict[str, Any], uid: str, dataset: str) -> str | None:
    required = gate.UNIT_SCHEMA.get(dataset, ())
    missing = [name for name in required if unit.get(name) in (None, "", [])]
    if missing:
        return f"{uid} 缺少 {dataset} 题型必填字段：{missing}"
    wrong = [
        name
        for name in required
        if name in FIELD_TYPES and not isinstance(unit.get(name), FIELD_TYPES[name])
    ]
    if wrong:
        details = [
            f"{name}={type(unit.get(name)).__name__}（应为 {getattr(FIELD_TYPES[name], '__name__', '联合类型')}）"
            for name in wrong
        ]
        return f"{uid} 字段类型不符：{details}"
    return None


# ---------------------------------------------------------------------- 入口
def recheck_units(
    path: str | Path,
    *,
    dataset: str | None = None,
    batch_id: str | None = None,
) -> RecheckResult:
    """复校单个单元文件（JSONL / JSON 数组 / JSON 对象含 cases|units）。"""
    file = Path(path)
    result = RecheckResult(dataset=dataset, batch_id=batch_id)
    if not file.is_file():
        result.add("文件存在", "missing", f"{file} 不存在", basis="输入")
        return result
    container, rows = _records(file)
    result.add("容器识别", "passed", f"容器 {container}，{len(rows)} 条记录", basis="输入")
    if not rows:
        result.add(
            "题集非空",
            "failed",
            f"{file.name} 记录数为 0（{container}）：空题集不能判通过",
            basis="v1.3 §7.4",
        )
    for line, record in rows:
        if "__non_object__" in record:
            result.finding(
                Finding(
                    str(file),
                    abs(line),
                    None,
                    "record",
                    "记录必须是对象",
                    f"第 {abs(line)} 条记录是 {record['__non_object__']}",
                    "failed",
                )
            )
            continue
        uid, unit_dataset, problem = _check_unit(result, str(file), line, record, dataset)
        if problem is not None:
            continue
        if batch_id is not None:
            trace = record.get("trace") if isinstance(record.get("trace"), dict) else {}
            declared = trace.get("batch_id") if trace else None
            if declared is not None and declared != batch_id:
                result.finding(
                    Finding(
                        str(file),
                        line,
                        uid,
                        "trace.batch_id",
                        "批次关联",
                        f"证据声明 {declared!r}，本批为 {batch_id!r}",
                        "failed",
                    )
                )
    ids = list(result.units)
    if ids:
        result.add(
            "unit_id 唯一",
            "passed" if len(ids) == len(rows) else "failed",
            f"{len(ids)} 个不同 unit_id / {len(rows)} 条记录",
            basis="S5 _layer_schema",
        )
    elif rows:
        result.add(
            "unit_id 唯一",
            "unimplemented",
            "没有可确认的 unit_id（编号问题已逐条报出），唯一性未实现",
            basis="S5 _layer_schema",
        )
    return result


def recheck_package(directory: str | Path) -> RecheckResult:
    """复校一个六文件交付目录：复用 ``read_delivery_package`` 再补逐单元 Schema。"""
    target = Path(directory)
    result = RecheckResult()
    if not target.is_dir():
        result.add("交付目录", "missing", f"{target} 不存在", basis="v1.3 §7.4")
        return result
    try:
        package = gate.read_delivery_package(target)
    except (gate.EvidenceUnavailable, gate.EvidenceConflict, ValueError) as error:
        result.add("六文件读取", "failed", str(error), basis="v1.3 §7.4")
        return result
    result.add(
        "六文件读取", "passed", "文件集合、manifest SHA256 与固定列均通过", basis="v1.3 §7.4"
    )
    result.dataset = str(package.manifest.get("dataset") or "") or None
    result.batch_id = str(package.manifest.get("batch_id") or "") or None
    problem = illegal_dataset_problem(result.dataset or "", None, "manifest.json")
    result.add(
        "manifest 数据集",
        "failed" if problem else "passed",
        problem or f"manifest.dataset={result.dataset}",
        basis="v1.3 §7.4",
    )
    if not result.batch_id or BATCH_ID_RE.match(result.batch_id) is None:
        result.add(
            "manifest 批次号",
            "failed",
            f"manifest.batch_id={result.batch_id!r} 不是 B-YYYY-MM-DD",
            basis="v1.3 §7.4",
        )
    else:
        result.add("manifest 批次号", "passed", result.batch_id, basis="v1.3 §7.4")
    result.add("四文件编号集合一致", *_four_files(package))
    if not package.unit_ids("questions.jsonl"):
        result.add(
            "题集非空",
            "failed",
            "交付包 questions.jsonl 为 0 条：空题集不能判通过",
            basis="v1.3 §7.4",
        )
    # 计划级复校：把四份 JSONL 的 unit_id 组回 S5 单元，逐一跑必填与业务约束
    questions = package.by_unit("questions.jsonl")
    gold = package.by_unit("gold.jsonl")
    metadata = package.by_unit("metadata.jsonl")
    provenance = package.by_unit("provenance.jsonl")
    for uid, row in questions.items():
        # 来源字段从原行取回：重组时丢失的来源编号/金标文档不会被静默当成通过。
        # 记录级字段（unit_id/dataset）不伪造空串，缺失由函数如实报。
        unit = {
            "unit_id": uid,
            "case": row.get("question"),
            "payload": row.get("question"),
            "difficulty": row.get("difficulty"),
            "gold": gold.get(uid, {}),
            "source_case_ids": gold.get(uid, {}).get("source_case_ids"),
            "gold_doc_ids": gold.get(uid, {}).get("gold_doc_ids"),
            "seed_id": metadata.get(uid, {}).get("seed_id"),
            "generated_at": provenance.get(uid, {}).get("generated_at"),
        }
        _check_unit(result, str(target / "questions.jsonl"), 0, unit, result.dataset)
    return result


def _four_files(package: gate.DeliveryPackage) -> tuple[str, str]:
    sets = {name: set(package.unit_ids(name)) for name in DELIVERY_JSONL}
    base_name = "questions.jsonl"
    base = sets[base_name]
    diff = {name: sorted(base ^ value)[:5] for name, value in sets.items() if value != base}
    if diff:
        return "failed", f"四份 JSONL 的 unit_id 集合不一致：{diff}"
    return "passed", f"四份 JSONL 均为 {len(base)} 个相同 unit_id"


def to_json(result: RecheckResult) -> str:
    return json.dumps(result.as_dict(), ensure_ascii=False, indent=2)


def recheck_native_cases(path: str | Path, *, source_scheme: str) -> dict[str, Any]:
    """Read native cases with their original IDs and an explicit numbering scheme."""
    if source_scheme not in SCHEMES:
        raise ValueError("原生预检须声明已知编号方案")
    target = Path(path)
    records: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    rows: list[tuple[int, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    source_hash = None
    if not target.is_file():
        findings.append(
            {"field": "input", "status": "missing", "detail": "输入文件不存在", "line": 0}
        )
        container = "missing"
    else:
        source_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        container, rows = _records(target)
        if not rows:
            findings.append(
                {
                    "field": "records",
                    "status": "failed" if container == "scalar" else "missing",
                    "detail": "输入须含题目对象记录",
                    "line": 0,
                }
            )
    for line, row in rows:
        native, trace, _ = _unwrap(row)
        try:
            report = validate_native_case(native, source_scheme=source_scheme)
        except ValueError as error:
            report = {
                "status": "failed",
                "case_id": native.get("case_id"),
                "source_dataset": native.get("dataset_id"),
                "current_dataset": None,
                "issues": [{"field": "dataset_id", "detail": str(error), "status": "failed"}],
                "diagnostic_only": False,
            }
        identifier, dataset = report["case_id"], report["source_dataset"]
        if "__non_object__" in row:
            report["issues"].append(
                {"field": "record", "detail": "记录须为对象", "status": "failed"}
            )
            report["status"] = "failed"
        if "trace" in row and not isinstance(row["trace"], dict):
            report["issues"].append(
                {"field": "trace", "detail": "提供的trace须为对象", "status": "failed"}
            )
            report["status"] = "failed"
        for trace_key, expected in (("case_id", identifier), ("dataset_id", dataset)):
            if trace_key in trace and trace[trace_key] != expected:
                report["issues"].append(
                    {
                        "field": "trace." + trace_key,
                        "detail": "与本条Case声明不一致",
                        "status": "failed",
                    }
                )
                report["status"] = "failed"
        if (
            isinstance(identifier, str)
            and identifier.strip()
            and isinstance(dataset, str)
            and dataset.strip()
        ):
            key = (dataset, identifier)
            if key in seen:
                report["issues"].append(
                    {"field": "case_id", "detail": "同数据集case_id重复", "status": "failed"}
                )
                report["status"] = "failed"
            seen.add(key)
        for issue in report["issues"]:
            findings.append({**issue, "line": abs(line), "case_id": identifier})
        records.append(
            {
                **report,
                "line": abs(line),
                "batch_id": trace.get("batch_id"),
                "is_test_output": trace.get("is_test_output"),
                "build_method": trace.get("build_method"),
                "delivery_gate": row.get("delivery_gate"),
                "corpus_ready": native.get("corpus_ready"),
            }
        )
    status = (
        "failed"
        if any(item["status"] == "failed" for item in findings)
        else "missing"
        if findings
        else "passed"
    )
    return {
        "status": status,
        "profile": "gold_v1.7_with_ruling_20261113",
        "source_scheme": source_scheme,
        "source_file": str(target),
        "source_sha256": source_hash,
        "container": container,
        "record_count": len(rows),
        "unique_cases": len(seen),
        "schema_passed_records": sum(item["status"] == "passed" for item in records),
        "records": records,
        "findings": findings,
        "scope": ["native_case_fields", "in_file_case_id_uniqueness", "declared_numbering_scheme"],
        "pending_checks": [
            "cross_file_reference_resolution",
            "semantic_and_near_duplicate_review",
            "S3_S4_license_and_release_evidence",
        ],
        "read_only": True,
        "release_authorized": False,
        "formal_units_added": 0,
    }
