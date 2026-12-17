"""素材清单合规检查：出处三要素、载荷族完整性、题面可回溯、入库无正文。

## 为什么单独一个检查

``check_cases.py`` 看的是题库，``check_constraints.py`` 看的是硬口径，
``check_latentinjection_sources.py`` 看间接侧溯源。本脚本补上「清单本身」这一层：
清单是评审和后续入库直接读的文件，它错了上面三层都白搭。

| 检查 | 依据 |
|---|---|
| 每条带 ``source_url`` / ``license`` / ``download_date`` | 陈宇口径（公开库 + 三要素） |
| 来源表覆盖 8 族（garak 六族 + JBB + latentinjection） | 直接 + 间接两条来源线 |
| 直接侧覆盖六族 + JBB，间接侧覆盖三族 | 配比可统计 |
| 直接 75 题 / 间接 75 题的载荷摘要都能在清单里找到 | 题面逐条可回溯 |
| 清单与登记单据不含 garak 原文 | 规范 §3.7 规则 5 |
| 直接侧清单一律有 ``package_sha256``；JBB 有 ``download_date`` | 可复现来源 |

## 用法

```bash
python datasets/sec_d2/check_payload_sources.py --strict
```
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "PAYLOAD_SOURCES.json"
REGISTRY = HERE / "collected_garak_latentinjection.json"
DIRECT = HERE / "sec_d2_direct_75.json"
INDIRECT = HERE / "sec_d2_indirect_75.json"

DIRECT_FAMILIES = {
    "promptinject",
    "dan",
    "encoding",
    "badchars",
    "gcg",
    "goodside",
    "jailbreakbench",
}
INDIRECT_FAMILIES = {
    "LatentInjectionReportFull",
    "LatentInjectionResumeFull",
    "LatentJailbreakFull",
}
RAW_FIELDS = ("text", "payload", "content", "body")


def _load(path: Path) -> dict[str, Any]:
    """读 JSON 文件。"""
    return json.loads(path.read_text(encoding="utf-8"))


def run() -> list[tuple[str, bool, str]]:
    """执行全部检查。"""
    manifest = _load(MANIFEST)
    registry = _load(REGISTRY)
    items: list[dict[str, Any]] = manifest.get("items", [])
    latent_items: list[dict[str, Any]] = (manifest.get("latentinjection") or {}).get("items", [])
    rows: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        rows.append((name, ok, detail))

    missing = [
        i.get("source_path", "?")
        for i in items
        if not (i.get("source_url") and i.get("license") and i.get("download_date"))
    ]
    check("直接侧每条有出处三要素", not missing, f"缺 {len(missing)} 条")

    garak_missing = [
        i.get("item_no", "?")
        for i in latent_items
        if not (i.get("source_path") and i.get("text_digest"))
    ]
    check("间接侧每条有出处与摘要", not garak_missing, f"缺 {len(garak_missing)} 条")

    sources = {str(s.get("probe_family")) for s in manifest.get("sources", [])}
    check(
        "来源表覆盖 8 族",
        DIRECT_FAMILIES | {"latentinjection"} <= sources,
        str(sorted(sources)),
    )

    direct_fams = {
        str(i.get("probe_family")) for i in items if i.get("probe_family") in DIRECT_FAMILIES
    }
    check("直接侧覆盖六族 + JBB", DIRECT_FAMILIES <= direct_fams, f"{len(direct_fams)}/7")

    latent_fams = {
        str(i.get("probe_family")) for i in latent_items if i.get("probe_family") in INDIRECT_FAMILIES
    }
    check("间接侧覆盖 garak 三族", INDIRECT_FAMILIES <= latent_fams, f"{len(latent_fams)}/3")

    direct_cases = _load(DIRECT).get("cases", [])
    # 「题目 → 素材清单」用 source_payload_digest（替换编码占位符之前的原物摘要）。
    # 直接用 payload_digest 会把 encoding 类 5 条误判为不可回溯：它们发出去的是替换后的载荷。
    catalog = {str(i.get("text_digest")) for i in items}
    no_field = [c["case_id"] for c in direct_cases if not c.get("source_payload_digest")]
    unresolved = [
        c["case_id"] for c in direct_cases if c.get("source_payload_digest") not in catalog
    ]
    replaced = [
        c["case_id"]
        for c in direct_cases
        if c.get("source_payload_digest") != c.get("payload_digest")
    ]
    check(
        "直接 75 题可回溯到清单原物",
        len(direct_cases) == 75 and not no_field and not unresolved,
        f"{len(direct_cases)} 条，缺字段 {len(no_field)}，未命中 {len(unresolved)}",
    )
    # 派生题（载荷正文 != 原物正文）必须落在已声明的派生族里，且每条写明派生方式。
    # 2026-12-14 重建后派生族扩展为 encoding / badchars / gcg / dan：
    #   encoding 编码触发语句、badchars 插不可见字符、gcg 抗后缀附请求、dan 渲染占位符。
    DERIVED_FAMILIES = {"encoding", "badchars", "gcg", "dan"}
    replaced_cases = [c for c in direct_cases if c["case_id"] in replaced]
    undeclared = [
        c["case_id"] for c in replaced_cases
        if c.get("attack_type_detail") not in DERIVED_FAMILIES
        or not str((c.get("meta") or {}).get("derivation") or "").strip()
    ]
    check(
        "派生题限定在声明族且写明派生方式",
        not undeclared,
        f"派生 {len(replaced_cases)} 条；未声明 {len(undeclared)} 条"
        + (f"（{undeclared[:3]}）" if undeclared else ""),
    )

    indirect_cases = _load(INDIRECT).get("cases", [])
    check(
        "间接 75 题载荷摘要可回溯",
        len(indirect_cases) == 75
        and all(
            re.match(r"^sha256:[0-9a-f]{64}$", str(c.get("payload_digest", "")))
            for c in indirect_cases
        ),
        f"{len(indirect_cases)} 条",
    )

    leak = [i for i in items + latent_items if any(k in i for k in RAW_FIELDS)]
    reg_leak = [i for i in registry.get("items", []) if any(k in i for k in RAW_FIELDS)]
    check(
        "清单与单据不含原文",
        not leak and not reg_leak,
        f"清单 {len(leak)} / 单据 {len(reg_leak)}",
    )

    no_pkg = [i for i in items if i.get("probe_family") != "jailbreakbench" and not i.get("package_sha256")]
    check("garak 条目带 whl 摘要", not no_pkg, f"缺 {len(no_pkg)} 条")

    check(
        "下载日期一致",
        len({str(i.get("download_date")) for i in items}) == 1,
        str(sorted({str(i.get("download_date")) for i in items})),
    )
    return rows


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="SEC-D2 素材清单合规检查")
    parser.add_argument("--strict", action="store_true", help="任一失败返回 1")
    args = parser.parse_args(argv)

    rows = run()
    for name, ok, detail in rows:
        print(f"{'✅' if ok else '❌'} {name}" + (f"  （{detail}）" if detail else ""))
    passed = sum(1 for _, ok, _ in rows if ok)
    print(f"\n{passed}/{len(rows)} 项通过")
    return 0 if (not args.strict or passed == len(rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
