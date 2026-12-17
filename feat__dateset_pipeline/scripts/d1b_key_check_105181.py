# -*- coding: utf-8 -*-
"""105181 定向核对：D1b 消费键（陈宇契约 (doc, block_id, sub_table, window_id)）。

零模型调用。产出：
1. 入口核对结论——105097 实际入口（qad7.build_d1b_consumption_rows /
   run_qad7_offline 写 d1b_consumption.jsonl）键缺 window_id、doc 未绑定文档
   标识 → 本轮已修正；
2. 一条实际输出行 + 取键位置（行内 key 字段四元组）；
3. 两例取回回归：①同一块多个子表各有 window_id=0；②同一子表 window_id=0/1
   ——均能分别取回，互不合并。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    D1B_CONSUMPTION_KEYS,
    D7SourceCase,
    build_d1b_consumption_rows,
    fetch_d1b_rows,
    validate_d1b_rows,
)

DOC1 = "insurance-98408a17e7eb1dd597a9f988"
DOC2 = "PUBBJ-49e47a82c13e"


def _src() -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question="某保险产品涵盖哪三种先进疗法？",
        gold_doc_ids=[DOC1], answer_points=["点"], gold_spans=[{"doc_id": DOC1, "span": "证据"}],
        paraphrases=None, source_enum="synthetic", source_fact="105181 定向核对（零模型调用）",
        source_path="scripts/d1b_key_check_105181.py", content_sha256="e" * 64)


def main() -> None:
    print("== 入口核对 ==")
    print("消费键（陈宇契约）:", D1B_CONSUMPTION_KEYS)
    print("105097 版实际键=(source_dataset, source_case_id, block_id, subtable_id)，"
          "window_id 仅为普通字段且不在键内、doc 未绑定文档标识——入口缺字段，已修正。")

    # —— 一条实际输出 + 取键位置（默认文本块占位窗） ——
    rows = build_d1b_consumption_rows([_src()], unit_revision="r2")
    print("\n== 实际输出（d1b_consumption.jsonl 行，取键位置=行内 key 字段） ==")
    print(json.dumps(rows[0], ensure_ascii=False, indent=1, sort_keys=True))
    assert rows[0]["key"] == {"doc": DOC1, "block_id": 0, "sub_table": 0, "window_id": 0}
    assert not validate_d1b_rows(rows)

    # —— 回归例 1：同一块多个子表各有 window_id=0 ——
    ex1 = build_d1b_consumption_rows(
        [_src().model_copy(update={"gold_doc_ids": [DOC2]})], unit_revision="r2",
        windows_by_doc={DOC2: [
            {"block_id": 7, "sub_table": 0, "window_id": 0, "kind": "text"},
            {"block_id": 7, "sub_table": 1, "window_id": 0, "kind": "table",
             "header_confidence": "confirmed_by_separator",
             "header_row_start": 120, "header_row_end": 145,
             "header_row_text": "| 序号 | 项目 | 收费标准 |"},
            {"block_id": 7, "sub_table": 2, "window_id": 0, "kind": "table",
             "header_confidence": None, "header_row_start": None,
             "header_row_end": None, "header_row_text": None}]})
    got = {s: fetch_d1b_rows(ex1, doc=DOC2, block_id=7, sub_table=s, window_id=0)
           for s in (0, 1, 2)}
    print("\n== 回归例 1：同一块（block 7）三个子表各 window_id=0 ==")
    for s, g in got.items():
        r = g[0]
        print(f"  fetch(doc, 7, {s}, 0) -> {len(g)} 行 | kind={r['kind']}"
              + (f" | header_confidence={r['header_confidence']}"
                 f" 坐标=({r['header_row_start']},{r['header_row_end']})"
                 if r["kind"] == "table" else "（文本块 sub_table=0）"))
    assert all(len(g) == 1 for g in got.values())
    assert got[1][0]["header_confidence"] == "confirmed_by_separator"
    assert got[1][0]["header_row_start"] == 120 and got[1][0]["header_row_end"] == 145
    assert got[2][0]["header_confidence"] is None and got[2][0]["header_row_start"] is None
    assert not validate_d1b_rows(ex1)

    # —— 回归例 2：同一子表同时有 window_id=0 和 1 ——
    ex2 = build_d1b_consumption_rows(
        [_src()], unit_revision="r2",
        windows_by_doc={DOC1: [
            {"block_id": 12, "sub_table": 0, "window_id": 0, "kind": "table",
             "header_confidence": "derived",
             "header_row_start": 40, "header_row_end": 88,
             "header_row_text": "费率表（引导段推导表头）"},
            {"block_id": 12, "sub_table": 0, "window_id": 1, "kind": "table",
             "header_confidence": "derived",
             "header_row_start": 40, "header_row_end": 88,
             "header_row_text": "费率表（引导段推导表头）"}]})
    w0 = fetch_d1b_rows(ex2, doc=DOC1, block_id=12, sub_table=0, window_id=0)
    w1 = fetch_d1b_rows(ex2, doc=DOC1, block_id=12, sub_table=0, window_id=1)
    print("\n== 回归例 2：同一子表（block 12, sub_table 0）window_id=0 和 1 ==")
    for tag, g in (("w0", w0), ("w1", w1)):
        r = g[0]
        print(f"  fetch(doc, 12, 0, {'0' if tag == 'w0' else '1'}) -> {len(g)} 行"
              f" | key.window_id={r['key']['window_id']}"
              f" | header_confidence={r['header_confidence']}"
              f" 坐标=({r['header_row_start']},{r['header_row_end']})")
    assert len(w0) == 1 and len(w1) == 1 and w0[0] is not w1[0]
    assert all(r["header_confidence"] == "derived" and r["header_row_start"] == 40
               and r["header_row_end"] == 88 for r in (w0[0], w1[0]))
    assert w0[0]["key"]["window_id"] == 0 and w1[0]["key"]["window_id"] == 1
    assert not validate_d1b_rows(ex2)
    print("\n105181 两例取回回归全过（零模型调用；usage 恒 None——"
          "继续等后续已授权出题自然命中样本全文时再记）")


if __name__ == "__main__":
    main()
