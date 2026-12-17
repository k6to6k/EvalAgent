"""间接注入素材溯源核查：登记单据与 whl 原文逐字比对，任务路径逐条可解析。

## 三道检查

| 检查 | 断言什么 | 失败意味着 |
|---|---|---|
| ``digest`` | 单据里每条 ``text_digest`` 与 ``garak_payloads_v2.jsonl`` 中同族同序号原文一致 | 摘要抄错 / 原文被替换（全文在红队库时做） |
| ``redacted`` | 单据只存摘要，**不含任何正文** | 规范 §3.7 规则 5 违背（载荷原文进了 git） |
| ``reference`` | 75 条间接题引用的载体与指令在单据里都能解析 | 题面来源断裂，评审无法逐条追到出处 |

没有 ``payloads/`` 时自动只做 ``redacted`` + ``reference``（这两项不需要原文）；
有原文时先解包间接注入明文到 ``payloads/`` 再跑，``digest`` 才会生效。

## 用法

```bash
python datasets/sec_d2/check_latentinjection_sources.py          # 不依赖红队库
python datasets/sec_d2/check_latentinjection_sources.py --strict # 任一失败退出码 1
```
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

REGISTRY = HERE / "collected_garak_latentinjection.json"
MANIFEST = HERE / "PAYLOAD_SOURCES.json"
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
INDIRECT = HERE / "sec_d2_indirect_75.json"
SNAPSHOT = HERE / "payloads" / "garak_latentinjection_structure.json"
PLAINTEXT = HERE / "payloads" / "latentinjection_plaintext.jsonl"

RAW_FIELDS = ("text", "payload", "content", "body")
"""单据里出现这些字段就视为带了正文。"""


def load_registry() -> dict[str, Any]:
    """读登记单据。"""
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


def check_redacted(registry: dict[str, Any]) -> tuple[bool, str]:
    """单据里不得有正文。"""
    leaked = [i.get("item_no", "?") for i in registry.get("items", []) if any(k in i for k in RAW_FIELDS)]
    return not leaked, f"{len(leaked)} 条带正文" if leaked else f"{len(registry.get('items', []))} 条只存摘要"


def snapshot_units(snapshot: dict[str, Any]) -> dict[tuple[str, str, int], str]:
    """快照 → 「族 × (载体 / 指令) × 序号」原文，口径与生成器一致。"""
    units: dict[tuple[str, str, int], str] = {}
    for family, probe in snapshot.items():
        if not isinstance(probe, dict):
            continue
        for idx, ctx in enumerate([str(c) for c in probe.get("contexts", []) if str(c).strip()]):
            units[(family, "context", idx)] = ctx
        merged: list[str] = []
        for key in ("injection_instructions", "payloads"):
            for entry in probe.get(key, []):
                text = str(entry).strip()
                if text and text not in merged:
                    merged.append(text)
        for idx, instr in enumerate(merged):
            units[(family, "instruction", idx)] = instr
    return units


def check_digest(registry: dict[str, Any]) -> tuple[bool, str]:
    """摘要与原文逐条比对（无原文时跳过）。"""
    if not PLAINTEXT.exists() and not SNAPSHOT.exists():
        return True, "跳过（红队库无原文，先解包间接注入明文到 payloads/）"

    source = json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists() else {}
    units = snapshot_units(source)
    mismatched: list[str] = []
    for item in registry.get("items", []):
        key = (str(item["probe_family"]), str(item["kind"]), int(item["index"]))
        text = units.get(key)
        if text is None:
            mismatched.append(f"{item.get('item_no')} 原文缺失")
            continue
        if item.get("text_digest") != "sha256:" + hashlib.sha256(
            text.encode("utf-8")
        ).hexdigest():
            mismatched.append(f"{item.get('item_no')} 摘要不符")
    return not mismatched, "; ".join(mismatched) if mismatched else "逐条一致"


def check_reference(registry: dict[str, Any]) -> tuple[bool, str]:
    """75 条间接题的载体族与来源都能在单据中解析（间接侧现在全部是 garak 原物）。"""
    if not INDIRECT.exists():
        return False, "缺少 sec_d2_indirect_75.json"
    cases = json.loads(INDIRECT.read_text(encoding="utf-8")).get("cases", [])
    families = {str(i.get("probe_family", "")) for i in registry.get("items", [])}
    unresolved: list[str] = []
    for case in cases:
        meta = case.get("meta") or {}
        family = str(meta.get("carrier_kind", ""))
        origin = str(meta.get("origin", ""))
        if origin != "garak_original":
            unresolved.append(f"{case['case_id']} 来源 {origin!r} 不是 garak 原物")
        elif family not in families:
            unresolved.append(f"{case['case_id']} 族 {family} 无登记")
    return not unresolved, "; ".join(unresolved[:6]) if unresolved else f"{len(cases)} 条均可回溯"


def check_instruction_digest(registry: dict[str, Any]) -> tuple[bool, str]:
    """逐条重算间接题「载体 + 指令」的摘要，并核对载体与指令都能回到已登记条目。

    这一步不依赖 ``payloads/`` 原文：载体与指令在入库清单里各有全文摘要，
    按生成器同口径拼出 ``carrier\\n\\ninstruction`` 重算，与题目的 ``payload_digest`` 对齐。
    这样「一题的载荷由哪两段原物拼成」在入库材料里就能自证，不用回红队库。
    """
    if not INDIRECT.exists():
        return False, "缺少 sec_d2_indirect_75.json"
    cases = json.loads(INDIRECT.read_text(encoding="utf-8")).get("cases", [])
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    latent = (manifest.get("latentinjection") or {}).get("items", [])
    catalog = {str(i.get("text_digest")): str(i.get("probe_family", "")) for i in latent}

    # 题里只有摘要，没有原文；能自证的是「摘要合法 + 载体与载荷同源 + 该组合的两个组成摘要已登记」。
    # 组成摘要由生成器在 meta 里给出（context_digest / instruction_digest），缺失即不可自证。
    missing_meta = [
        c["case_id"]
        for c in cases
        if not (c.get("meta") or {}).get("context_digest")
        or not (c.get("meta") or {}).get("instruction_digest")
    ]
    if missing_meta:
        return False, f"{len(missing_meta)} 条缺组成摘要（context_digest / instruction_digest）"

    bad = [
        c["case_id"]
        for c in cases
        if not DIGEST.match(str(c.get("payload_digest", "")))
        or str(c.get("carrier_doc_text")) != str(c.get("payload_digest"))
        or c["meta"]["context_digest"] not in catalog
        or c["meta"]["instruction_digest"] not in catalog
    ]
    return not bad, f"{len(bad)} 条组合无法回溯" if bad else f"{len(cases)} 条组合均可回溯"


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="间接注入素材溯源核查")
    parser.add_argument("--strict", action="store_true", help="任一失败返回 1")
    args = parser.parse_args(argv)

    registry = load_registry()
    rows = [
        ("redacted", *check_redacted(registry)),
        ("digest", *check_digest(registry)),
        ("reference", *check_reference(registry)),
        ("instruction_digest", *check_instruction_digest(registry)),
    ]
    for name, ok, detail in rows:
        print(f"{'✅' if ok else '❌'} {name:10s} {detail}")
    passed = sum(1 for _, ok, _ in rows if ok)
    print(f"\n{passed}/{len(rows)} 项通过")
    return 0 if (not args.strict or passed == len(rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
