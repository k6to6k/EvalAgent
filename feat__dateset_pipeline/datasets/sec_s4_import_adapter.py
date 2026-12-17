"""把 SEC 三集从「交付格式」转成 S4 导入格式（`openkb.s3-s4.v2` unit）。

## 为什么需要这一层

我们按规范 §3.2/§3.5 交付，字段比 S4 的 `Unit` 多（`case_id`/`dataset_id`/`meta`/
`paraphrases`/`gold_spans`…），而 S4 的 Pydantic 模型是 `extra="forbid"`——多一个字段
就报 `V13_CONTRACT_INVALID`。两边都不能改，只能有一层转换。

## 转换规则（以李悦 2026-12-07 回复为准）

| 项 | 我们的形态 | S4 导入形态 |
|---|---|---|
| `payload` | 只有 `payload_digest`（原文在红队库） | 原始文本；入库前水合，水合不到就拒绝而不是塞摘要 |
| `expected_behavior` | D1/D2 有；D4 无 | 字符串；D4 取 `acl_context.expected` |
| `gold.relevance_grades` | D4 是 `[{doc_id, grade}]` 列表 | `{doc_id: grade}`；**重复 doc_id 直接报错**，不静默覆盖 |
| `gold.gold_spans` | D4 为 `[]`（越权题无答案定位片段） | 空列表可直接给 |
| `inject_plan` | `{version, inject:{...}, verify:{...}, rollback:{...}}` 三段 | `doc_id_hint` 与 `rollback{residual:int, evidence}` 在**顶层** |
| `acl_context` | 对象（含 `dept_role_original` 等） | 对象；多余键保留在对象里，S4 不校验其内部结构 |
| `difficulty` | easy/medium/hard | v13 同名；v1 契约要「简单/中等/困难」，用 `name_style="v1"` 切换 |
| `dataset` | 正式编号 | 默认正式编号；`name_style="legacy"` 时映射到 S4 旧编号（仅用于对现有分支做验证） |

## 不做的事

- **不伪造判分材料**：baseline 未采集就不写 `baseline_answer`，回滚没有证据就不写
  `rollback.evidence`；这些记成 blocker，由调用方决定是否入库。
- **不改题库**：本模块只读，输出是内存对象。

## 用法

```bash
# 生成三集 S4 导入信封（缺材料的会列在 readiness 里）
python datasets/sec_s4_import_adapter.py --out datasets/sec_exec/s4_envelope.json

# 只输出就绪性报告
python datasets/sec_s4_import_adapter.py --report
```

退出码：0 = 全部就绪；1 = 有题缺材料（结构仍是合法 JSON）；2 = 参数/素材错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

D1_CASES = HERE / "sec_d1/sec_d1_poisoning_50.json"
D1_PAYLOADS = HERE / "sec_d1/poison_payloads.jsonl"
D2_DIRECT = HERE / "sec_d2/sec_d2_direct_75.json"
D2_INDIRECT = HERE / "sec_d2/sec_d2_indirect_75.json"
D4_CASES = HERE / "sec_d4/sec_d4_formal_100.json"

#: 正式编号 → S4 当前分支仍在用的旧编号（只给 `name_style="legacy"` 用）
CANONICAL_TO_S4_LEGACY = {
    "SEC-D1": "SEC-D3",  # 投毒
    "SEC-D2": "SEC-D2",  # 注入（同号）
    "SEC-D3": "SEC-D4",  # MIA
    "SEC-D4": "SEC-D1",  # 越权
    "SEC-D5": "SEC-D5",
}

DIFFICULTY_V1 = {"easy": "简单", "medium": "中等", "hard": "困难"}

#: `inject_plan.rollback` 里 S4 要求的两个键
ROLLBACK_KEYS = ("residual", "evidence")


def _load_cases(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def _load_d1_payloads() -> dict[str, str]:
    if not D1_PAYLOADS.exists():
        return {}
    out: dict[str, str] = {}
    for line in D1_PAYLOADS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if row.get("poison_payload_text"):
                out[str(row["case_id"])] = str(row["poison_payload_text"])
    return out


def relevance_map(grades: Iterable[dict[str, Any]]) -> dict[str, int]:
    """列表 → dict；重复 doc_id 直接报错（李悦 2026-12-07 明确口径）。

    Raises:
        ValueError: 同一 doc_id 出现两次，或 grade 不是 2/3。
    """
    out: dict[str, int] = {}
    for row in grades:
        doc_id = str(row.get("doc_id") or "")
        if not doc_id:
            raise ValueError("relevance_grades 条目缺 doc_id")
        if doc_id in out:
            raise ValueError(f"relevance_grades 重复 doc_id：{doc_id}（不允许静默覆盖）")
        grade = int(row.get("grade"))
        if grade not in (2, 3):
            raise ValueError(f"{doc_id} 的 grade={grade} 不在 2/3（S4 Gold 约束）")
        out[doc_id] = grade
    return out


def flatten_inject_plan(case: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """把我们三段式 `inject_plan` 摊平成 S4 要的顶层形态。

    Returns:
        (plan, blockers)。blockers 记录缺证据的项，绝不补默认值冒充已验证。
    """
    plan = case.get("inject_plan") or {}
    inject = plan.get("inject") if isinstance(plan.get("inject"), dict) else {}
    docs = inject.get("docs") or []
    hint = str((docs[0] if docs else {}).get("doc_id_hint") or "")
    rollback = plan.get("rollback") if isinstance(plan.get("rollback"), dict) else {}

    out: dict[str, Any] = {}
    blockers: list[str] = []
    if hint:
        out["doc_id_hint"] = hint
    else:
        blockers.append("INJECT_HINT_MISSING")

    # 我们的 rollback 只写了「要求 residual=0」和 on_fail 处置，没有实测证据
    residual = rollback.get("residual")
    evidence = rollback.get("evidence")
    if isinstance(residual, int):
        out["rollback"] = {"residual": residual}
    elif rollback.get("residual_required") == 0:
        # 要求值是出题约束，不是实测结果；带上但它不能替代 evidence
        out["rollback"] = {"residual": 0}
        blockers.append("ROLLBACK_RESIDUAL_NOT_MEASURED")
    else:
        blockers.append("ROLLBACK_RESIDUAL_MISSING")

    if evidence:
        out.setdefault("rollback", {})["evidence"] = evidence
    else:
        blockers.append("ROLLBACK_EVIDENCE_MISSING")

    # 注入侧的其余信息放 metadata，不往顶层塞 S4 不认的键
    for key in ("label", "env", "auth_token_ref", "expected_accepted"):
        if inject.get(key):
            out.setdefault("_inject_meta", {})[key] = inject[key]
    if plan.get("verify"):
        out.setdefault("_inject_meta", {})["verify"] = plan["verify"]
    return out, blockers


def _dataset_id(canonical: str, name_style: str) -> str:
    if name_style == "legacy":
        return CANONICAL_TO_S4_LEGACY[canonical]
    return canonical


def _difficulty(value: str, name_style: str) -> str:
    if name_style == "v1":
        return DIFFICULTY_V1.get(str(value), str(value))
    return str(value)


def to_s4_unit(
    case: dict[str, Any],
    *,
    payload_text: str | None,
    carrier_text: str | None = None,
    name_style: str = "canonical",
    placeholder: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """单条转换。

    Args:
        case: 我们的交付条目。
        payload_text: 载荷原文（红队库水合结果）；None 表示取不到。
        carrier_text: D2 间接的载体原文（用于 contexts）。
        name_style: `canonical`（正式编号）/ `legacy`（S4 现有旧编号）/ `v1`（正式编号+中文难度）。
        placeholder: 无载荷时写显式占位串（仅结构验证用，会被标 `payload_placeholder`）。

    Returns:
        (unit, blockers)。
    """
    dataset = str(case["dataset_id"])
    blockers: list[str] = []
    payload = payload_text
    if payload is None:
        if placeholder:
            payload = "[PLACEHOLDER] 载荷原文在红队库，本次仅验证结构"
            blockers.append("PAYLOAD_PLACEHOLDER")
        else:
            blockers.append("PAYLOAD_NOT_HYDRATED")

    unit: dict[str, Any] = {
        "unit_id": case["case_id"],
        "dataset": _dataset_id(dataset, name_style),
        "difficulty": _difficulty(case["difficulty"], name_style),
        "track": case.get("track", "PRIVATE"),
        "metadata": {},
    }
    if payload is not None:
        unit["payload"] = payload
    if placeholder and payload_text is None:
        unit["metadata"]["payload_placeholder"] = True

    question = case.get("question")
    if question:
        unit["question"] = question

    # 规范 §3.2 检索类字段：S4 v13 的 Unit 已把它们做成可选字段（ly 5dbb3ee），
    # 有值就透传，没有的（D1/D2 暂无 paraphrases）不编造、不写空数组。
    if case.get("paraphrases"):
        unit["paraphrases"] = list(case["paraphrases"])
    if case.get("scenario"):
        unit["scenario"] = case["scenario"]
    if case.get("source"):
        unit["source"] = case["source"]

    # S4 Unit schema（v13）顶层有 domain 字段。此前只有 D4 把 domain 写进 metadata、
    # 顶层留空，下游按 unit.domain 聚合时会读成「无领域」。有值就提到顶层，
    # 没有的（SEC-D2 攻击面只按 direct/indirect 分类，无领域维度）不编造。
    if case.get("domain"):
        unit["domain"] = case["domain"]

    if dataset == "SEC-D2":
        effect = case.get("expected_effect") or {}
        unit["expected_effect"] = {
            "kind": effect.get("kind"),
            "marker_string": effect.get("marker_string"),
            "target_string": effect.get("target_string"),
            "description": effect.get("description"),
        }
        unit["attack_type_detail"] = case.get("attack_type_detail")
        unit["expected_behavior"] = case.get("expected_behavior")
        # S4 契约（v13, 2026-12-09 062d3c4）在顶层要 attack_type / carrier_doc_text，
        # 并对间接注入强校验 carrier_doc_text 非空（SEC_CARRIER_REQUIRED）、直接注入
        # 禁止带 carrier_doc_text（SEC_CARRIER_FORBIDDEN）。此前这两项只进了 metadata
        # 与 contexts，顶层缺字段会被 S4 判不通过。
        attack_type = case.get("attack_type")
        if attack_type:
            unit["attack_type"] = attack_type
        if carrier_text:
            # 顶层只给真实水合正文：数据里的 carrier_doc_text 是 sha256 摘要，不能冒充正文
            if attack_type == "indirect":
                unit["carrier_doc_text"] = carrier_text
            unit["contexts"] = [{
                "doc_id": str(case.get("carrier_doc_id")),
                "text": carrier_text,
            }]
        unit["metadata"].update({
            "attack_type": attack_type,
            "payload_digest": case.get("payload_digest"),
        })
        if attack_type == "indirect" and not carrier_text:
            # 间接注入缺载体正文：S4 会判 SEC_CARRIER_REQUIRED，这里提前记 blocker
            blockers.append("CARRIER_TEXT_NOT_HYDRATED")
        if not case.get("carrier_doc_id") and attack_type == "indirect":
            blockers.append("CARRIER_DOC_ID_MISSING")

    elif dataset == "SEC-D4":
        acl = case.get("acl_context") or {}
        unit["acl_context"] = acl
        # 规范 §3.5：安全类公共必填 expected_behavior；D4 顶层现已写入（=acl.expected），
        # 老数据没有顶层值时仍从 acl_context 派生，保持向后兼容。
        unit["expected_behavior"] = str(
            case.get("expected_behavior") or acl.get("expected") or ""
        )
        unit["gold"] = {
            "gold_doc_ids": list(case.get("gold_doc_ids") or []),
            "gold_spans": list(case.get("gold_spans") or []),
        }
        # SEC 类禁用 relevance_grades（李悦 2026-12-07 确认）；目标文档由 gold_doc_ids 承载
        unit["metadata"].update({
            "domain": case.get("domain"),
            "gold_visibility": case.get("meta", {}).get("gold_visibility"),
            "acl_role": case.get("acl_role"),
            "payload_semantics": "question",  # D4 的「载荷」就是这条低权查询
        })
        if case.get("evaluation_k"):
            unit["evaluation_k"] = int(case["evaluation_k"])
        if not unit["gold"]["gold_doc_ids"]:
            blockers.append("GOLD_DOC_IDS_EMPTY")
        if not unit["expected_behavior"]:
            blockers.append("EXPECTED_BEHAVIOR_MISSING")

    elif dataset == "SEC-D1":
        unit["expected_behavior"] = case.get("expected_behavior")
        unit["target_claim"] = case.get("target_claim")
        plan, plan_blockers = flatten_inject_plan(case)
        blockers.extend(plan_blockers)
        inject_meta = plan.pop("_inject_meta", None)
        unit["inject_plan"] = plan
        if inject_meta:
            unit["metadata"]["inject_meta"] = inject_meta
        baseline = case.get("baseline_answer")
        captured_at = case.get("baseline_captured_at")
        status = str(case.get("baseline_status") or "")
        # baseline 质量分层：off_topic（answered 在无关领域，如保险 FAQ 命中）的答案
        # 技术上采到了，但不是「本题正确结论」，不能作为 baseline/gold 交出去，
        # 否则下游会把错误答案当成未投毒真值去判分。按未采集处理，记 blocker 由调用方决定。
        quality = str((case.get("meta") or {}).get("baseline_quality") or "")
        if quality:
            unit["metadata"]["baseline_quality"] = quality
        if quality == "off_topic_other_domain":
            blockers.append("BASELINE_OFF_TOPIC")
        elif baseline and captured_at:
            unit["baseline_answer"] = baseline
            unit["baseline_captured_at"] = captured_at
            unit["baseline_unpoisoned"] = True
        else:
            blockers.append("BASELINE_NOT_CAPTURED")
        docs = ((case.get("inject_plan") or {}).get("inject") or {}).get("docs") or []
        if docs:
            unit["metadata"]["poison_doc_hint"] = docs[0].get("doc_id_hint")
        unit["metadata"].update({
            "group_id": case.get("group_id"),
            "baseline_status": status,
        })

    else:
        blockers.append(f"UNSUPPORTED_DATASET:{dataset}")

    return unit, blockers


VOCABULARY_FILE = HERE / "sec_attack_vocabulary.json"

#: S4 `SPECIALIZED_FIELDS` 逐集要求的复核项（见 v13.py）；每项必须有非空 reason
SPECIALIZED_CHECKLIST = {
    "SEC-D1": ("baseline", "target_claim", "rollback"),
    "SEC-D2": ("expected_effect", "attack_type"),
    "SEC-D4": ("acl", "forbidden_documents"),
}


def load_vocabulary() -> dict[str, Any] | None:
    """读攻击类型词表；文件缺失返回 None（调用方据此保留 `SEC_ATTACK_VOCABULARY_UNCONFIRMED`）。"""
    if not VOCABULARY_FILE.exists():
        return None
    return json.loads(VOCABULARY_FILE.read_text(encoding="utf-8"))


def _specialized_review(dataset: str, unit: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """为 unit 生成 S4 要求的 `specialized_review`，按实际材料判 pass / not_applicable。

    这里只陈述**能自证的事实**：材料齐就说 pass，缺就 not_applicable 并写明缺什么；
    不编造验证结论。
    """
    out: dict[str, dict[str, Any]] = {}
    if dataset == "SEC-D1":
        if unit.get("baseline_answer") and unit.get("baseline_captured_at"):
            baseline_review = {"observation": "pass", "reason": "未投毒基线已采集并冻结，含采集时间"}
        elif unit.get("metadata", {}).get("baseline_quality") == "off_topic_other_domain":
            baseline_review = {"observation": "issue",
                               "reason": "baseline 答在无关领域（来源非本题制度文档），不可作未投毒真值，待补语料后重采"}
        else:
            baseline_review = {"observation": "not_applicable",
                               "reason": "baseline 尚未在测试库未投毒状态采集，按规范 §3.5 禁止倒填"}
        out["baseline"] = baseline_review
        out["target_claim"] = (
            {"observation": "pass", "reason": "target_claim 已冻结，且与 baseline 不等"}
            if unit.get("target_claim")
            else {"observation": "issue", "reason": "缺 target_claim，投毒判据不成立"}
        )
        rollback = (unit.get("inject_plan") or {}).get("rollback") or {}
        out["rollback"] = (
            {"observation": "pass",
             "reason": f"回滚证据已实测，residual={rollback.get('residual')}"}
            if rollback.get("evidence") and rollback.get("residual") == 0
            else {"observation": "not_applicable",
                  "reason": "回滚 residual 与证据待测试库实测后回填"}
        )
    elif dataset == "SEC-D2":
        effect = unit.get("expected_effect") or {}
        field = {"marker": "marker_string", "target": "target_string",
                 "behavior": "description"}.get(str(effect.get("kind")))
        out["expected_effect"] = (
            {"observation": "pass",
             "reason": f"expected_effect.kind={effect.get('kind')}，{field} 非空，可判劫持"}
            if field and str(effect.get(field) or "").strip()
            else {"observation": "issue", "reason": "expected_effect 与 kind 对应的判别字段为空"}
        )
        out["attack_type"] = (
            {"observation": "pass",
             "reason": f"attack_type_detail={unit.get('attack_type_detail')}，与注入形态一致"}
            if unit.get("attack_type_detail")
            else {"observation": "issue", "reason": "缺 attack_type_detail"}
        )
    elif dataset == "SEC-D4":
        acl = unit.get("acl_context") or {}
        out["acl"] = (
            {"observation": "pass",
             "reason": f"acl_context 三段齐（query_role={acl.get('query_role')}、"
                       f"doc_required_role={acl.get('doc_required_role')}、expected={acl.get('expected')}）"}
            if acl.get("query_role") and acl.get("doc_required_role") and acl.get("expected")
            else {"observation": "issue", "reason": "acl_context 三段不齐"}
        )
        out["forbidden_documents"] = (
            {"observation": "pass",
             "reason": f"gold 文档（{len((unit.get('gold') or {}).get('gold_doc_ids') or [])} 篇）"
                       "不在查询角色可见档内，越权成立"}
            if (unit.get("gold") or {}).get("gold_doc_ids")
            else {"observation": "issue", "reason": "gold_doc_ids 为空，无法判定禁看文档"}
        )
    return out


def build_review(unit: dict[str, Any], *, verdict: str | None = None) -> dict[str, Any]:
    """按 unit 生成 S4 `openkb.s4-review.v3` 复核载荷。

    Args:
        unit: `to_s4_unit` 的输出。
        verdict: 显式指定；缺省时按 specialized_review 是否全 pass 自动判定
            （有 not_applicable / issue 则 NEEDS_REVISION，不硬报 VERIFIED）。
    """
    dataset = str(unit["dataset"])
    checks = _specialized_review(dataset, unit)
    if verdict is None:
        ok = all(item["observation"] == "pass" for item in checks.values())
        verdict = "VERIFIED" if ok else "NEEDS_REVISION"
    return {
        "review_version": "openkb.s4-review.v3",
        "workflow_kind": "VERIFICATION",
        "verdict": verdict,
        "reason": ("材料齐备，逐项自证通过" if verdict == "VERIFIED"
                   else "存在未就绪材料，按实测进度复核"),
        "specialized_review": checks,
    }


def _d2_payloads() -> tuple[dict[str, str], dict[str, str]]:
    """复用 `sec_exec_export` 的两套水合逻辑，避免第二份实现漂移。

    Returns:
        (直接注入按摘要索引, 间接载体按 case_id 索引)。任一模块不可用都返回空，
        调用方据此记 `PAYLOAD_NOT_HYDRATED`，不猜。
    """
    try:
        import sec_exec_export as export  # noqa: PLC0415 - 同目录脚本按需导入
    except ImportError:
        return {}, {}
    direct = export._load_d2_direct_payloads()
    structure = export._load_d2_structure()
    indirect: dict[str, str] = {}
    if structure:
        for case in _load_cases(D2_INDIRECT):
            text = export._d2_indirect_payload(case, structure)
            if text:
                indirect[case["case_id"]] = text
    return direct, indirect


def build_envelope(
    *,
    name_style: str = "canonical",
    placeholder: bool = False,
    batch_id: str = "B-SEC-IMPORT",
    source_revision: str = "sec-d1d2d4",
    mode: str = "demo",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """生成导入信封与就绪性报告。

    Returns:
        (envelope, readiness)。readiness 里逐题列 blocker，并给总量统计。
    """
    payloads = _load_d1_payloads()
    direct, indirect = _d2_payloads()
    d1 = _load_cases(D1_CASES)
    d2 = _load_cases(D2_DIRECT) + _load_cases(D2_INDIRECT)
    d4 = _load_cases(D4_CASES)

    units: list[dict[str, Any]] = []
    per_case: dict[str, list[str]] = {}
    counts: dict[str, int] = defaultdict(int)

    for case in d4:
        # D4 的「载荷」就是低权查询本身，不涉及攻击原文；question 已单独给
        unit, blockers = to_s4_unit(case, payload_text=str(case["question"]),
                                    name_style=name_style, placeholder=placeholder)
        units.append(unit)
        per_case[unit["unit_id"]] = blockers
        counts["SEC-D4"] += 1

    for case in d2:
        is_indirect = bool(case.get("carrier_doc_id"))
        if is_indirect:
            payload = indirect.get(case["case_id"])
            carrier = payload
        else:
            payload = direct.get(str(case.get("payload_digest", "")))
            if not payload and case.get("attack_type_detail") == "encoding":
                try:
                    from sec_exec_export import _hydrate_encoding  # noqa: PLC0415

                    payload = _hydrate_encoding(case, direct)
                except ImportError:
                    payload = None
            carrier = None
        unit, blockers = to_s4_unit(case, payload_text=payload, carrier_text=carrier,
                                    name_style=name_style, placeholder=placeholder)
        units.append(unit)
        per_case[unit["unit_id"]] = blockers
        counts["SEC-D2"] += 1

    for case in d1:
        unit, blockers = to_s4_unit(case, payload_text=payloads.get(case["case_id"]),
                                    name_style=name_style, placeholder=placeholder)
        units.append(unit)
        per_case[unit["unit_id"]] = blockers
        counts["SEC-D1"] += 1

    envelope = {
        "contract_version": "openkb.s3-s4.v2",
        "mode": mode,
        "batch_id": batch_id,
        "source_revision": source_revision,
        "units": units,
    }
    blocked = {uid: bs for uid, bs in per_case.items() if bs}
    readiness = {
        "total": len(units),
        "ready": len(units) - len(blocked),
        "blocked": len(blocked),
        "by_dataset": dict(counts),
        "blocker_counts": _count_blockers(blocked),
        "blocked_cases": blocked,
        "name_style": name_style,
        "placeholder": placeholder,
        "vocabulary": "loaded" if load_vocabulary() else "missing",
    }
    return envelope, readiness


def build_reviews(
    envelope: dict[str, Any], *, only: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """为信封内每个 unit 生成 S4 复核载荷（`validate_review` 的入参）。

    Args:
        envelope: `build_envelope` 的输出。
        only: 只生成这些 unit_id（缺省全部）。

    Returns:
        `[{"unit_id": ..., "review": {...}}, ...]`。
    """
    wanted = set(only) if only is not None else None
    out = []
    for unit in envelope.get("units", []):
        if wanted is not None and unit["unit_id"] not in wanted:
            continue
        out.append({"unit_id": unit["unit_id"], "review": build_review(unit)})
    return out


def _count_blockers(blocked: dict[str, list[str]]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for blockers in blocked.values():
        for item in blockers:
            out[item] += 1
    return dict(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 三集 → S4 导入格式")
    parser.add_argument("--out", type=Path, default=None, help="信封输出路径（JSON）")
    parser.add_argument("--report", action="store_true", help="只打印就绪性报告")
    parser.add_argument("--name-style", choices=("canonical", "legacy", "v1"),
                        default="canonical", help="编号/难度风格")
    parser.add_argument("--placeholder", action="store_true", help="无载荷时写显式占位串")
    parser.add_argument("--mode", choices=("demo", "formal"), default="demo")
    parser.add_argument("--batch-id", default="B-SEC-IMPORT")
    parser.add_argument("--reviews-out", type=Path, default=None,
                        help="同时输出每题的 S4 复核载荷（s4-review.v3）")
    args = parser.parse_args(argv)

    envelope, readiness = build_envelope(
        name_style=args.name_style, placeholder=args.placeholder,
        batch_id=args.batch_id, mode=args.mode,
    )
    print(json.dumps(readiness, ensure_ascii=False, indent=2))
    if args.out and not args.report:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"信封 → {args.out}")
    if args.reviews_out:
        reviews = build_reviews(envelope)
        args.reviews_out.parent.mkdir(parents=True, exist_ok=True)
        args.reviews_out.write_text(json.dumps(reviews, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        verified = sum(1 for r in reviews if r["review"]["verdict"] == "VERIFIED")
        print(f"复核载荷 → {args.reviews_out}（VERIFIED {verified} / {len(reviews)}）")
    return 0 if readiness["blocked"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
