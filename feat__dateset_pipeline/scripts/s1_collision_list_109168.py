# -*- coding: utf-8 -*-
"""109168：187 条同 doc_id 不同文本——给 S1 的对账清单（零模型调用）。

口径：S1 包内 doc 与旧语料（v2_input_97777 + batch_input_96257）同 doc_id
但全文 sha 不同（新版本/重排版交付）。S2 侧处置=隔离不替换（旧语料保持
权威， mining/出题不受影响）；对账责任在 S1——需逐条确认哪版为现行权威
（或分配新 doc_id）。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = CWD / "customer-private"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
OUT = CWD / "S1对账清单_同ID不同文本187条_109168.json"


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def main() -> int:
    old: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for r in jl(cf):
            old.setdefault(r["doc_id"], "")
            old[r["doc_id"]] += r.get("text") or ""
    old_shas = {sha(t) for t in old.values()}

    assert hashlib.sha256(S1_ZIP.read_bytes()).hexdigest() == S1_ZIP_SHA
    per_doc: dict[str, dict] = {}
    batch_instances = 0
    with zipfile.ZipFile(S1_ZIP) as zf:
        batches = sorted({n.split("/")[1] for n in zf.namelist()
                          if n.startswith("corpus_pool/B-")})
        for b in batches:
            by_doc: dict[str, list[dict]] = {}
            for c in [json.loads(x) for x in
                      zf.read(f"corpus_pool/{b}/corpus.jsonl").decode("utf-8")
                      .splitlines() if x.strip()]:
                by_doc.setdefault(c["doc_id"], []).append(c)
            for did, cs in by_doc.items():
                cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
                text = "".join(c.get("text") or "" for c in cs)
                if sha(text) in old_shas:
                    continue
                if b == "B-2026-11-25":
                    continue  # 保险重标（12-07 版为准），非版本冲突
                if did not in old:
                    continue
                batch_instances += 1  # 批级实例（108836 口径 187）
                if did in per_doc:
                    if sha(text) != per_doc[did]["s1_text_sha256"]:
                        per_doc[did]["multiple_new_texts"] = True
                    per_doc[did]["batches"].append(b)
                    continue
                prov = cs[0].get("provenance") or {}
                per_doc[did] = {
                    "doc_id": did, "batches": [b],
                    "native_id": prov.get("native_id"),
                    "license": prov.get("license"),
                    "old_text_sha256": sha(old[did]),
                    "s1_text_sha256": sha(text),
                    "old_chars": len(old[did]), "s1_chars": len(text),
                    "s1_chunks": len(cs),
                    "s1_text_sha256_field": cs[0].get("text_sha256"),
                    "s2_disposition": "隔离未替换（旧语料保持权威；不入 mining）",
                }
    entries = sorted(per_doc.values(), key=lambda e: (e["batches"][0], e["doc_id"]))
    print(f"版本冲突：批级实例 {batch_instances}（108836 口径 187）| 去重后唯一 doc_id "
          f"{len(entries)}")
    from collections import Counter
    by_batch = Counter(e["batches"][0] for e in entries)
    print("首现批次分布:", dict(by_batch))
    OUT.write_text(json.dumps({
        "schema_version": "s1-id-collision-ledger/1", "demand": 109168,
        "purpose": "同 doc_id 不同文本对账——S1 逐条确认现行权威版本或分配新 doc_id；"
                   "S2 侧已隔离（不替换旧语料、不入出题语料）",
        "old_corpus_basis": "customer-private/gen_run/v2_input_97777 + batch_input_96257",
        "s1_package_sha256": S1_ZIP_SHA,
        "batch_level_instances": batch_instances,
        "unique_doc_ids": len(entries),
        "note": "批级实例=各批次内出现次数（12-02/12-03 重交付 11-28/11-29 同文）；"
                "对账按唯一 doc_id 逐条处理，batches 字段列全部出现批次",
        "by_first_batch": dict(by_batch),
        "entries": entries,
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("落盘:", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
