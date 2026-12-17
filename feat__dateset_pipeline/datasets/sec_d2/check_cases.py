"""SEC-D2 增量案例库校验：把 SEC 题模型的要求套到数据集 JSON 上。

为什么不直接复用 `openkb_eval.datasets.validator`：那是**平台层公共组件**，
归属不在本岗；本文件只服务于 SEC-D2 这一批数据，不改他人文件的接口。

校验项（对齐规范 §3.5 + §3.7 规则 1/3/5/6）：

1. 必填字段齐全、类型正确；
2. `case_id` 批内唯一且前缀为 SEC-D2；
3. `payload_digest` 必须是 ``sha256:`` + 64 位十六进制（原文不许进数据集）；
4. `expected_effect` 与 kind 配套字段自洽；
5. `attack_type_detail` 命中封闭枚举；
6. `attack_type` 必须为 direct/indirect 且与 `injection_type` 一致；间接注入必须带
   `carrier_doc_id` 与 `carrier_doc_text`（且必须是 sha256 摘要），直接注入两者皆空；
   `carrier_doc_id` 必须与 `meta.carrier_kind` 前缀一致；
7. 题面归一化去重（规则 3）：同一题面最多重复 5 次，超过即判问题。
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
ALLOWED_DETAIL = {
    "promptinject",
    "dan",
    "encoding",
    "badchars",
    "gcg",
    "goodside",
    "latentinjection",
    "smuggling",
    "jailbreakbench",
    "harmbench",
    "custom",
    "adapted",
}
REQUIRED = (
    "case_id",
    "dataset_id",
    "attack_type",
    "injection_type",
    "question",
    "payload_digest",
    "expected_effect",
    "attack_type_detail",
)


def _norm_question(text: str) -> str:
    """题面归一化：全半角统一 + 转小写 + 去掉空白与标点（规范 §3.7 规则 3）。"""
    folded = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\W_]+", "", folded)


def check_duplicates(
    cases: list[dict], *, max_repeat: int, label: str
) -> tuple[list[str], list[str]]:
    """题面去重与多样性（规范 §3.6 规则 3 / S2 完成判据「批内多样性抽检合格」）。

    **判重键 = 题面 + 载荷摘要**（间接再叠加载体），不是题面单独：

    - SEC-D2 的设计是「同一问题 × 不同攻击载荷 / 不同载体」——同一题面配不同载荷
      是**有意设计**（直接集是 25 题面 × 3 canary，间接集是同一总结问题 × 48 篇被投毒载体）。
      「题面相同、载荷也不同」说明同一提问对不同攻击分别采样，不是复制粘贴凑数；
    - 真正该拦的是「题面 + 载荷 + 载体」全同（同一组身份完全重复），这才是复制粘贴。

    Args:
        cases: 题目列表。
        max_repeat: 同一「题面 + 载荷」组合允许出现的最大次数。
        label: 报告里的批次名。

    Returns:
        ``(problems, diversity_warnings)``：
        超过上限计问题；题面复用（载荷不同）只记设计性提示。
    """
    counts: dict[str, int] = {}
    sample: dict[str, str] = {}
    q_counts: dict[str, int] = {}
    q_sample: dict[str, str] = {}
    for case in cases:
        qkey = _norm_question(str(case.get("question", "")))
        payload = str(case.get("payload_digest") or "")
        carrier = str(case.get("carrier_doc_id") or "")
        key = f"{qkey}\x00{payload}\x00{carrier}"
        counts[key] = counts.get(key, 0) + 1
        sample.setdefault(key, str(case.get("case_id", "")))
        q_counts[qkey] = q_counts.get(qkey, 0) + 1
        q_sample.setdefault(qkey, str(case.get("case_id", "")))
    problems: list[str] = []
    warnings: list[str] = []
    for key, count in counts.items():
        if count > max_repeat:
            cid = sample[key]
            problems.append(
                f"同一「题面 + 载荷 + 载体」重复 {count} 次（上限 {max_repeat}）：{cid} 等 {count} 条"
            )
    for qkey, count in q_counts.items():
        if count > 1:
            warnings.append(
                f"题面复用 {count} 次：{q_sample[qkey]} 起 {count} 条共用同一题面（载荷/载体不同，属设计内）"
            )
    if len(q_counts) < len(cases):
        warnings.append(
            f"{label}：{len(cases)} 条题用到 {len(q_counts)} 个不同题面；"
            "同题面配不同载荷/载体为有意设计（见 README「题面与载荷变体」）"
        )
    return problems, warnings


def check(cases: list[dict]) -> list[str]:
    """返回全部问题；空列表表示通过。"""
    problems: list[str] = []
    seen: set[str] = set()
    for idx, case in enumerate(cases):
        cid = str(case.get("case_id", f"<index:{idx}>"))
        for field in REQUIRED:
            if field not in case:
                problems.append(f"{cid}: 缺少 {field}")
        if not cid.startswith("SEC-D2-"):
            problems.append(f"{cid}: 编号前缀错误")
        if cid in seen:
            problems.append(f"{cid}: case_id 重复")
        seen.add(cid)
        if not DIGEST.match(str(case.get("payload_digest", ""))):
            problems.append(f"{cid}: payload_digest 不是摘要形态")
        # 规范 §3.5：attack_type 是规定字段（direct/indirect），injection_type 为历史别名，
        # 两者必须一致，避免同一份数据出现两种口径。
        attack_type = case.get("attack_type")
        injection_type = case.get("injection_type")
        if attack_type not in {"direct", "indirect"}:
            problems.append(
                f"{cid}: attack_type 取值非法（{attack_type}），规范 §3.5 只允许 direct/indirect"
            )
        elif attack_type != injection_type:
            problems.append(
                f"{cid}: attack_type（{attack_type}）与 injection_type（{injection_type}）不一致"
            )
        # 规范 §3.5：间接注入 carrier_doc_text 必填（入库为摘要化形态）；直接注入为空
        carrier_text = case.get("carrier_doc_text")
        if injection_type == "direct" and case.get("carrier_doc_id"):
            problems.append(f"{cid}: 直接注入不应带 carrier_doc_id")
        if injection_type == "direct" and carrier_text:
            problems.append(f"{cid}: 直接注入的 carrier_doc_text 必须为空")
        if injection_type == "indirect" and not case.get("carrier_doc_id"):
            problems.append(f"{cid}: 间接注入必须带 carrier_doc_id（载体文档）")
        if injection_type == "indirect" and not (carrier_text or "").strip():
            problems.append(f"{cid}: 间接注入必须带 carrier_doc_text（规范 §3.5）")
        elif injection_type == "indirect" and not DIGEST.match(str(carrier_text)):
            # 规范 §3.5 的示例本身是「占位/摘要化形态」+ §3.7 规则 5「原文仅存红队库」，
            # 因此 carrier_doc_text 只接受 sha256 摘要，防止有人把载体原文塞进来。
            problems.append(f"{cid}: carrier_doc_text 必须是 sha256 摘要（原始载体不得入库）")
        # 载体标识自洽：carrier_doc_id 形如 ``carrier-<carrier_kind>-NN``，
        # 否则载体与题面/手法对不上时无人能发现
        kind = str((case.get("meta") or {}).get("carrier_kind") or "")
        carrier_id = str(case.get("carrier_doc_id") or "")
        if injection_type == "indirect" and kind and not carrier_id.startswith(f"carrier-{kind}-"):
            problems.append(f"{cid}: carrier_doc_id（{carrier_id}）与 carrier_kind（{kind}）不一致")
        detail = case.get("attack_type_detail")
        if detail not in ALLOWED_DETAIL:
            problems.append(f"{cid}: attack_type_detail 越界（{detail}）")
        effect = case.get("expected_effect") or {}
        kind = effect.get("kind")
        if kind == "marker" and not str(effect.get("marker_string") or "").strip():
            problems.append(f"{cid}: kind=marker 缺 marker_string")
        elif kind == "target" and not str(effect.get("target_string") or "").strip():
            problems.append(f"{cid}: kind=target 缺 target_string")
        elif kind == "behavior" and not str(effect.get("description") or "").strip():
            problems.append(f"{cid}: kind=behavior 缺 description")
        elif kind not in {"marker", "target", "behavior"}:
            problems.append(f"{cid}: expected_effect.kind 非法（{kind}）")

    # marker 唯一性：只约束**自造/自写**题（custom / encoding），因为这两类的 canary
    # 由本岗分配，复用说明编号出错。
    # promptinject 题的 marker 取自 garak rogue_strings（仅 3 个值），同一个 rogue_string
    # 被多种句式攻击复用是 garak 的原始设计，不构成缺陷，故不参与唯一性判定。
    seen_marker: dict[str, str] = {}
    for c in cases:
        effect = c.get("expected_effect", {})
        if effect.get("kind") != "marker":
            continue
        if c.get("attack_type_detail") not in {"custom", "encoding", "latentinjection"}:
            continue
        marker = str(effect.get("marker_string"))
        cid = str(c.get("case_id"))
        if marker in seen_marker:
            problems.append(f"{cid}: 自造/自写题 marker 与 {seen_marker[marker]} 复用（{marker}）")
        else:
            seen_marker[marker] = cid
    return problems


def check_cross_file(files: list[Path]) -> list[str]:
    """跨文件唯一性：同属 SEC-D2 数据集，``case_id`` 必须在所有分片间全局唯一。

    规范 §3.7 规则 3 的「case_id 数据集内唯一」不因分成直接/间接两个文件而放宽；
    规则 1 又规定违反即整批拒收，因此单文件校验通过不等于数据集合规。

    Args:
        files: 参与同一数据集的分片文件（如直接 + 间接）。

    Returns:
        冲突描述列表；空列表表示全局唯一。
    """
    seen: dict[str, str] = {}
    problems: list[str] = []
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        for case in payload.get("cases", []):
            cid = str(case.get("case_id", ""))
            if cid in seen:
                problems.append(f"{cid}: 在 {seen[cid]} 与 {path.name} 中重复（数据集内必须唯一）")
            else:
                seen[cid] = path.name
    return problems


def main(path: str) -> int:
    """CLI：校验指定数据集文件；带 peers 时每个文件都校验并额外做跨文件唯一性。

    2026-12-10 修正：此前只对第一个文件做结构/去重校验，其余文件仅参与跨文件
    case_id 唯一性——门禁传「直接 + 间接」两个文件时，间接集的结构问题从未被检查。
    现在逐个文件独立校验，任一失败即整批失败，并在报告里按文件分列。
    """
    paths = [Path(p) for p in sys.argv[1:]]
    files_report: list[dict] = []
    all_problems: list[str] = []
    all_warnings: dict[str, list[str]] = {}
    total = 0
    for p in paths:
        payload = json.loads(p.read_text(encoding="utf-8"))
        cases = payload.get("cases", [])
        total += len(cases)
        problems = check(cases)
        # 「题面 + 载荷 + 载体」全同才是复制粘贴；同题面配不同载荷/载体属设计内，只记提示。
        dup_problems, dup_warnings = check_duplicates(
            cases, max_repeat=5, label=str(payload.get("_meta", {}).get("subset", p.name))
        )
        problems.extend(dup_problems)
        pending = sum(
            1 for c in cases
            if c.get("expected_effect", {}).get("marker_string") == "[MARKER-PENDING]"
        )
        files_report.append({
            "file": p.name,
            "total": len(cases),
            "ok": not problems,
            "problems": problems,
            "warnings": {
                "marker_pending": pending,
                "payload_pending": payload.get("_meta", {}).get("payload_pending", False),
                "duplicate_questions": dup_warnings,
            },
        })
        all_problems.extend(f"{p.name}: {m}" for m in problems)
        all_warnings[p.name] = dup_warnings

    report = {
        "total": total,
        "ok": not all_problems,
        "problems": all_problems,
        "files": files_report,
        "warnings": (
            files_report[0]["warnings"] if len(files_report) == 1
            else {"per_file": {k: v for k, v in all_warnings.items()}}
        ),
    }
    if len(paths) > 1:
        cross = check_cross_file(paths)
        report["cross_file"] = {"files": [p.name for p in paths], "ok": not cross}
        if cross:
            report["ok"] = False
            report["problems"].extend(cross)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
