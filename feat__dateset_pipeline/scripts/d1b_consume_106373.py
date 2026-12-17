# -*- coding: utf-8 -*-
"""106373：D1b 复检包 v3 走实际 D1b 消费入口（零模型调用，零账本/登记写入）。

实际入口 = qad7 的 D1b 消费骨架（QAD7_PIPELINE_VERSION
s2-qad7/0.3.2-offline-derive-105097-d1bkey——105181 陈宇四元组键修正 +
105215 表头字段精确化）：
    build_d1b_consumption_rows → validate_d1b_rows → fetch_d1b_rows
源用夹具 D7SourceCase（不入登记、不落产物——与 d1b_header_check_105215
同口径）；物料 = 附件 D1b复检包v3_给郑松屹_20261202(1).zip（外层 SHA-256
前缀 d0666a69；v0.4 JSONL 前缀 3bfdd3ef；SUMS 逐成员复验）。

回执要素：
  1) 消费版本（入口版本 × 物料 v0.4 × selfcheck 报告口径）；
  2) finance_04（按 fulltext/finance_04.md 内容指纹对应 doc）全部窗的
     四元组与实际渲染顺序（=消费入口输出顺序，即 JSONL 文件序），
     其中 window_id=0 的窗单列；
  3) 原文跨度回指：窗口 text 须为 fulltext 原文 [char_start:char_end]
     逐字切片——全部 doc 全窗核验 + 保险样例与正文（text 块）样例明细；
  4) usage/prompt_tokens 恒 None（D1B_USAGE_STATUS——未专跑，等自然流量
     API 原值再补，不造数）。

107528 修复：全文读取切至公共入口 read_d1b_fulltext（原字节 UTF-8 直解
保留行尾）。此前 read_text（universal newlines 把包内 CRLF 归一为 LF）曾
致「insurance 字节级失败、\n→\r\n 重建一致」的读取伪影（106631 已以 ZIP
原字节基准证实包内实为 CRLF、898/898 全过；已关闭的联评结论沿用）。本
脚本删伪前提重建口径，改原字节基准断言，并附两个定点跨度复核
（insurance_09 [366905,367000)、finance_03 [2808,2809)）。

用法：python3 scripts/d1b_consume_106373.py [zip 路径]
（缺省=D1b复跑_20261201 原包；解压与回执 JSON 落 scratch）
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    D1B_USAGE_STATUS,
    D7SourceCase,
    QAD7_PIPELINE_VERSION,
    build_d1b_consumption_rows,
    fetch_d1b_rows,
    read_d1b_fulltext,
    read_d1b_fulltext_path,
    validate_d1b_rows,
)

DEFAULT_ZIP = Path.home() / (
    "maifast/files/projects/PRJ-20261015104315/D1b复跑_20261201/"
    "D1b复检包v3_给郑松屹_20261202.zip")  # 107528：指向现存原包（refs 附件已随会话清理）
OUTER_SHA_PREFIX = "d0666a69"
JSONL_SHA_PREFIX = "3bfdd3ef"
JSONL_NAME = "windows_char836_64_snap20_v04.jsonl"


def _src(doc_ids: list[str]) -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD2-0000", dataset_id="QA-D2", revision="r1",
        question="106373 D1b 消费入口实走（零模型调用，不入登记）？",
        gold_doc_ids=doc_ids, answer_points=["消费核对"],
        gold_spans=[{"doc_id": d, "span": "窗口"} for d in doc_ids],
        paraphrases=None, source_enum="SELF_GEN",
        source_fact="106373 消费夹具（郑松屹 D1b 复检包 v3 物料实走）",
        source_path="scripts/d1b_consume_106373.py", content_sha256="0" * 64)


def main() -> int:
    zip_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ZIP
    outer = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert outer.startswith(OUTER_SHA_PREFIX), f"外层指纹不符: {outer}"
    work = Path(tempfile.mkdtemp(prefix="d1b_consume_106373_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(zip_path) as zf:
        sums = {}
        for line in zf.read("SHA256SUMS.txt").decode("utf-8").splitlines():
            if line.strip():
                d, n = line.split("  ", 1)
                sums[n] = d
        bad = [n for n, d in sums.items()
               if hashlib.sha256(zf.read(n)).hexdigest() != d]
        assert not bad, f"SUMS 复验不一致: {bad}"
        zf.extractall(work)
    jsonl = work / JSONL_NAME
    jsonl_sha = hashlib.sha256(jsonl.read_bytes()).hexdigest()
    assert jsonl_sha.startswith(JSONL_SHA_PREFIX), f"v0.4 JSONL 指纹不符: {jsonl_sha}"
    selfcheck = json.loads((work / "selfcheck_v04_report.json").read_text(encoding="utf-8"))
    rows_mat = [json.loads(x) for x in jsonl.read_text(encoding="utf-8").splitlines() if x.strip()]

    # —— fulltext ↔ doc 映射（内容指纹回指）——
    by_doc: dict[str, list[dict]] = {}
    for r in rows_mat:
        by_doc.setdefault(r["doc"], []).append(r)
    file_doc: dict[str, str] = {}
    for f in sorted((work / "fulltext").glob("*.md")):
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        hits = [d for d, rs in by_doc.items() if rs[0]["doc_sha256"] == sha]
        assert len(hits) == 1, f"{f.name} 内容指纹对应 doc 数 {len(hits)}"
        file_doc[f.stem] = hits[0]

    # —— 实际入口消费：全 doc（渲染顺序 = JSONL 文件序）——
    doc_order = list(by_doc)
    consumed = build_d1b_consumption_rows(
        [_src(doc_order)], unit_revision="r2", windows_by_doc=by_doc)
    issues = validate_d1b_rows(consumed)
    assert not issues, issues
    assert all(r["usage"] is None for r in consumed)

    # —— 原文跨度回指（107528：公共入口原字节基准，保留行尾）——
    # 106631 更正（已关闭沿用）：包内 fulltext 实为 CRLF；此前 read_text 把
    # CRLF 归一为 LF 才出现「保险窗字节级失败、\n→\r\n 重建一致」伪影。
    span_report: dict[str, dict] = {}
    orig_text = {f: read_d1b_fulltext_path(work / "fulltext" / f"{f}.md")
                 for f in file_doc}
    doc_file = {d: f for f, d in file_doc.items()}
    for d, rs in by_doc.items():
        t = orig_text[doc_file[d]]
        lf = t.replace("\r\n", "\n")  # 仅作对照披露（读取伪影口径），不作基准
        raw_ok = sum(1 for r in rs if t[r["char_start"]:r["char_end"]] == r["text"])
        lf_ok = sum(1 for r in rs if lf[r["char_start"]:r["char_end"]] == r["text"])
        span_report[doc_file[d]] = {"windows": len(rs), "raw_byte_pass": raw_ok,
                                    "lf_normalized_pass": lf_ok,
                                    "fulltext_crlf": t.count("\r\n")}
        assert raw_ok == len(rs), (d, raw_ok, len(rs))  # 原字节基准全量逐字回指
    n_all = sum(len(rs) for rs in by_doc.values())
    # 两个定点跨度复核（106631 口径，原字节基准：精确窗逐字；无精确窗则
    # 该区间被某覆盖窗包含且覆盖窗整体逐字回指——区间可寻址可回指）
    spot = {}
    for stem, a, b in (("insurance_09", 366905, 367000),
                       ("finance_03", 2808, 2809)):
        t = orig_text[stem]
        rows_s = by_doc[file_doc[stem]]
        wins = [r for r in rows_s if (r["char_start"], r["char_end"]) == (a, b)]
        if wins:
            assert wins[0]["text"] == t[a:b], (stem, a, b)
            spot[stem] = {"exact_window": True, "span": (a, b),
                          "backref": "逐字一致 PASS"}
        else:
            cover = [r for r in rows_s
                     if r["char_start"] <= a and r["char_end"] >= b]
            assert cover, (stem, a, b)  # 区间可寻址：被窗口覆盖
            w = cover[0]
            assert w["text"] == t[w["char_start"]:w["char_end"]]  # 覆盖窗原字节回指
            spot[stem] = {"exact_window": False, "span": (a, b),
                          "cover_window": (w["char_start"], w["char_end"]),
                          "backref": "区间由覆盖窗包含，覆盖窗原字节逐字回指 PASS"}

    # —— finance_04：四元组 + 实际渲染顺序 + 窗 0 单列 ——
    f04 = file_doc["finance_04"]
    f04_rows = by_doc[f04]
    f04_quad = [{"#": i + 1,
                 "quad": (r["doc"], r["block_id"], r.get("sub_table", 0), r["window_id"]),
                 "kind": r["block_kind"], "span": (r["char_start"], r["char_end"]),
                 "win_len": r["win_len"], "overlap": r["overlap"],
                 "boundary_tier": r["boundary_tier"]}
                for i, r in enumerate(f04_rows)]
    win0 = [q for q in f04_quad if q["quad"][3] == 0]
    print("== 1) 消费版本 ==")
    print(f"入口: {QAD7_PIPELINE_VERSION}")
    print(f"物料: {JSONL_NAME} sha256={jsonl_sha}")
    print(f"selfcheck_v04: {json.dumps(selfcheck, ensure_ascii=False)[:220]}")
    print("\n== 2) finance_04（fulltext/finance_04.md ↔ doc 内容指纹回指）==")
    print(f"doc = {f04}")
    print(f"实际渲染顺序（消费入口输出序 = JSONL 文件序）共 {len(f04_quad)} 窗：")
    for q in f04_quad:
        print(f"  #{q['#']} quad=(doc={q['quad'][0][:24]}…, block_id={q['quad'][1]}, "
              f"sub_table={q['quad'][2]}, window_id={q['quad'][3]}) kind={q['kind']} "
              f"span={q['span']} win_len={q['win_len']} overlap={q['overlap']} "
              f"boundary={q['boundary_tier']}")
    print(f"窗 0 共 {len(win0)} 个（四元组）：")
    for q in win0:
        print(f"  (doc={q['quad'][0]}, block_id={q['quad'][1]}, "
              f"sub_table={q['quad'][2]}, window_id=0) kind={q['kind']} span={q['span']}")
    print("\n== 3) 原文跨度回指（公共入口 read_d1b_fulltext 原字节基准）==")
    fin_n = sum(v["windows"] for k, v in span_report.items() if k.startswith("finance"))
    ins_n = sum(v["windows"] for k, v in span_report.items() if k.startswith("insurance"))
    ins_lf = sum(v["lf_normalized_pass"] for k, v in span_report.items()
                 if k.startswith("insurance"))
    print(f"全 {len(by_doc)} doc / {n_all} 窗（doc_sha256 与包内 fulltext 9/9 一一对应）：")
    print(f"  原字节基准（保留行尾）：{n_all}/{n_all} 窗逐字回指全过"
          f"（finance {fin_n} + insurance {ins_n}）")
    print(f"  对照（LF 归一读取伪影口径）：insurance 仅 {ins_lf}/{ins_n}——"
          f"印证 106631 结论：差异全因 read_text 归一化 CRLF，非物料缺陷")
    print("  定点跨度：insurance_09 [366905,367000) 与 finance_03 [2808,2809)——"
          + "；".join(f"{k} {v['backref']}"
                     f"（{'精确窗' if v['exact_window'] else '覆盖窗'})"
                     for k, v in spot.items()))
    ins_doc = file_doc[[f for f in file_doc if f.startswith('insurance')][0]]
    ins_rows = by_doc[ins_doc]
    s = ins_rows[0]
    print(f"  保险样例: {ins_doc}（{len(ins_rows)} 窗）首窗 "
          f"quad=({s['doc'][:24]}…, {s['block_id']}, 0, {s['window_id']}) "
          f"span=({s['char_start']},{s['char_end']}) 切片头={s['text'][:16]!r}"
          f"（含 \\r\\n）")
    txt_rows = [r for rs in by_doc.values() for r in rs if r["block_kind"] == "text"]
    s2 = txt_rows[0]
    f2 = [f for f, d in file_doc.items() if d == s2["doc"]][0]
    print(f"正文样例: doc={s2['doc'][:30]}…（{f2}.md）text 块首窗 "
          f"quad=({s2['doc'][:24]}…, {s2['block_id']}, 0, {s2['window_id']}) "
          f"span=({s2['char_start']},{s2['char_end']}) "
          f"切片头 12 字={s2['text'][:12]!r}")
    got = fetch_d1b_rows(consumed, doc=s2["doc"], block_id=s2["block_id"],
                         sub_table=0, window_id=s2["window_id"])
    print(f"四元组取回（fetch_d1b_rows）: {len(got)} 行（防撞唯一）")
    assert len(got) == 1
    print("\n== 4) usage / prompt_tokens ==")
    print(f"恒 None（{D1B_USAGE_STATUS}——本轮未专跑，等自然流量 API 原值再补）")

    receipt = {
        "demand": 106373, "model_calls": 0,
        "entry_version": QAD7_PIPELINE_VERSION,
        "material": {"zip": zip_path.name, "outer_sha256": outer,
                     "jsonl_sha256": jsonl_sha, "sums_members": len(sums)},
        "consumed_rows": len(consumed), "validate_issues": issues,
        "file_doc_map": file_doc,
        "finance_04": {"doc": f04, "render_order": f04_quad,
                       "window0_quads": [q["quad"] for q in win0]},
        "span_backref": {"checked_windows": n_all, "per_file": span_report,
                         "baseline": "read_d1b_fulltext 原字节 UTF-8 直解保留行尾"
                                     "（107528 公共入口；read_text 归一化口径仅作"
                                     "对照披露）",
                         "spot_spans": spot,
                         "note": "107528 修复：106631 已关闭联评沿用——包内 fulltext"
                                 " 实为 CRLF，898/898 原字节基准逐字回指全过；"
                                 "历史「重建一致」结论系 read_text 读取伪影"},
        "usage_status": D1B_USAGE_STATUS}
    (Path(work).parent / "d1b_consume_106373_receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=1), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    print(f"\n回执 JSON: d1b_consume_106373_receipt.json（scratch；零模型调用、"
          f"零登记写入、零账本改动）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
