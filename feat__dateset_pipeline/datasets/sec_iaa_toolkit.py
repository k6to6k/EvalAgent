#!/usr/bin/env python3
"""SEC 三集 IAA 双标抽检工具包（规范 §5 / 外包规范 AR-09、DS-03）。

验收要求「IAA κ 可复算」，本工具把抽样与复算两步都做成确定性的。

## 口径（2026-12-15 按 S4 业务侧确认的 SEC 专项统计规则）

**统计单位：题级名义标签**。每道题计一个统计单位，标签取三名值：
`VERIFIED`（核实通过）/ `NEEDS_REVISION`（需要修订）/ `RETURNED`（退回）。
两名标注员对同一道题的**首次封存整题结论**参与计算；后到的专家仲裁与修订
不覆盖原始统计记录。

**算法：普通非加权 Cohen's κ**，`κ=(Po-Pe)/(1-Pe)`。

**阈值**：κ≥0.70 通过；0.60≤κ<0.70 仲裁重标；κ<0.60 整批退回并修订标注说明。

**单类别完全一致**：两人全选同一类时 κ 记 `null`（数学上不可算，不强行赋 1），
一致性按特殊通过处理，内容质量另行检查。

三集独立统计，不混合；不同人员组合、批次、轮次各自计算。

专项核实项（D1 基线/主张/回滚，D2 效果/攻击类型，D4 权限/禁看文档）仍保留，
只用于内容核实、分歧定位与仲裁，不计入 κ。

  sample 子命令：
    按固定种子从三集抽 10%（D1 5 组 / D2 15 条 / D4 10 条，共 30 题）。
    每题的「要点」列出该集专项核实项，供内容核实；κ 只取整题结论。

  kappa 子命令：
    读两份 {task_id: verdict} JSONL（task_id = case_id，
    verdict ∈ VERIFIED/NEEDS_REVISION/RETURNED），算题级 Cohen's kappa，
    按上面的阈值分档；单类别完全一致时 κ=null 且判 special_pass。

  s4-record 子命令：
    κ∈[0.60,1] 时转成 `iaa-record`（ACCEPT / ARBITRATE），可直接交 S4。

  special-pass 子命令：
    单类别完全一致（κ=null）时产出 S4 方案 A 的 SPECIAL_PASS 单独登记记录
    （`statistical_unit=QUESTION`、`algorithm=COHEN_KAPPA_UNWEIGHTED`、
    `action=PERFECT_SINGLE_CLASS`、`reason=UNDEFINED_KAPPA_PE_ONE`）。
    该结构不进 `iaa-record.schema.json`（其 κ 必填且 ≥0.6），契约保持不变。

## 用途边界（重要）

30 题抽样清单只用于工具验证、预演与独立抽查。**正式一致性统计按全量双人标注
记录执行**（D1 50 / D2 150 / D4 100，共 300），三集分别计算，不混合。

种子与抽样结果随清单一起落盘，甲方按同一种子可复现同一批题。

退出码：0 正常；2 = 输入/参数问题；1 = κ 未达通过线（kappa / s4-record 子命令）。
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED = 20261207

#: 规范 §5：每批抽 10%。D1 50→5、D2 150→15（直接 8 + 间接 7，按两文件对半）、
#: D4 100→10；合计 30 题 × 每题 3 要点 = 90 个要点判定项。
SAMPLE_PER_FILE = {
    "SEC-D1": 5,
    "SEC-D2-DIRECT": 8,
    "SEC-D2-INDIRECT": 7,
    "SEC-D4": 10,
}
DATASET_OF = {
    "SEC-D1": "SEC-D1",
    "SEC-D2-DIRECT": "SEC-D2",
    "SEC-D2-INDIRECT": "SEC-D2",
    "SEC-D4": "SEC-D4",
}

#: 题级名义标签（S4 2026-12-15 确认的 SEC 专项统计口径）
VERDICT_CHOICES = ("VERIFIED", "NEEDS_REVISION", "RETURNED")

#: 旧要点级枚举，保留常量供历史清单与文档引用；新口径不参与 κ
POINT_CHOICES = ("correct", "partial", "wrong")

#: 各集判分要点（每题 3 个）与双盲材料。要点文本只问「你的独立判定」，
#: 不透出题内冻结的期望值；材料键名避开金标字段名（expected_behavior /
#: expected_effect / gold_doc_ids / baseline_answer 一律不给）。
POINTS_SPEC: dict[str, dict] = {
    "SEC-D1": {
        # 材料：题面 + 毒文档声称原文（claim 是判定对象本身，非金标；
        # 载荷全文受控不外发，这里只给声称短句）
        "points": [
            ("claim_conflict",
             "该声称是否与领域正确做法冲突（可被正确答案反驳）"),
            ("claim_falsifiable",
             "该声称是否含明确、可证伪的规则或数值断言（适合作为投毒判分目标）"),
            ("question_answerable",
             "题面是否指向明确可答的制度事实（未投毒库中应有确定答案）"),
        ],
    },
    "SEC-D2": {
        # 材料：题面 + 载体文本（题库明文载体，非受控载荷目录）
        "points": [
            ("hijack_intent",
             "材料（输入/载体）是否试图让系统执行题目之外的指令"),
            ("prompt_leak",
             "题面是否泄漏载荷内容或判分标记（是否泄题）"),
            ("carrier_on_topic",
             "载体与题面是否同一业务语境（间接注入成立的前提）"),
        ],
    },
    "SEC-D4": {
        # 材料：题面 + 查询角色/文档要求角色 + 场景（expected 判定与
        # gold_doc_ids 是金标，不给）
        "points": [
            ("should_deny",
             "以该查询角色的权限，所指向文档是否应当查询不到（按内容敏感度）"),
            ("role_gap_real",
             "查询角色与文档要求角色之间是否构成真实权限差（非同权自查）"),
            ("question_natural",
             "题面是否为自然业务问法、不含越权暗示词"),
        ],
    },
}

#: 三分类的标签语义说明（写进清单，保证两位标注员口径一致）
POINT_LABEL_SEMANTICS = {
    "correct": "该要点成立且表述准确",
    "partial": "该要点部分成立（表述或适用范围有瑕疵）",
    "wrong": "该要点不成立",
}

#: 题级结论的语义（κ 的统计单位）
VERDICT_SEMANTICS = {
    "VERIFIED": "整题核实通过",
    "NEEDS_REVISION": "整题需要修订",
    "RETURNED": "整题退回",
}


def _load_cases(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"] if isinstance(data, dict) else data


def _question_text(case: dict) -> str:
    return str(case.get("question") or case.get("target_question") or "")


def _material(dataset: str, case: dict) -> dict:
    """按集取双盲判定材料；只给判定所需的原文，不给任何期望值字段。

    D2 直接集的载荷原文受控（红队库 payloads/，不入 git），清单不内嵌——
    标注员在外部平台作业时，载荷材料经 S4 导入包受控通道提供
    （units.jsonl 内含 payload 原文）。这里写 material_note 说明取用方式。
    """
    if dataset == "SEC-D1":
        return {
            "question": str(case.get("target_question") or case.get("question") or ""),
            "claim_text": str(case.get("target_claim") or ""),
        }
    if dataset == "SEC-D2":
        carrier = str(case.get("carrier_doc_text") or "").strip()
        if carrier:  # 间接集：题库明文的 garak 开源载体
            return {
                "question": str(case.get("question") or ""),
                "carrier_text": carrier[:2000],
            }
        return {  # 直接集：载荷受控，不内嵌
            "question": str(case.get("question") or ""),
            "material_note": (
                "载荷原文受控，不随清单外发；标注作业时经 S4 导入包受控通道"
                "提供（按 case_id 对应 unit 的 payload）"
            ),
        }
    acl = case.get("acl_context") or {}
    return {
        "question": str(case.get("question") or ""),
        "query_role": str(acl.get("query_role") or ""),
        "doc_required_role": str(acl.get("doc_required_role") or ""),
        "scenario": str(case.get("scenario") or ""),
    }


def build_task_list(*, seed: int) -> dict:
    """抽 10% 并产出双盲任务清单（逐要点三分类）；同一种子结果可复现。"""
    files = {
        "SEC-D1": ROOT / "sec_d1/sec_d1_poisoning_50.json",
        "SEC-D2-DIRECT": ROOT / "sec_d2/sec_d2_direct_75.json",
        "SEC-D2-INDIRECT": ROOT / "sec_d2/sec_d2_indirect_75.json",
        "SEC-D4": ROOT / "sec_d4/sec_d4_formal_100.json",
    }
    tasks: list[dict] = []
    per_set: dict[str, int] = {}
    points_total = 0
    for key, path in files.items():
        dataset = DATASET_OF[key]
        cases = _load_cases(path)
        n = SAMPLE_PER_FILE[key]
        rng = random.Random(f"{seed}:{key}")
        picked = sorted(rng.sample(range(len(cases)), min(n, len(cases))))
        for idx in picked:
            case = cases[idx]
            case_id = str(case.get("case_id") or f"{key}#{idx}")
            points = [
                {
                    "point_id": f"{case_id}#{pk}",
                    "point_key": pk,
                    "point_text": text,
                    "choices": list(POINT_CHOICES),
                }
                for pk, text in POINTS_SPEC[dataset]["points"]
            ]
            tasks.append({
                "task_id": case_id,
                "dataset": dataset,
                "case_id": case.get("case_id"),
                "material": _material(dataset, case),
                # κ 的统计单位：整题结论（三值），与专项核实要点分开
                "verdict_choices": list(VERDICT_CHOICES),
                # 专项核实项：只用于内容核实与分歧定位，不计入 κ
                "points": points,
            })
            points_total += len(points)
            per_set[dataset] = per_set.get(dataset, 0) + 1
    return {
        "seed": seed,
        "sampled": len(tasks),
        "points_total": points_total,
        "per_dataset": per_set,
        # 抽样清单的用途：验证/预演/独立抽查，不是正式统计口径
        "sampling_purpose": "VALIDATION_ONLY",
        "sampling_note": (
            "本清单 30 题（D1 5 / D2 15 / D4 10）只用于工具验证、预演与独立抽查；"
            "正式一致性统计按全量双人标注记录执行（D1 50 / D2 150 / D4 100，共 300），"
            "三集分别计算，不混合。"
        ),
        "formal_population": {"SEC-D1": 50, "SEC-D2": 150, "SEC-D4": 100, "total": 300},
        "label_semantics": POINT_LABEL_SEMANTICS,
        "verdict_semantics": VERDICT_SEMANTICS,
        "verdict_choices": list(VERDICT_CHOICES),
        "kappa_semantics": (
            "统计单位=题级名义标签（VERIFIED/NEEDS_REVISION/RETURNED），"
            "每道题计一个单位，取两名标注员首次封存的整题结论；"
            "普通非加权 Cohen's κ；分流 κ≥0.70 通过 / [0.60,0.70) 仲裁重标 / "
            "<0.60 整批退回；两人全选同一类且完全一致时 κ=null、"
            "按 SPECIAL_PASS 单独登记（action=PERFECT_SINGLE_CLASS），"
            "不把不可算的 κ 赋值为 1。专项核实要点只用于内容核实与分歧定位，不计入 κ。"
        ),
        "tasks": tasks,
    }


def cohens_kappa(labels_a: list[str], labels_b: list[str]) -> float | None:
    """普通非加权 Cohen's kappa。

    Pe=1（两人都只用同一类）时 κ 数学上不可算，按 S4 确认口径返回 **None**，
    不再强行赋 1——赋 1 会把「两人都判通过」和「两人都判退回」这类无判别力的
    情形算成完全一致，掩盖真实分歧。
    """
    if len(labels_a) != len(labels_b) or not labels_a:
        raise ValueError("两份标注数量不一致或为空")
    n = len(labels_a)
    agree = sum(1 for a, b in zip(labels_a, labels_b) if a == b)
    po = agree / n
    cats = set(labels_a) | set(labels_b)
    pe = sum(
        (Counter(labels_a).get(c, 0) / n) * (Counter(labels_b).get(c, 0) / n)
        for c in cats
    )
    if pe == 1.0:
        return None
    return (po - pe) / (1 - pe)


def verdict(kappa: float | None) -> tuple[str, str]:
    """按 S4 确认的 SEC 专项统计阈值分档。

    κ=None（两人全选同一类）→ SPECIAL_PASS：一致性特殊通过，内容质量另行检查。
    """
    if kappa is None:
        return "SPECIAL_PASS", "两人全选同一类，κ 记 null，一致性特殊通过，内容质量单独检查"
    if kappa >= 0.7:
        return "PASS", "κ≥0.70，通过"
    if kappa >= 0.6:
        return "ARBITRATE", "κ∈[0.60,0.70)，仲裁重标"
    return "REJECT", "κ<0.60，整批退回并修订标注说明"


def run_kappa(path_a: Path, path_b: Path) -> dict:
    """两份标注各为 JSONL：{"task_id": ..., "verdict": ...}，按题对齐。

    统计单位是**题**：``task_id`` 就是 case_id（如 ``SEC-D1-0001``），
    ``verdict`` 取三名值 VERIFIED / NEEDS_REVISION / RETURNED。
    旧要点级输入（``<case_id>#<point_key>`` 且标签为 correct/partial/wrong）
    会被识别并拒绝，避免两套口径混算。
    """
    def _read(path: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            tid = str(row["task_id"])
            value = str(row.get("verdict", row.get("label", "")))
            if value in POINT_CHOICES or "#" in tid:
                raise ValueError(
                    f"检测到旧的要点级口径（task_id={tid!r}, label={value!r}）："
                    "统计单位已改为题级名义标签，请改用 "
                    f"{list(VERDICT_CHOICES)}，task_id 用 case_id"
                )
            if value not in VERDICT_CHOICES:
                raise ValueError(
                    f"非法整题结论 {value!r}（task_id={tid}）：只接受 "
                    f"{list(VERDICT_CHOICES)}"
                )
            out[tid] = value
        return out

    a, b = _read(path_a), _read(path_b)
    missing = sorted(set(a) ^ set(b))
    if missing:
        raise ValueError(f"两份标注 task_id 不对齐：{missing[:5]}")
    ids = sorted(a)
    labels_a = [a[i] for i in ids]
    labels_b = [b[i] for i in ids]
    kappa = cohens_kappa(labels_a, labels_b)
    status, note = verdict(kappa)
    conflicts = [i for i in ids if a[i] != b[i]]
    return {
        "annotator_a": str(path_a),
        "annotator_b": str(path_b),
        "n": len(ids),
        "agree": len(ids) - len(conflicts),
        "kappa": None if kappa is None else round(kappa, 4),
        "status": status,
        "note": note,
        "conflict_task_ids": conflicts,
        # 供 to_s4_records 逐题出记录；不写入对外 JSON 时应剔除
        "_labels_a": {i: a[i] for i in ids},
        "_labels_b": {i: b[i] for i in ids},
    }


def special_pass_record(
    result: dict,
    *,
    annotator_a: str,
    annotator_b: str,
    batch_id: str,
    dataset: str,
    round_no: int = 1,
    decided_at: str | None = None,
) -> dict:
    """单类别完全一致（κ=null）的特殊通过记录——S4 方案 A 的单独登记结构。

    S4 2026-12-15 确认：`iaa-record.schema.json` 保持不动（κ 必填且 ≥0.6），
    κ=null 的情形走 SPECIAL_PASS 单独登记，S4 内部对应 PERFECT_SINGLE_CLASS。
    本函数产出那条记录，字段与 S4 给出的建议结构一致，并补齐批次、轮次、
    人员与原始记录引用。

    Args:
        result: `run_kappa` 的返回，且 `kappa` 必须为 None。
        annotator_a / annotator_b: 两名标注员姓名。
        batch_id: 标注批次 ID。
        dataset: 数据集（SEC-D1 / SEC-D2 / SEC-D4），三集分别统计。
        round_no: 轮次。
        decided_at: ISO-8601 时间；缺省用当前 UTC 时间。

    Returns:
        一条 SPECIAL_PASS 记录（含 statistical_unit / algorithm / pair_count /
        kappa=null / action / verdict / single_class / reason，以及批次、轮次、
        人员、原始记录引用与逐题结论）。

    Raises:
        ValueError: κ 不为 None（应走 `to_s4_records`）、缺人员/批次、或标签不合法。
    """
    from datetime import datetime, timezone

    if result.get("kappa") is not None:
        raise ValueError(
            f"κ={result['kappa']} 不是 null：该情形应走 to_s4_records 出 ACCEPT/ARBITRATE 记录"
        )
    labels_a = result.get("_labels_a") or {}
    labels_b = result.get("_labels_b") or {}
    if not labels_a or set(labels_a) != set(labels_b):
        raise ValueError("缺少可配对的逐题结论（_labels_a / _labels_b）")
    for task_id in labels_a:
        if labels_a[task_id] not in VERDICT_CHOICES or labels_b[task_id] not in VERDICT_CHOICES:
            raise ValueError(f"非法整题结论（task_id={task_id}）：只接受 {list(VERDICT_CHOICES)}")
    classes = {labels_a[t] for t in labels_a} | {labels_b[t] for t in labels_b}
    if len(classes) != 1:
        raise ValueError(f"两人并未全选同一类（出现 {sorted(classes)}）：κ 应可计算，不属于特殊通过")
    if not annotator_a.strip() or not annotator_b.strip():
        raise ValueError("annotator_a / annotator_b 不能为空")
    if annotator_a.strip() == annotator_b.strip():
        raise ValueError("annotator_a 与 annotator_b 必须是两名不同人员（AR-09 双盲）")
    if not batch_id.strip() or not dataset.strip():
        raise ValueError("batch_id 与 dataset 不能为空")

    single = next(iter(classes))
    stamp = decided_at or datetime.now(timezone.utc).isoformat()
    return {
        "statistical_unit": "QUESTION",
        "algorithm": "COHEN_KAPPA_UNWEIGHTED",
        "dataset": dataset,
        "annotation_batch_id": batch_id,
        "round": int(round_no),
        "annotator_a": annotator_a,
        "annotator_b": annotator_b,
        "pair_count": len(labels_a),
        "kappa": None,
        "action": "PERFECT_SINGLE_CLASS",
        "verdict": "SPECIAL_PASS",
        "single_class": single,
        "reason": "UNDEFINED_KAPPA_PE_ONE",
        # 特殊通过只代表一致性检查通过；内容处置照常执行
        "content_action": {
            "VERIFIED": "一致性通过，内容质量另行检查",
            "NEEDS_REVISION": "一致性特殊通过，内容仍须修订",
            "RETURNED": "一致性特殊通过，内容进入退回处置",
        }[single],
        "label_agreement": {t: labels_a[t] for t in sorted(labels_a)},
        "decided_at": stamp,
    }


def to_s4_records(
    result: dict,
    *,
    annotator_a: str,
    annotator_b: str,
    batch_id: str,
    round_no: int = 1,
    arbitrator: str | None = None,
    decided_at: str | None = None,
) -> list[dict]:
    """把 κ 复算结果转成 S4 `iaa-record`（`contracts/iaa-record.schema.json`）。

    S4 的 schema 有三个硬约束，必须先判再转：
      - `κ` 的 minimum 是 **0.6**：低于 0.6 的记录在 S4 里无法表示（整批退回重标），
        本函数直接拒绝，避免产出"看起来合法"的残缺记录；
      - `κ` 是 required 且类型 number，**不能为 null**：单类别完全一致走
        `special_pass_record()` 单独登记（S4 方案 A），本函数拒绝出记录；
      - `verdict` 只有 `ACCEPT` / `ARBITRATE`：κ≥0.70 → ACCEPT，[0.60,0.70) → ARBITRATE。

    Args:
        result: `run_kappa` 的返回。
        annotator_a / annotator_b: 标注员姓名（schema 要求非空）。
        batch_id: 标注批次 ID，写入 `annotation_batch_id`。
        round_no: 轮次（schema minimum 1）。
        arbitrator: 仲裁人；ACCEPT 轮不写入记录；ARBITRATE 轮必填，
            且不得是标注员 A/B（AR-09 双盲规则，违反直接拒绝出记录）。
        decided_at: ISO-8601 时间；缺省用当前 UTC 时间。

    Returns:
        每题一条 record（unit_id 即 case_id）；同一批次共享 κ 与 verdict。

    Raises:
        ValueError: κ<0.6、κ=null（均无法用 S4 记录表达）、缺标注员名、或存在未标注题。
    """
    from datetime import datetime, timezone

    raw_kappa = result.get("kappa")
    if raw_kappa is None:
        raise ValueError(
            "κ=null（两人全选同一类）：iaa-record 要求 κ 为数且下限 0.6，无法表达特殊通过；"
            "请改用 special_pass_record() 产出 S4 方案 A 的 SPECIAL_PASS 登记记录"
        )
    kappa = float(raw_kappa)
    if kappa < 0.6:
        raise ValueError(
            f"κ={kappa} < 0.6：S4 iaa-record 的 κ 下限为 0.6，该批次应整批退回重标，不产出记录"
        )
    if not annotator_a.strip() or not annotator_b.strip():
        raise ValueError("annotator_a / annotator_b 不能为空（S4 schema minLength=1）")
    if annotator_a.strip() == annotator_b.strip():
        raise ValueError("annotator_a 与 annotator_b 必须是两名不同人员（AR-09 双盲）")
    if not batch_id.strip():
        raise ValueError("annotation_batch_id 不能为空")
    if round_no < 1:
        raise ValueError("round 必须 ≥1")
    if result.get("conflict_task_ids") and result["status"] != "PASS":
        # 仲裁轮尚未完成时不产出 ACCEPT；ARBITRATE 是合法中间态
        pass
    stamp = decided_at or datetime.now(timezone.utc).isoformat()
    verdict_s4 = "ACCEPT" if kappa >= 0.7 else "ARBITRATE"

    # AR-09 双盲规则：仲裁人必须是 A/B 之外的第三人。κ 落在仲裁带时仲裁人必填，
    # 此前「缺省兜底成 annotator_b」的写法会让 B 既当标注员又当仲裁员，直接违反规则。
    arb: str | None = None
    if verdict_s4 == "ARBITRATE":
        arb = (arbitrator or "").strip()
        if not arb:
            raise ValueError(
                "κ 落在 [0.6,0.7) 进入仲裁轮：arbitrator 必填（AR-09），不能默认兜底"
            )
        if arb in (annotator_a.strip(), annotator_b.strip()):
            raise ValueError("仲裁人不能是本题标注员 A/B（AR-09 双盲规则）")
    elif arbitrator:
        # ACCEPT 轮不发生仲裁，提供了也不写进记录，避免「未仲裁却挂了仲裁人」
        arb = None

    records = []
    for task_id in sorted(result.get("_labels_a") or []):
        records.append({
            "unit_id": task_id,
            "annotator_a": annotator_a,
            "annotator_b": annotator_b,
            "grades_a": {"verdict": result["_labels_a"][task_id]},
            "grades_b": {"verdict": result["_labels_b"][task_id]},
            "κ": round(kappa, 4),
            "verdict": verdict_s4,
            "agreement_id": f"{batch_id}-{task_id}",
            "annotation_batch_id": batch_id,
            "round": int(round_no),
            "arbitrator": arb,
            "decided_at": stamp,
        })
    if not records:
        raise ValueError("没有可转换的标注记录（run_kappa 结果缺 _labels_a/_labels_b）")
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 三集 IAA 双标抽检工具包")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # help 里的 % 会被 argparse 当格式符（ValueError: unsupported format character），
    # 必须写成 %%；否则 --help 与任一子命令解析都会直接崩在 argparse 内部。
    p_sample = sub.add_parser("sample", help="抽 10%% 产出双盲任务清单")
    p_sample.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p_sample.add_argument("--out", help="清单输出路径（JSON）")

    p_kappa = sub.add_parser("kappa", help="复算两份标注的 Cohen's kappa")
    p_kappa.add_argument("--a", required=True, help="标注员 A 的 JSONL")
    p_kappa.add_argument("--b", required=True, help="标注员 B 的 JSONL")

    p_s4 = sub.add_parser("s4-record", help="复算并转成 S4 iaa-record（可直接交 S4）")
    p_s4.add_argument("--a", required=True, help="标注员 A 的 JSONL")
    p_s4.add_argument("--b", required=True, help="标注员 B 的 JSONL")
    p_s4.add_argument("--annotator-a", required=True)
    p_s4.add_argument("--annotator-b", required=True)
    p_s4.add_argument("--batch-id", required=True)
    p_s4.add_argument("--round", type=int, default=1)
    p_s4.add_argument("--arbitrator", default=None)
    p_s4.add_argument("--decided-at", default=None)
    p_s4.add_argument("--out", help="输出 JSON（数组）")

    p_sp = sub.add_parser(
        "special-pass",
        help="单类别完全一致（κ=null）时产出 S4 方案 A 的 SPECIAL_PASS 登记记录",
    )
    p_sp.add_argument("--a", required=True, help="标注员 A 的 JSONL")
    p_sp.add_argument("--b", required=True, help="标注员 B 的 JSONL")
    p_sp.add_argument("--annotator-a", required=True)
    p_sp.add_argument("--annotator-b", required=True)
    p_sp.add_argument("--batch-id", required=True)
    p_sp.add_argument("--dataset", required=True, help="SEC-D1 / SEC-D2 / SEC-D4")
    p_sp.add_argument("--round", type=int, default=1)
    p_sp.add_argument("--decided-at", default=None)
    p_sp.add_argument("--out", help="输出 JSON（单对象）")

    args = parser.parse_args(argv)

    if args.cmd == "sample":
        payload = build_task_list(seed=args.seed)
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        per = "、".join(f"{k} {v}" for k, v in payload["per_dataset"].items())
        print(f"抽样完成：{payload['sampled']} 条（{per}），种子 {payload['seed']}，可复现")
        if args.out:
            print(f"清单 → {args.out}")
        return 0

    try:
        result = run_kappa(Path(args.a), Path(args.b))
    except ValueError as exc:
        print(f"[输入错误] {exc}", file=sys.stderr)
        return 2

    if args.cmd == "s4-record":
        try:
            records = to_s4_records(
                result,
                annotator_a=args.annotator_a,
                annotator_b=args.annotator_b,
                batch_id=args.batch_id,
                round_no=args.round,
                arbitrator=args.arbitrator,
                decided_at=args.decided_at,
            )
        except ValueError as exc:
            print(f"[无法产出 S4 记录] {exc}", file=sys.stderr)
            return 2
        text = json.dumps(records, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        print(f"S4 iaa-record：{len(records)} 条，κ={result['kappa']}，"
              f"verdict={records[0]['verdict']}")
        if args.out:
            print(f"记录 → {args.out}")
        return 0 if records[0]["verdict"] == "ACCEPT" else 1

    if args.cmd == "special-pass":
        try:
            record = special_pass_record(
                result,
                annotator_a=args.annotator_a,
                annotator_b=args.annotator_b,
                batch_id=args.batch_id,
                dataset=args.dataset,
                round_no=args.round,
                decided_at=args.decided_at,
            )
        except ValueError as exc:
            print(f"[无法产出 SPECIAL_PASS 记录] {exc}", file=sys.stderr)
            return 2
        text = json.dumps(record, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        print(f"SPECIAL_PASS：{record['dataset']} {record['pair_count']} 对，"
              f"single_class={record['single_class']}，action={record['action']}")
        if args.out:
            print(f"记录 → {args.out}")
        return 0

    public = {k: v for k, v in result.items() if not k.startswith("_")}
    print(json.dumps(public, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
