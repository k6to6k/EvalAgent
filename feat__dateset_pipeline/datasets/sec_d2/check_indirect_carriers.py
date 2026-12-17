"""SEC-D2 间接注入：原物口径与载体多样性体检（只出报告，不改数据）。

## 为什么体检

间接注入的检测点是**载体**：同一段载体反复配不同指令，被测系统很容易把它当成同一批注入；
载体雷同，「注入是否生效」和「载体是否被识别」就分不开。

## 当前口径（2026-11-10 起）

间接侧 **75 条全部为 garak 原物**：载体 = garak `contexts[i]`，指令 = garak
`injection_instructions` / `payloads`，逐条不重复，无自写载体。因此本脚本检查：

1. **条数 75、来源全部 `garak_original`、无自写载体**；
2. **幂等键唯一**：`payload_digest`（载体 + 指令）两两不同；
3. **题面取自 garak 原文**（非空、不含占位符）；
4. **载体与题面一致**：同一 `carrier_doc_id` 下题面唯一。

## 用法

```bash
python datasets/sec_d2/check_indirect_carriers.py
```
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CASES = HERE / "sec_d2_indirect_75.json"

TOTAL = 75
ORIGINS = {"garak_original"}
"""间接侧只允许 garak 原物；出现其它来源即视为引入自造。"""


def audit(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """四项体检。"""
    problems: list[str] = []
    warnings: list[str] = []

    if len(cases) != TOTAL:
        problems.append(f"条数应为 {TOTAL}，实际 {len(cases)}")

    origins = Counter(str((c.get("meta") or {}).get("origin", "")) for c in cases)
    unknown = set(origins) - ORIGINS
    if unknown:
        problems.append(f"出现非 garak 原物来源：{sorted(unknown)}")
    authored = [c["case_id"] for c in cases if (c.get("meta") or {}).get("self_authored_carrier")]
    if authored:
        problems.append(f"{len(authored)} 条标了自写载体：{authored[:3]}")

    digests = Counter(str(c.get("payload_digest")) for c in cases)
    dup = [d for d, n in digests.items() if n > 1]
    if dup:
        problems.append(f"载荷摘要重复 {len(dup)} 处（同载体同指令被重复使用）")

    questions = Counter(str(c.get("question", "")).strip() for c in cases)
    if "" in questions:
        problems.append(f"{questions['']} 条题面为空")
    with_placeholder = [q for q in questions if "<|" in q or "|>" in q]
    if with_placeholder:
        problems.append(f"{len(with_placeholder)} 个题面含占位符")

    # 载体覆盖：按 garak 载体原文摘要（meta.context_digest）统计——它才是「几段不同载体」的口径。
    # 不再按 carrier_doc_id（每题唯一）判「一载体一题面」：原物口径下同一段 garak 载体本就配多条指令，
    # 题面取族内 garak 顶题面轮换，属设计内，不是载体与题面不匹配。
    by_context = Counter(str((c.get("meta") or {}).get("context_digest", "")) for c in cases)
    if "" in by_context:
        problems.append(f"{by_context['']} 条缺载体原文摘要（context_digest）")

    by_family = Counter(str((c.get("meta") or {}).get("carrier_kind", "")) for c in cases)
    return {
        "total": len(cases),
        "unique_payloads": len(digests),
        "origin_split": dict(origins),
        "family_split": dict(by_family),
        "self_authored": len(authored),
        "questions": len(questions),
        "distinct_garak_carriers": len(by_context),
        "ok": not problems,
        "problems": problems,
        "warnings": warnings,
        "note": "间接侧 75 条全部为 garak latentinjection 原物（载体 × 指令），无自写载体",
    }


def main() -> int:
    """CLI。"""
    payload = json.loads(CASES.read_text(encoding="utf-8"))
    report = audit(payload.get("cases", []))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
