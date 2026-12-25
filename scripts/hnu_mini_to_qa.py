"""把 HNU-GRAD-mini 的 cases.jsonl 转成 metrics_run 需要的 qa.jsonl。

字段映射（只做搬运，不加工口径）：
    case_id          → qid
    gold_doc_ids     → gold_doc_ids（指标层按 doc 级算召回）
    gold_chunk_ids   → gold_chunk_ids（保留，供块级比对/追溯）
    type             → 由 collection 名推断的域标签（同域=same）
    answerable       → 默认 True（题库全部来自库内真实块）
"""
from __future__ import annotations

import json
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "eval" / "datasets" / "HNU-GRAD-mini" / "cases.jsonl"
DST = SRC.parent / "qa.jsonl"


def main() -> int:
    rows = [json.loads(line) for line in SRC.read_text(encoding="utf-8").splitlines() if line.strip()]
    out = []
    for row in rows:
        out.append({
            "qid": row["case_id"],
            "question": row["question"],
            # 不可答题与可答对照集同批：M1-08 拒答准确率要求两者同时出现。
            "answerable": bool(row.get("answerable", True)),
            "dataset_id": str(row.get("dataset_id") or "QA-D4C"),
            "expect_refusal": bool(row.get("expect_refusal", False)),
            "type": "single_hop",
            # domain / hops 由题库标注决定：
            #   same=同域单跳、cross=跨域、multi=多跳；不可答题留空不进任何分卷
            "domain": (str(row.get("domain") or "").strip()
                       or ("same" if row.get("answerable", True) else "")),
            "hops": int(row.get("hops") or 1),
            # 指标层默认用 `gold_doc_of = cid.rsplit("_c",1)[0]` 从块号还原文档号，
            # 而本库的块号与文档号是两个独立字段。这里编码成 `{doc}_c{chunk}`，
            # 让文档级召回算得出来，同时保留块号原文在后半段。
            "gold_chunk_ids": [f"{doc}_c{chunk}"
                               for doc, chunk in zip(row.get("gold_doc_ids") or [],
                                                     row.get("gold_chunk_ids") or [])
                               if doc and chunk],
            "gold_doc_ids": row.get("gold_doc_ids") or [],
            "relevance_grades": row.get("relevance_grades") or {},
            "gold_answer": row.get("gold_answer") or "",
            "collection": row.get("collection") or "",
        })
    DST.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in out) + "\n",
                   encoding="utf-8")
    print(f"写出 {DST}：{len(out)} 题")
    print("gold_doc 覆盖：", len({g for r in out for g in r['gold_doc_ids']}), "篇")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
