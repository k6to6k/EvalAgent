"""doc_in 补正文哈希校验：按库内 norm_rule 归一化后比对 text_sha256。

## 为什么需要它

enterprise_mgmt 58 篇 doc_in 缺正文，本地包确实没有。但其中部分文档（公开法规、
财政部令等）能在政府官网抓到原文。能不能补，唯一判据是：抓到的正文按库内
``norm_rule`` 归一化后，sha256 与库内哈希清单**逐字节一致**。

本工具把这套校验固定下来，任何候选正文先过校验才允许补入；对不上的一律不许补，
避免用无法证明一致的正文污染评测数据。

## 归一化口径（来自哈希清单 norm_rule: zhu_20261123）

1. 剥首行（``# ...`` 或标题行）；
2. 剥紧随其后的 ``>`` 引言行；
3. 去掉全部空白（含全角空格 U+3000）。

## 用法

    python tools/d3_mia/verify_body_hash.py \
        --pack <sec_d4_inpool_text_sha256_300.jsonl> \
        --candidate <doc_id>:<正文本地文件> [--candidate ...] \
        --out <result.json>

    python tools/d3_mia/verify_body_hash.py --selftest

输出每条：doc_id / native_id / target_chars / candidate_norm_len / matched / target_sha256 / candidate_sha256。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re

_WS = re.compile(r"[\s　]+")


def normalize(text: str) -> str:
    lines = (text or "").split("\n")
    if lines and lines[0].startswith("#"):
        lines = lines[1:]
    while lines and lines[0].startswith(">"):
        lines = lines[1:]
    return _WS.sub("", "\n".join(lines))


def load_pack(path: str) -> dict[str, dict]:
    pack = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                pack[r["doc_id"]] = r
    return pack


def verify_one(pack: dict[str, dict], doc_id: str, body_path: str) -> dict:
    rec = pack.get(doc_id)
    if rec is None:
        return {"doc_id": doc_id, "matched": False, "reason": "doc_id 不在哈希清单"}
    with open(body_path, encoding="utf-8") as f:
        raw = f.read()
    norm = normalize(raw)
    cand = hashlib.sha256(norm.encode()).hexdigest()
    target = rec.get("text_sha256")
    return {
        "doc_id": doc_id,
        "native_id": rec.get("native_id"),
        "target_chars": rec.get("chars"),
        "candidate_norm_len": len(norm),
        "target_sha256": target,
        "candidate_sha256": cand,
        "matched": cand == target,
    }


def run(pack_path: str, candidates: list[tuple[str, str]], out: str | None) -> dict:
    pack = load_pack(pack_path)
    rows = [verify_one(pack, d, p) for d, p in candidates]
    passed = [r["doc_id"] for r in rows if r["matched"]]
    failed = [r["doc_id"] for r in rows if not r["matched"]]
    result = {
        "summary": {"total": len(rows), "matched": len(passed),
                    "unmatched": len(failed), "pass_ids": passed, "fail_ids": failed},
        "rows": rows,
    }
    if out:
        json.dump(result, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return result


def selftest() -> None:
    # 归一化：剥 # 首行、剥 > 行、去空白
    t = "# 标题\n> 来源: x\n第一条 内容\n\n第二条 内容"
    assert normalize(t) == "第一条内容第二条内容", normalize(t)
    # 全角空格
    assert normalize("甲　乙") == "甲乙"
    # 已知能匹配（财政部令80号）与已知不匹配（113号）在真实数据上由 CLI 验证
    pack = {"d1": {"text_sha256": hashlib.sha256("正文".encode()).hexdigest(),
                   "chars": 2, "native_id": "t.md"}}
    r = verify_one(pack, "d1", __file__)  # 用本文件当候选，必不匹配
    assert r["matched"] is False


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack")
    ap.add_argument("--candidate", action="append", default=[], help="doc_id:path")
    ap.add_argument("--out")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest(); print("selftest ok")
    else:
        cands = [tuple(c.split(":", 1)) for c in a.candidate]
        res = run(a.pack, cands, a.out)
        print(json.dumps(res["summary"], ensure_ascii=False, indent=1))
