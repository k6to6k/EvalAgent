# -*- coding: utf-8 -*-
"""105215 定向核对：用陈宇实际联评物料核 D1b 表头字段（零模型调用）。

物料：D1b复跑_20261201/windows_char836_64_snap20_v04.jsonl（陈宇联评实际输出；
898 行=754 表格窗 + 144 文本窗）+ rerun_v03.py（表头归属生成逻辑 L135-179）。

对接口径（rerun_v03.py L156-158）：header_confidence 枚举
confirmed_by_separator / derived；表头坐标 = header_row_start/header_row_end
字符区间对 + header_row_text 原文切片。105181 回归示例的 0.98/0.91 为
测试夹具自造数值（非入口改写）；但 105181 版转换层表格行只透传自造单值
header_row 字段——喂陈宇物料会丢坐标对 → 本轮已修转换层（0.3.2）。

产出：
1. 陈宇 v04 实际表格窗行（confirmed_by_separator）喂转换入口 → 导出回读核对
   枚举/坐标/文本逐字原样；
2. derived 枚举行（物料无实例——v04 754 窗全为 confirmed_by_separator，
   derived 按 rerun_v03.py L157-158 分支语义用夹具行核对保留行为）→
   导出回读各核一次；
3. 同 doc 多窗（同一块多子表 / 同一子表多 window）取回防撞复核。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    HEADER_CONFIDENCE_ENUM,
    HEADER_ROW_FIELDS,
    D7SourceCase,
    build_d1b_consumption_rows,
    fetch_d1b_rows,
    validate_d1b_rows,
)

MATERIAL = (Path.home() / "maifast/files/projects/PRJ-20261015104315"
            / "D1b复跑_20261201/windows_char836_64_snap20_v04.jsonl")


def load_material() -> dict[str, list[dict]]:
    by_doc: dict[str, list[dict]] = {}
    for line in MATERIAL.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        by_doc.setdefault(r["doc"], []).append(r)
    return by_doc


def _src(doc: str) -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD2-0036", dataset_id="QA-D2", revision="r1",
        question="105215 定向核对（零模型调用，不入登记）？", gold_doc_ids=[doc],
        answer_points=["核对点"], gold_spans=[{"doc_id": doc, "span": "证据"}],
        paraphrases=None, source_enum="SELF_GEN",
        source_fact="105215 定向核对夹具（陈宇 D1b复跑 v04 物料回归）",
        source_path="scripts/d1b_header_check_105215.py", content_sha256="f" * 64)


def main() -> None:
    by_doc = load_material()
    # 选表格窗最多的两个 doc：宠物险医院清单（713 行）+ 04_全民星（76 行）
    docs = sorted(by_doc, key=lambda d: -sum(1 for r in by_doc[d]
                                             if r.get("block_kind") == "table"))
    doc_a = docs[0]  # 大 doc：多表头段/多窗
    doc_b = docs[1]
    mat_a = by_doc[doc_a]
    print("== 物料口径 ==")
    print("header_confidence 枚举:", HEADER_CONFIDENCE_ENUM)
    print("表头字段:", ("header_confidence",) + HEADER_ROW_FIELDS)
    hc_vals = {r.get("header_confidence") for r in mat_a if r.get("block_kind") == "table"}
    print(f"物料 {doc_a[:36]}… 表格窗 header_confidence 实际值: {hc_vals}"
          "（derived 在 v04 物料无实例——按 rerun_v03.py L157-158 分支语义夹具核对）")

    # —— 1. 陈宇实际物料行喂转换入口（doc_a 全部 713 窗） ——
    rows = build_d1b_consumption_rows([_src(doc_a)], unit_revision="r2",
                                      windows_by_doc={doc_a: mat_a})
    issues = validate_d1b_rows(rows)
    print(f"\n== 陈宇物料行（{len(mat_a)} 窗）喂转换入口 ==")
    print("validate:", "无问题" if not issues else issues[:3])
    assert not issues
    tbl = [r for r in rows if r["kind"] == "table"]
    txt = [r for r in rows if r["kind"] == "text"]
    print(f"表格窗 {len(tbl)} 行（枚举原样: confirmed_by_separator×"
          f"{sum(1 for r in tbl if r['header_confidence'] == 'confirmed_by_separator')}）"
          f" | 文本窗 {len(txt)} 行（sub_table=0×{sum(1 for r in txt if r['key']['sub_table'] == 0)}）")
    assert all(r["header_confidence"] == "confirmed_by_separator" for r in tbl)
    # 逐窗核对：坐标对/文本与物料逐字一致（原样保留，不改写不丢）
    mat_by_key = {(r["doc"], r["block_id"], r.get("sub_table", 0), r["window_id"]): r
                  for rows_doc in by_doc.values() for r in rows_doc}
    for r in tbl:
        m = mat_by_key[(r["key"]["doc"], r["key"]["block_id"],
                        r["key"]["sub_table"], r["key"]["window_id"])]
        assert r["header_row_start"] == m["header_row_start"]
        assert r["header_row_end"] == m["header_row_end"]
        assert r["header_row_text"] == m["header_row_text"]
        assert r["header_confidence"] == m["header_confidence"]

    # —— 2. 导出回读后各核一次（confirmed_by_separator=物料实际行；derived=夹具行） ——
    out = Path(tempfile.gettempdir()) / "d1b_header_check_105215.jsonl"
    # derived 夹具行（物料无实例——枚举保留行为核对）
    derived_win = {"block_id": -1, "sub_table": 0, "window_id": 0, "kind": "table",
                   "header_confidence": "derived",
                   "header_row_start": 0, "header_row_end": 24,
                   "header_row_text": "附表：医院清单（引导段推导表头）"}
    rows_b = build_d1b_consumption_rows(
        [_src(doc_b)], unit_revision="r2",
        windows_by_doc={doc_b: by_doc[doc_b] + [derived_win]})
    assert not validate_d1b_rows(rows_b)
    out.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                           for r in rows_b), encoding="utf-8", newline="\n")
    back = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert not validate_d1b_rows(back)
    print(f"\n== 导出回读（{out.name}，{len(back)} 行）后各核一次 ==")
    # 核 1：confirmed_by_separator（陈宇物料实际行）
    conf_rows = [r for r in back if r.get("header_confidence") == "confirmed_by_separator"]
    sample = conf_rows[0]
    m = mat_by_key.get((sample["key"]["doc"], sample["key"]["block_id"],
                        sample["key"]["sub_table"], sample["key"]["window_id"]))
    match_ok = (m is not None
                and sample["header_row_start"] == m["header_row_start"]
                and sample["header_row_end"] == m["header_row_end"]
                and sample["header_row_text"] == m["header_row_text"])
    print(f"  confirmed_by_separator ×{len(conf_rows)} | 样例 {sample['key']} "
          f"坐标=({sample['header_row_start']},{sample['header_row_end']}) "
          f"枚举/坐标/文本与物料一致: {match_ok}")
    assert m and sample["header_row_start"] == m["header_row_start"] \
        and sample["header_row_text"] == m["header_row_text"]
    # 核 2：derived（枚举行——导出回读原样）
    derived_back = fetch_d1b_rows(back, doc=doc_b, block_id=-1, sub_table=0, window_id=0)
    print(f"  derived ×{len(derived_back)} | {derived_back[0]['key']} "
          f"枚举={derived_back[0]['header_confidence']} "
          f"坐标=({derived_back[0]['header_row_start']},{derived_back[0]['header_row_end']}) "
          f"文本原样={derived_back[0]['header_row_text']}")
    assert len(derived_back) == 1 and derived_back[0]["header_confidence"] == "derived"
    assert derived_back[0]["header_row_text"] == "附表：医院清单（引导段推导表头）"
    # 同一子表同窗位防撞复核：物料 doc_b 自身窗 + derived 夹具窗并存各自取回
    assert all(r["usage"] is None for r in back)

    print("\n== 同 doc 多窗防撞复核（导出回读后取回） ==")
    # 同一块多个子表各 window_id=0（物料华虹季报实际存在：block 7/11/15/17/19）
    from collections import defaultdict
    block_groups = defaultdict(set)
    for r in back:
        if r["kind"] == "table":
            block_groups[(r["key"]["doc"], r["key"]["block_id"])].add(r["key"]["sub_table"])
    multi = {k: sorted(v) for k, v in block_groups.items() if len(v) > 1}
    print(f"  同块多子表（各 window_id 起始 0）块数: {len(multi)}")
    for (d, b), subs in list(multi.items())[:3]:
        for s in subs:
            got = fetch_d1b_rows(back, doc=d, block_id=b, sub_table=s, window_id=0)
            assert len(got) == 1
    # 同一子表 window_id=0/1（物料 doc_a 医院清单实际存在）
    sub_groups = defaultdict(set)
    for r in tbl:
        sub_groups[(r["key"]["doc"], r["key"]["block_id"], r["key"]["sub_table"])].add(
            r["key"]["window_id"])
    multi_w = [k for k, ws in sub_groups.items() if 0 in ws and 1 in ws]
    print(f"  同子表 window_id=0/1 并存子表数: {len(multi_w)}")
    for d, b, s in multi_w[:2]:
        for w in (0, 1):
            got = fetch_d1b_rows(rows, doc=d, block_id=b, sub_table=s, window_id=w)
            assert len(got) == 1 and got[0]["key"]["window_id"] == w
    print("\n105215 表头字段核对全过：两枚举导出回读各核一次、坐标对与文本逐字原样、"
          "多窗防撞复核通过（零模型调用；usage 恒 None）。")


if __name__ == "__main__":
    main()
