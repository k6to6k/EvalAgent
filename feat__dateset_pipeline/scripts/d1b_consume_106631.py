# -*- coding: utf-8 -*-
"""106631：D1b v0.4 原包实际消费入口定点查询（零模型调用，零登记写入）。

物料：D1b复跑_20261201/D1b复检包v3_给郑松屹_20261202.zip（外层 SHA-256
前缀 d0666a69——与 106373 附件同字节）。入口=106373 同款消费骨架
（build_d1b_consumption_rows → validate_d1b_rows → fetch_d1b_rows）。

Q1 finance_04 块 11：(11,0,0)/(11,1,0)/(11,2,0) 三窗保留性+实际渲染位置
   （渲染序=消费输出序=JSONL 文件序）；doc 末尾半角点按原值处理（对照
   fulltext 原字节切片逐字核验）。
Q2 行尾基准核对：106373 当时 fulltext 读取用 read_text(encoding="utf-8")
   （Python universal newlines：CRLF→LF 归一）。本轮基准=ZIP 原字节按
   UTF-8 解码且保留行尾（zip.read().decode，无任何转换）。在该基准下
   给出 insurance_09 [366905,367000) 与 finance_03 [2808,2809) 的实际
   回指结果（窗口 text == 原文切片 逐字比对），并附全 doc 双口径统计。
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    D1B_USAGE_STATUS, D7SourceCase, QAD7_PIPELINE_VERSION,
    build_d1b_consumption_rows, fetch_d1b_rows, read_d1b_fulltext,
    validate_d1b_rows)

ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ZIP_PATH = ROOT / "D1b复跑_20261201/D1b复检包v3_给郑松屹_20261202.zip"
OUTER_SHA_PREFIX = "d0666a69"
JSONL_SHA_PREFIX = "3bfdd3ef"
JSONL_NAME = "windows_char836_64_snap20_v04.jsonl"


def _src(doc_ids: list[str]) -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD2-0000", dataset_id="QA-D2", revision="r1",
        question="106631 D1b 消费入口定点查询（零模型调用，不入登记）？",
        gold_doc_ids=doc_ids, answer_points=["定点核对"],
        gold_spans=[{"doc_id": d, "span": "窗口"} for d in doc_ids],
        paraphrases=None, source_enum="SELF_GEN",
        source_fact="106631 定点查询（沿用 106373 v0.4 原包）",
        source_path="scripts/d1b_consume_106631.py", content_sha256="0" * 64)


def main() -> int:
    outer = hashlib.sha256(ZIP_PATH.read_bytes()).hexdigest()
    assert outer.startswith(OUTER_SHA_PREFIX), f"外层指纹不符: {outer}"
    work = Path(tempfile.mkdtemp(prefix="d1b_106631_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(ZIP_PATH) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n, d in sums.items()
               if hashlib.sha256(zf.read(n)).hexdigest() != d]
        assert not bad, bad
        # 本轮基准读取：ZIP 原字节按 UTF-8 解码且保留行尾（不做任何转换）
        raw_bytes = {n: zf.read(n) for n in zf.namelist()
                     if n.startswith("fulltext/") and n.endswith(".md")}
        rows_mat = [json.loads(x) for x in
                    zf.read(JSONL_NAME).decode("utf-8").splitlines() if x.strip()]
        zf.extractall(work)
    jsonl_sha = hashlib.sha256((work / JSONL_NAME).read_bytes()).hexdigest()
    assert jsonl_sha.startswith(JSONL_SHA_PREFIX), jsonl_sha

    by_doc: dict[str, list[dict]] = {}
    for r in rows_mat:
        by_doc.setdefault(r["doc"], []).append(r)
    file_doc: dict[str, str] = {}
    for name, blob in raw_bytes.items():
        sha = hashlib.sha256(blob).hexdigest()
        hits = [d for d, rs in by_doc.items() if rs[0]["doc_sha256"] == sha]
        assert len(hits) == 1, (name, len(hits))
        file_doc[Path(name).stem] = hits[0]
    doc_file = {d: f for f, d in file_doc.items()}

    # 实际消费入口（与 106373 同路径）
    consumed = build_d1b_consumption_rows(
        [_src(list(by_doc))], unit_revision="r2", windows_by_doc=by_doc)
    assert not validate_d1b_rows(consumed), "validate_d1b_rows 异常"

    # ===== Q1：finance_04 块 11 三窗 =====
    print("== Q1 finance_04 块 11（实际消费入口输出）==")
    print(f"入口: {QAD7_PIPELINE_VERSION} | 物料: {JSONL_NAME} sha={jsonl_sha[:16]}…")
    f04 = file_doc["finance_04"]
    f04_rows = by_doc[f04]
    b11 = [(i, r) for i, r in enumerate(f04_rows) if r["block_id"] == 11]
    print(f"doc={f04}（finance_04.md 内容指纹回指）| 全doc {len(f04_rows)} 窗；"
          f"block_id=11 窗数={len(b11)}")
    orig04 = read_d1b_fulltext(raw_bytes["fulltext/finance_04.md"])  # 公共入口（原字节保留行尾）
    for want in ((11, 0, 0), (11, 1, 0), (11, 2, 0)):
        hit = [(i, r) for i, r in b11
               if (r["block_id"], r.get("sub_table", 0), r["window_id"]) == want]
        if not hit:
            print(f"  quad {want}: 未保留（消费行中不存在）")
            continue
        i, r = hit[0]
        pos = f"渲染位置 #{i + 1}/{len(f04_rows)}（消费输出序=JSONL 文件序）"
        sl = orig04[r["char_start"]:r["char_end"]]
        eq = "逐字一致（含行尾/半角点原值）" if sl == r["text"] else "不一致"
        tail = r["text"][-8:]
        print(f"  quad {want}: 保留 | {pos} | kind={r['block_kind']} "
              f"span=({r['char_start']},{r['char_end']}) win_len={r.get('win_len')} "
              f"overlap={r.get('overlap')} boundary={r.get('boundary_tier')}")
        print(f"    原字节切片==窗口text: {eq} | 窗尾 8 字={tail!r}（半角点按原值）")
        got = fetch_d1b_rows(consumed, doc=f04, block_id=11,
                             sub_table=want[1], window_id=want[2])
        assert len(got) == 1, "fetch 防撞唯一失败"
        print(f"    fetch_d1b_rows 四元组取回: {len(got)} 行（唯一）")

    # ===== Q2：行尾基准核对 =====
    print("\n== Q2 行尾基准核对（ZIP 原字节 UTF-8 解码保留行尾）==")
    print("106373 当时读取: Path.read_text(encoding='utf-8')——Python universal "
          "newlines 将 CRLF 归一为 LF（保险窗判定受此影响）")
    print("本轮基准: zip.read().decode('utf-8')——原字节直解，行尾原样保留\n")
    for stem, a, b in (("insurance_09", 366905, 367000),
                       ("finance_03", 2808, 2809)):
        d = file_doc[stem]
        orig = read_d1b_fulltext(raw_bytes[f"fulltext/{stem}.md"])
        lf = orig.replace("\r\n", "\n")  # 106373 等价口径（LF 归一后）
        wins = [r for r in by_doc[d]
                if (r["char_start"], r["char_end"]) == (a, b)]
        sl_orig = orig[a:b]
        sl_lf = lf[a:b] if a <= len(lf) and b <= len(lf) else None
        crlf_cnt = orig.count("\r\n")
        print(f"-- {stem} [{a},{b})（doc={d[:24]}… fulltext 含 CRLF {crlf_cnt} 处）")
        print(f"   原字节基准切片 {b - a} 字: {sl_orig!r}")
        if sl_lf is not None:
            print(f"   LF 归一口径同位切片: {sl_lf!r}"
                  f"{'（与原字节相同）' if sl_lf == sl_orig else '（与原字节不同——行尾差异区）'}")
        if wins:
            w = wins[0]
            print(f"   窗口存在: quad=({d[:24]}…, {w['block_id']}, "
                  f"{w.get('sub_table', 0)}, {w['window_id']}) kind={w['block_kind']}")
            print(f"   窗口 text: {w['text']!r}")
            print(f"   回指（原字节基准）: "
                  f"{'逐字一致 PASS' if w['text'] == sl_orig else 'FAIL'}")
            print(f"   回指（LF 归一口径）: "
                  f"{'逐字一致' if sl_lf is not None and w['text'] == sl_lf else '不一致'}")
        else:
            # 无精确窗——给出该 doc 覆盖此区间的窗（供对账）
            cover = [r for r in by_doc[d]
                     if r["char_start"] <= a and r["char_end"] >= b]
            print(f"   精确区间窗: 不存在 | 覆盖窗 {len(cover)} 个: "
                  f"{[(r['char_start'], r['char_end']) for r in cover[:4]]}")
            if cover:
                w = cover[0]
                print(f"   首覆盖窗 quad=({d[:24]}…, {w['block_id']}, "
                      f"{w.get('sub_table', 0)}, {w['window_id']}) span="
                      f"({w['char_start']},{w['char_end']}) text[:40]={w['text'][:40]!r}")
                print(f"   该窗回指（原字节基准）: "
                      f"{'逐字一致' if w['text'] == orig[w['char_start']:w['char_end']] else 'FAIL'}")

    # 全 doc 双口径统计（修正 106373 行尾结论的读取伪影面）
    print("\n-- 全 doc 双口径窗口回指统计（n 窗/doc）--")
    for f in sorted(file_doc):
        d = file_doc[f]
        orig = read_d1b_fulltext(raw_bytes[f"fulltext/{f}.md"])
        lf = orig.replace("\r\n", "\n")
        raw_ok = sum(1 for r in by_doc[d] if r["text"] == orig[r["char_start"]:r["char_end"]])
        lf_ok = sum(1 for r in by_doc[d] if r["text"] == lf[r["char_start"]:r["char_end"]])
        n = len(by_doc[d])
        print(f"   {f}: n={n} 原字节基准 {raw_ok}/{n} | LF 归一 {lf_ok}/{n}"
              f" | fulltext CRLF={orig.count(chr(13) + chr(10))}")
    print("\n== usage / prompt_tokens ==")
    print(f"恒 None（{D1B_USAGE_STATUS}——沿用未专跑）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
