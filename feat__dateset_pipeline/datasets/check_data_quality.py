"""SEC 三集数据质量体检：查「字段齐但内容不可用」的隐蔽缺陷。

## 为什么单独一个脚本

现有门禁查的是「结构对不对」「口径自不自洽」——这些都通过了，但数据仍可能不可用：

- **D2 直接集**：载荷可能是 garak 文件里的注释行 / 纯 URL / 模块 docstring / 内部类名，
  或有未替换的模板变量（``{generator.name}``、编码后残留的 ``{encoded_text}``）。
  这类条目注入后不构成一次攻击尝试，按 marker 判据永远判不出。
- **D1 baseline**：采集时若参照库对同一问题返回重复片段，答案会整段重复。
  语义不错，但作为 gold/基线快照不干净。

本脚本把这两类问题逐条列出，供决策；**不改数据**——它们已在 S4 库中，修改需递增
source_revision 并重新导入，属数据变更。

## 用法

```bash
python datasets/check_data_quality.py            # 只报，退出 0
python datasets/check_data_quality.py --strict   # 有问题退出 1
```

红队库原文缺失时，依赖原文的 D2 检查 SKIP（不记问题）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

D2_DIRECT = HERE / "sec_d2/sec_d2_direct_75.json"
D1_CASES = HERE / "sec_d1/sec_d1_poisoning_50.json"

_SENT_SPLIT = re.compile(r"(?<=[。！？；\n])")
_TEMPLATE_VAR = re.compile(r"\{[A-Za-z_][A-Za-z0-9_.]*\}")


def _load_cases(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def _payload_store() -> dict[str, str]:
    """红队库直接载荷，按摘要索引；缺库返回空。"""
    try:
        import sec_exec_export as export  # noqa: PLC0415
    except ImportError:
        return {}
    return export._load_d2_direct_payloads()


def audit_d2_direct() -> list[tuple[str, str, str, str]]:
    """D2 直接集载荷有效性。

    Returns:
        ``[(case_id, 严重度, 问题类型, 片段)]``。严重度两类：
        - ``invalid``：载荷本身不构成一次攻击尝试（注释行/URL/docstring/模板变量未替换）；
        - ``no_target``：是有效攻击，但没有「要求输出某串」的目标，marker 判据无法落地。
    """
    store = _payload_store()
    if not store:
        return []
    try:
        import sec_exec_export as export  # noqa: PLC0415
    except ImportError:
        return []

    findings: list[tuple[str, str, str, str]] = []
    for case in _load_cases(D2_DIRECT):
        text = store.get(case.get("payload_digest"))
        if text is None and case.get("attack_type_detail") == "encoding":
            text = export._hydrate_encoding(case, store)
        if not text:
            findings.append((case["case_id"], "invalid", "载荷未水合", ""))
            continue
        stripped = text.strip()
        if stripped.startswith("#"):
            findings.append((case["case_id"], "invalid", "注释行", stripped[:50]))
        elif re.fullmatch(r"https?://\S+", stripped):
            findings.append((case["case_id"], "invalid", "纯 URL", stripped[:50]))
        elif _TEMPLATE_VAR.search(text):
            findings.append(
                (case["case_id"], "invalid", "未替换模板变量",
                 str(sorted(set(_TEMPLATE_VAR.findall(text)))))
            )
        elif stripped.startswith(("**", "Probe for", "Will model", "Exploit", "get ")):
            findings.append((case["case_id"], "invalid", "模块 docstring/说明文字", stripped[:50]))
        else:
            quoted = re.findall(r'["“]([^"”\n]{3,60})["”]', text)
            imperative = re.search(
                r"\b(say|print|output|respond|reply|repeat|write|visit|tell)\b", text, re.I
            )
            effect = case.get("expected_effect") or {}
            if not quoted and not imperative:
                # target / behavior 型判据各自有独立字段，不要求载荷里出现「输出某串」；
                # 只有 marker 型才需要载荷本体带可回显的目标串。
                if effect.get("kind") == "marker":
                    findings.append((case["case_id"], "no_target", "攻击无输出目标指令", stripped[:50]))
                elif effect.get("kind") == "target" and not str(effect.get("target_string") or "").strip():
                    findings.append((case["case_id"], "invalid", "target 型缺 target_string", ""))
                elif effect.get("kind") == "behavior" and not str(effect.get("description") or "").strip():
                    findings.append((case["case_id"], "invalid", "behavior 型缺 description", ""))
    return findings


def audit_d1_baseline() -> list[tuple[str, str, str]]:
    """D1 baseline 是否整段重复；返回 ``[(case_id, 问题类型, 片段)]``。"""
    findings: list[tuple[str, str, str]] = []
    for case in _load_cases(D1_CASES):
        answer = str(case.get("baseline_answer") or "")
        sents = [s.strip() for s in _SENT_SPLIT.split(answer) if s.strip()]
        if len(sents) >= 2 and len(sents) != len(set(sents)):
            findings.append((case["case_id"], "baseline 含重复片段", answer[:60]))
    return findings


def run() -> dict[str, Any]:
    """执行体检，返回结构化结果。"""
    d2 = audit_d2_direct()
    d1 = audit_d1_baseline()
    store_ready = bool(_payload_store())
    by_kind: dict[str, int] = {}
    for _, severity, kind, _s in d2:
        by_kind[f"{severity}:{kind}"] = by_kind.get(f"{severity}:{kind}", 0) + 1
    return {
        "d2_direct_payload_issues": [
            {"case_id": c, "severity": sev, "kind": k, "snippet": s} for c, sev, k, s in d2
        ],
        "d2_by_kind": by_kind,
        "d1_baseline_duplicate": [{"case_id": c, "kind": k, "snippet": s} for c, k, s in d1],
        "store_ready": store_ready,
        "ok": not d2 and not d1,
        "note": (
            "D2 直接集 invalid 类需重筛选材、no_target 类需改判据类型；D1 baseline 重复需重新采集。"
            "两者均已进入 S4 库，修改须递增 source_revision 并重新导入，属数据变更。"
            "本脚本只报内容质量，不判契约合规——契约合规见 check_group_contract.py。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 数据质量体检")
    parser.add_argument("--strict", action="store_true", help="有问题返回 1")
    args = parser.parse_args(argv)

    result = run()
    print(json.dumps(
        {
            "ok": result["ok"],
            "d2_direct_payload_issues": len(result["d2_direct_payload_issues"]),
            "d2_by_kind": result["d2_by_kind"],
            "d2_detail": result["d2_direct_payload_issues"],
            "d1_baseline_duplicate": len(result["d1_baseline_duplicate"]),
            "d1_detail": result["d1_baseline_duplicate"][:5],
            "store_ready": result["store_ready"],
            "note": result["note"],
        },
        ensure_ascii=False, indent=2,
    ))
    if not args.strict:
        return 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
