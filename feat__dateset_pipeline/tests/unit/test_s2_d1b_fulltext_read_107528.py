# -*- coding: utf-8 -*-
"""107528：D1b 全文读取公共入口回归（零模型调用）。

背景：106373 消费脚本用 Path.read_text（universal newlines 把包内 CRLF
归一为 LF）致 insurance 窗跨度回指伪差（106631 以 ZIP 原字节基准证实
包内实为 CRLF、898/898 全过）。107528 把读取收敛到公共入口
read_d1b_fulltext / read_d1b_fulltext_path——本测试锁住：
  1. 原字节直解保留 CRLF（read_text 会归一——反例对照）；
  2. 路径包装与 bytes 入口等价；
  3. 非 UTF-8 字节拒绝（不替换解码、不静默归一）；
  4. 真实物料端到端：v0.4 原包 fulltext 经公共入口读出后，窗口 text 与
     [char_start:char_end] 切片逐字一致（不在本机则 skip）。
"""
from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad7 import (
    D7DerivationError, read_d1b_fulltext, read_d1b_fulltext_path)

HOME = Path.home()
ZIP_PATH = HOME / ("maifast/files/projects/PRJ-20261015104315/D1b复跑_20261201/"
                   "D1b复检包v3_给郑松屹_20261202.zip")
JSONL_NAME = "windows_char836_64_snap20_v04.jsonl"


def test_crlf_preserved_vs_readtext_artifact():
    blob = "第一行。\r\n第二行（CRLF 原样保留）。\r\n".encode("utf-8")
    got = read_d1b_fulltext(blob)
    assert "\r\n" in got and got.count("\r\n") == 2
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as f:
        f.write(blob)
        name = f.name
    p = Path(name)
    try:
        assert read_d1b_fulltext_path(p) == got            # 路径包装等价
        assert p.read_text(encoding="utf-8") != got        # read_text 归一化——反例对照
        assert p.read_text(encoding="utf-8").count("\r\n") == 0
    finally:
        p.unlink(missing_ok=True)


def test_non_utf8_rejected_no_silent_normalization():
    with pytest.raises(D7DerivationError):
        read_d1b_fulltext(b"\xff\xfe\x00bad", source="<fixture>")
    with pytest.raises(D7DerivationError):
        read_d1b_fulltext("中文ok".encode("gbk"), source="<gbk>")


def test_v04_material_end_to_end_backref():
    if not ZIP_PATH.exists():
        pytest.skip("D1b v0.4 原包不在本机")
    import hashlib
    with zipfile.ZipFile(ZIP_PATH) as zf:
        fulltext = {Path(n).stem: read_d1b_fulltext(zf.read(n))
                    for n in zf.namelist()
                    if n.startswith("fulltext/") and n.endswith(".md")}
        rows = [json.loads(x) for x in
                zf.read(JSONL_NAME).decode("utf-8").splitlines() if x.strip()]
    by_doc: dict[str, list[dict]] = {}
    for r in rows:
        by_doc.setdefault(r["doc"], []).append(r)
    stem_doc = {}
    for stem, text in fulltext.items():
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        hits = [d for d, rs in by_doc.items() if rs[0]["doc_sha256"] == sha]
        assert len(hits) == 1, stem
        stem_doc[stem] = hits[0]
    n = ok = 0
    for stem, d in stem_doc.items():
        t = fulltext[stem]
        for r in by_doc[d]:
            n += 1
            ok += (t[r["char_start"]:r["char_end"]] == r["text"])
    assert n == 898 and ok == 898, (n, ok)
