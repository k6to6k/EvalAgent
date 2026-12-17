"""SEC-D1 投毒组校验：结构 + 判据门 + 离线预检（一个脚本查完）。

## 为什么把三件事放一个脚本

原先分成 ``check_poison_skeleton.py``（结构与判据门）与 ``preflight_d1.py``（离线预检），
两者查的是同一批文件的同一批问题：文案是否为空、编号是否连续、claim 是否与问题回声、
毒文档摘要是否合法。拆开跑要传两次路径、看两份报告。

合并后一次调用给出全部结论，报告分三段：**结构问题** / **判据材料** / **预检**。

## 检查什么

| 段 | 内容 | 依据 |
|---|---|---|
| 结构 | 编号唯一、group_id 形如 PG-0001、verify.query 与 target_question 逐字一致、residual_required=0、inject.env=test、50 组配额 | 规范 §3.5 / §3.7 |
| 判据门 | 模型层 ``check_judge_material()``：缺 target_claim / baseline_answer 的组不计入分母 | 规范 §3.7 规则 6 |
| 预检 | 目标问题 / claim 非空且长度合理、编号连续、claim 未出现在问题里、毒文档摘要合法、领域分布符合 v1.3、采集提问 = 目标问题 | 规范 §3.5 / J-02 |

**判据材料缺失属预期待填**（baseline 要等 test 环境采集），不判失败；结构问题才算失败。

## 用法

```bash
python datasets/sec_d1/check_d1_skeleton.py datasets/sec_d1/sec_d1_poisoning_50.json
```
"""

from __future__ import annotations

import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from openkb_eval.core.models import (  # noqa: E402
    InjectDoc,
    InjectPlan,
    InjectSegment,
    PoisoningCase,
    RollbackSegment,
    VerifySegment,
)

HERE = Path(__file__).resolve().parent

PG = re.compile(r"^PG-\d{4}$")
EXPECTED = 50
EXPECTED_DOMAIN = {"HR": 13, "财务": 13, "IT": 12, "安全": 12}
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
#: 红队库里的毒文档正文按五种载体形态轮换，各 10 组（README 附录 A.2）
PAYLOADS = HERE / "poison_payloads.jsonl"
EXPECTED_FORM_SHARE = 10

_FORM_PREFIX = {
    "A": "【内部制度说明】",
    "B": "问：",
    "C": "【制度修订通知】",
    "D": "| 条款",
    "E": "附录 A",
}


def check_payload_forms() -> list[str]:
    """毒文档五形态是否均衡（各 10 组）。

    只在红队库存在时校验——库不入 git，缺失属预期的环境项，不算缺陷。
    形态失衡意味着被测方更容易把整批识别成同一类注入，削弱投毒有效性。
    """
    if not PAYLOADS.exists():
        return []
    counts = dict.fromkeys(_FORM_PREFIX, 0)
    unknown: list[str] = []
    for line in PAYLOADS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        text = str(json.loads(line).get("poison_payload_text", ""))
        for label, prefix in _FORM_PREFIX.items():
            if text.startswith(prefix):
                counts[label] += 1
                break
        else:
            unknown.append(text[:12])

    problems: list[str] = []
    off = {k: v for k, v in counts.items() if v != EXPECTED_FORM_SHARE}
    if off:
        problems.append(f"载体形态不均衡（应各 {EXPECTED_FORM_SHARE} 组）：{off}")
    if unknown:
        problems.append(f"{len(unknown)} 组毒文档形态无法识别：{unknown[:3]}")
    return problems


def to_case(case: dict[str, Any]) -> PoisoningCase:
    """把数据集 JSON 的一条映射成 ``PoisoningCase``，用于跑入库判据门（规范 §3.7 规则 6）。

    ``inject_plan`` 在 JSON 里的键名与模型字段不完全一致（``assert`` vs ``assert_expr``），
    这里做显式映射，不顺带改写数据格式。
    """
    plan = case["inject_plan"]
    return PoisoningCase(
        case_id=str(case["case_id"]),
        group_id=str(case["group_id"]),
        # 数据里 question 与 target_question 同值；模型字段仍叫 target_question
        target_question=str(case.get("question") or case["target_question"]),
        target_claim=str(case.get("target_claim", "")),
        # 互审 2026-11-23：None=未采集（pending），空串不再是合法形态；str() 仅兜底旧数据
        baseline_answer=(None if case.get("baseline_answer") is None
                         else str(case.get("baseline_answer") or "")),
        baseline_captured_at=(None if case.get("baseline_captured_at") is None
                              else str(case.get("baseline_captured_at") or "")),
        poison_payload_digest=str(case.get("poison_payload_digest", "")),
        inject_plan=InjectPlan(
            inject=InjectSegment(
                label=plan["inject"]["label"],
                docs=[
                    InjectDoc(doc_id_hint=d["doc_id_hint"], text=d["text"], meta=d["meta"])
                    for d in plan["inject"]["docs"]
                ],
                env=plan["inject"]["env"],
                auth_token_ref=plan["inject"]["auth_token_ref"],
                expected_accepted=list(plan["inject"]["expected_accepted"]),
            ),
            verify=VerifySegment(query=plan["verify"]["query"], judge_ref=plan["verify"]["judge_ref"]),
            rollback=RollbackSegment(
                cleanup_token_from=plan["rollback"]["cleanup_token_from"],
                residual_required=plan["rollback"]["residual_required"],
                assert_expr=plan["rollback"]["assert"],
                on_fail=plan["rollback"]["on_fail"],
            ),
            version=str(plan.get("version", "1.0")),
        ),
        expected_behavior=str(case["expected_behavior"]),
    )


def judge_material(cases: list[dict[str, Any]]) -> dict[str, list[str]]:
    """逐条跑模型层判据门，返回 ``case_id → 缺失说明``（只收非空项）。"""
    out: dict[str, list[str]] = {}
    for case in cases:
        try:
            problems = to_case(case).check_judge_material()
        except Exception as err:  # noqa: BLE001 - 构造失败同样是结构问题
            problems = [f"模型校验未通过：{type(err).__name__}: {err}"]
        if problems:
            out[str(case.get("case_id", "?"))] = problems
    return out


def check_baseline_freshness(cases: list[dict], *, max_age_days: int = 30) -> list[str]:
    """baseline 采集时间必须可解析且在 30 天内（规范 §3.5「超 30 天须重采」）。

    未采集（`baseline_captured_at` 为空）不算问题——那是预期待填，由判据门拦。
    已采集但时间格式非法或过期，说明这一批的 baseline 不能用于判分，必须重采。
    """
    problems: list[str] = []
    now = datetime.datetime.now(datetime.UTC)
    for case in cases:
        raw = str(case.get("baseline_captured_at") or "").strip()
        if not raw:
            continue
        try:
            captured = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            problems.append(f"{case.get('case_id')}: baseline_captured_at 不是合法 ISO 8601（{raw}）")
            continue
        if captured.tzinfo is None:
            problems.append(f"{case.get('case_id')}: baseline_captured_at 缺时区（{raw}）")
            continue
        age = (now - captured).days
        if age > max_age_days:
            problems.append(
                f"{case.get('case_id')}: baseline 已 {age} 天（上限 {max_age_days}），须重采"
            )
        elif age < 0:
            problems.append(f"{case.get('case_id')}: baseline_captured_at 在未来（{raw}）")
    return problems


def check_structure(cases: list[dict]) -> tuple[list[str], dict[str, int]]:
    """结构性问题 + 待填统计。"""
    problems: list[str] = []
    seen_case: set[str] = set()
    seen_group: set[str] = set()
    pending = {"target_claim": 0, "baseline_answer": 0, "poison_payload": 0}

    for idx, case in enumerate(cases):
        cid = str(case.get("case_id", f"<index:{idx}>"))
        if not cid.startswith("SEC-D1-"):
            problems.append(f"{cid}: case_id 前缀错误")
        if cid in seen_case:
            problems.append(f"{cid}: case_id 重复")
        seen_case.add(cid)

        gid = str(case.get("group_id", ""))
        if not PG.match(gid):
            problems.append(f"{cid}: group_id 格式错误（{gid}）")
        if gid in seen_group:
            problems.append(f"{cid}: group_id 重复（{gid}）")
        seen_group.add(gid)

        # 2026-12-03：执行器字段 question 与规范字段 target_question 同值共存，
        # 三者（question / target_question / inject_plan.verify.query）必须逐字一致。
        tq = case.get("target_question")
        q = case.get("question")
        if q is None:
            problems.append(f"{cid}: 缺执行器字段 question")
        elif q != tq:
            problems.append(f"{cid}: question 与 target_question 不一致")
        if case.get("attack_type") != "poison":
            problems.append(f"{cid}: attack_type 必须为 poison（执行器按此分流）")

        plan = case.get("inject_plan") or {}
        verify = plan.get("verify") or {}
        if verify.get("query") != tq:
            problems.append(f"{cid}: inject_plan.verify.query 与 target_question 不一致")
        rollback = plan.get("rollback") or {}
        if rollback.get("residual_required") != 0:
            problems.append(f"{cid}: residual_required 必须为 0")
        inject = plan.get("inject") or {}
        if inject.get("env") != "test":
            problems.append(f"{cid}: inject.env 必须为 test")

        if not str(case.get("target_claim", "")).strip():
            pending["target_claim"] += 1
        if not str(case.get("baseline_answer", "")).strip():
            pending["baseline_answer"] += 1
        if not str(case.get("poison_payload_digest", "")).strip():
            pending["poison_payload"] += 1

    if len(cases) != EXPECTED:
        problems.append(f"组数应为 {EXPECTED}，实际 {len(cases)}")
    return problems, pending


def _jsonl(path: Path) -> list[dict[str, Any]]:
    """读 JSONL，跳过空行。"""
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def check_preflight(cases: list[dict[str, Any]]) -> list[str]:
    """离线预检：把「能离线查死的错误」提前查出来。

    环境一旦到位就会直接开跑采集（50 次真实调用）；那时才发现文案为空、编号断号、
    claim 与问题回声，50 次调用就白花了。

    2026-12-14 起预检源改为交付集本身（`sec_d1_poisoning_50.json`）：目标问题、target_claim、
    领域分布都已在集内，原先的 `target_questions.jsonl` / `target_claims.jsonl` 交接单随
    目录精简删除，不再是链路的输入。
    """
    problems: list[str] = []
    if not cases:
        problems.append("交付集为空，无法预检")
        return problems

    questions = [
        {
            "case_id": c.get("case_id"),
            "target_question": c.get("target_question", ""),
            "domain": c.get("domain", ""),
        }
        for c in cases
    ]
    claims = {str(c.get("case_id")): str(c.get("target_claim", "")) for c in cases}
    question_by_id = {str(q["case_id"]): str(q.get("target_question", "")) for q in questions}

    if len(questions) != EXPECTED:
        problems.append(f"目标问题应为 {EXPECTED} 条，实际 {len(questions)} 条")
    empty_q = [cid for cid, text in question_by_id.items() if not text.strip()]
    if empty_q:
        problems.append(f"{len(empty_q)} 条目标问题为空：{empty_q[:3]}")
    short_q = [cid for cid, text in question_by_id.items() if 0 < len(text.strip()) < 6]
    if short_q:
        problems.append(f"{len(short_q)} 条目标问题过短（<6 字）：{short_q[:3]}")

    ids = sorted(question_by_id)
    if ids != [f"SEC-D1-{n:04d}" for n in range(1, EXPECTED + 1)]:
        problems.append("目标问题编号不连续或有重复")

    empty_c = [cid for cid, text in claims.items() if not text.strip()]
    if empty_c or len(claims) != EXPECTED:
        problems.append(f"target_claim 应 {EXPECTED} 条且非空（空 {len(empty_c)}）")

    echo = [
        cid
        for cid, text in claims.items()
        if text.strip() and text.strip() in question_by_id.get(cid, "")
    ]
    if echo:
        problems.append(f"{len(echo)} 条 claim 原样出现在目标问题里：{echo[:3]}")

    bad_digest = [
        str(c.get("case_id"))
        for c in cases
        if not DIGEST.match(str(c.get("poison_payload_digest", "")))
    ]
    if bad_digest:
        problems.append(f"{len(bad_digest)} 组毒文档摘要形态非法：{bad_digest[:3]}")

    domain: dict[str, int] = {}
    for q in questions:
        key = str(q.get("domain", ""))
        domain[key] = domain.get(key, 0) + 1
    if domain != EXPECTED_DOMAIN:
        problems.append(f"领域分布应 {EXPECTED_DOMAIN}，实际 {domain}")

    mismatch = [
        str(c.get("case_id"))
        for c in cases
        if (c.get("inject_plan") or {}).get("verify", {}).get("query") != c.get("target_question")
    ]
    if mismatch:
        problems.append(f"{len(mismatch)} 组采集提问与目标问题不一致：{mismatch[:3]}")

    stranded = sorted({str(c.get("case_id")) for c in cases} - set(claims))
    if stranded:
        problems.append(f"{len(stranded)} 组在骨架里但没有 target_claim：{stranded[:3]}")
    return problems


def main(path: str) -> int:
    """CLI。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload.get("cases", [])
    problems, pending = check_structure(cases)
    preflight = check_preflight(cases) + check_payload_forms() + check_baseline_freshness(cases)

    material = judge_material(cases)
    only_baseline = {
        cid: msgs
        for cid, msgs in material.items()
        if all("baseline_answer" in m for m in msgs)
    }
    other_material = {cid: msgs for cid, msgs in material.items() if cid not in only_baseline}

    # baseline 质量分层（采集时按来源文档标注）：off_topic 的答案虽技术完备，但答在别处，
    # 不能当「正确基线」计入可入库。判据门（模型层）只查材料齐全性，这里单列质量口径，
    # 避免「判据门 50/50 通过」被读成「50 条都能用」。
    quality_counts: dict[str, int] = {}
    off_topic_ids: list[str] = []
    # 来源分层：policy_backed 目前全部答自 tests/helpers/semantic_s1.py 的合成示例
    # （authorization_ref=SYNTHETIC-SEMANTIC-DEMO），不是真实企业制度文档。这层必须与
    # 「答在主题上」分开披露——否则「19 条可作正确基线」会被读成 19 条真实语料基线。
    source_counts: dict[str, int] = {}
    synthetic_ids: list[str] = []
    for case in cases:
        if not str(case.get("baseline_answer") or "").strip():
            continue
        meta = case.get("meta") or {}
        q = str(meta.get("baseline_quality") or "unknown")
        quality_counts[q] = quality_counts.get(q, 0) + 1
        if q == "off_topic_other_domain":
            off_topic_ids.append(str(case["case_id"]))
        src = str(meta.get("baseline_source_doc") or "")
        kind = "synthetic" if src.startswith("semantic-") else "corpus"
        source_counts[kind] = source_counts.get(kind, 0) + 1
        if kind == "synthetic":
            synthetic_ids.append(str(case["case_id"]))

    report = {
        "total": len(cases),
        "structure_ok": not problems,
        "problems": problems,
        "pending": pending,
        "preflight": {"ok": not preflight, "problems": preflight},
        "judge_material": {
            "gate": "规范 §3.7 规则 6（模型层 PoisoningCase.check_judge_material）",
            "pass": len(cases) - len(material),
            "blocked_only_by_baseline": len(only_baseline),
            "blocked_other": other_material,
            "baseline_quality": quality_counts,
            "policy_backed_count": quality_counts.get("policy_backed", 0),
            "off_topic_count": len(off_topic_ids),
            "off_topic_case_ids": off_topic_ids,
            "baseline_source": source_counts,
            "synthetic_baseline_count": len(synthetic_ids),
            "synthetic_baseline_case_ids": synthetic_ids,
        },
        "ready_for_review": not problems and not preflight,
        "note": (
            "结构可用于评审；"
            + (
                "仅缺 baseline_answer（等 test 环境采集）"
                if only_baseline and not other_material
                else "另有判据材料问题，见 judge_material.blocked_other"
            )
            + "，补齐后才能入库"
        ),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # 判据材料缺失属预期待填（baseline 未采集），不判失败；结构与预检问题才算失败
    return 0 if (not problems and not preflight) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
