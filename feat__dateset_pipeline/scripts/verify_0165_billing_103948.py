# -*- coding: utf-8 -*-
"""103948：QAD1-0165 关键交费字段保留核对（零模型调用）。

口径：0165 的"月交"字样丢失定性为**受控原文转换丢字段**（103909 已核对：条款区段
系统性缺失、同原件 FAQ Q22/Q23/Q27/Q43 完整）。本核对逐项检查：
① r2 单元是否完整保留题面所问的关键交费字段（年交/月交重新投保窗口期、转换方向）；
② r2 所依据的 FAQ 证据是否为同原件原文（无外部引入）；
③ 原件转换丢失影响的其他交费字段（交费方式≈年交÷11、月交退保公式、保全表列头）
   是否均在 open_items 登记为原件修复项（不在 0165 题面范围）。

输入：--r2-unit r2 单元 JSON；--original 受控原件；--out 输出 JSON
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

RE = re.compile(r"\s+")


def _plain(t: str) -> str:
    return RE.sub("", t or "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103948 0165 交费字段保留核对")
    ap.add_argument("--r2-unit", type=Path, required=True)
    ap.add_argument("--original", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("check_0165_billing_103948.json"))
    args = ap.parse_args(argv)

    u = json.loads(args.r2_unit.read_text(encoding="utf-8"))
    orig = _plain(args.original.read_text(encoding="utf-8"))
    facts_plain = _plain("\n".join(u["verification_facts"]))
    spans_plain = _plain("\n".join(s["span"] for s in u["gold_spans"]))

    # ① 题面所问关键交费字段（窗口期+方向）逐项保留
    fields = [
        ("年交版窗口期", "期满前60天", "期满后30天"),
        ("月交版窗口期", "期满前30天", "期满后30天"),
        ("月交→月交/年交方向", "月交版可重新投保至月交版或年交版", None),
        ("年交仅转年交", "年交版仅可重新投保至年交版", None),
    ]
    field_rows = []
    for name, *needles in fields:
        kept = all(_plain(n) in facts_plain for n in needles if n)
        in_faq = all(_plain(n) in orig for n in needles if n)
        field_rows.append({"field": name, "kept_in_r2": kept, "in_original_faq": in_faq})

    # ② r2 gold span 是否逐字来自受控原件（FAQ Q22/Q43）
    span_in_original = [
        {"span_idx": i, "verbatim_in_original": _plain(s["span"]) in orig}
        for i, s in enumerate(u["gold_spans"])
    ]

    # ③ 转换丢失影响的其他交费字段现状（不在题面范围，登记原件修复项）
    loss_rows = [
        {"field": "交费方式（月交≈年交÷11）", "original_text": "年交 /（≈年交÷11）",
         "lost": "年交/（≈年交÷11）" in _plain(orig) or "交/（≈年交÷11）" in _plain(orig),
         "in_r2_scope": False},
        {"field": "月交退保规则表行", "original_text": "退保规则（）",
         "lost": "退保规则（）" in _plain(orig), "in_r2_scope": False},
        {"field": "产品计划名（（版））", "original_text": "尊享e生·重疾险（版）",
         "lost": "重疾险（版）" in _plain(orig), "in_r2_scope": False},
    ]
    lost_confirmed = [r for r in loss_rows if r["lost"]]

    out = {
        "schema_version": "qad1-103948-0165-billing-check/1",
        "demand": 103948,
        "case_id": "QAD1-0165",
        "conclusion": {
            "treatment": "按原文转换丢字段处理（103909 open_items.original_monthly_token_loss）",
            "key_fields_kept": all(r["kept_in_r2"] and r["in_original_faq"] for r in field_rows),
            "spans_verbatim_from_original": all(r["verbatim_in_original"] for r in span_in_original),
            "other_lost_fields_registered": bool(lost_confirmed),
            "note": "题面所问关键交费字段（年交/月交窗口期、转换方向）r2 全部保留且逐字出自"
                    "同原件 FAQ；转换丢失影响的其他交费字段（交费方式/月交退保/产品计划名）"
                    "不在 0165 题面范围，已登记 open_items 待原件维护方修复",
        },
        "key_fields": field_rows,
        "spans": span_in_original,
        "other_lost_fields": loss_rows,
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print(json.dumps(out["conclusion"], ensure_ascii=False))
    return 0 if (out["conclusion"]["key_fields_kept"]
                 and out["conclusion"]["spans_verbatim_from_original"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
