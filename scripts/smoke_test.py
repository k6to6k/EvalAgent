"""自检：不用起服务，直接把整条链路跑一遍。

1. 所有知识库都能加载，块/向量/题数自洽（缺向量会现场编码）
2. 从库内取 3 个块，用随包的 bge 重新编码，与库内向量比对（应 ≈1.000）
3. dense 与 bm25 各检索一条，能拿到命中
4. 抽取式答案能产出文本

    python scripts/smoke_test.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import generate, kbstore  # noqa: E402


def main() -> int:
    print(f"OpenKB 自检 · {ROOT}")
    names = kbstore.list_kbs()
    print(f"知识库：{names}\n")
    assert names, "kb/ 下没有可用知识库"
    ok = True

    for name in names:
        kb = kbstore.get_kb(name)
        s = kb.summary()
        print(f"[{name}] docs={s['n_docs']} chunks={s['n_chunks']} qa={s['n_qa']} "
              f"dim={s['embedding_dim']} lang={s['lang']}")
        try:
            kb.ensure_vectors()  # 没有预计算向量就现场编码（落盘，下次直接读）
        except Exception as exc:  # noqa: BLE001
            print(f"  ! 向量不可用，只能 bm25：{exc}")
            ok = False
            continue
        assert kb.vectors is not None and kb.vectors.shape[0] == len(kb.chunks)
        # 抽样 3 个块重编码，验证"随包模型 + 库内向量"口径一致
        idx = [0, len(kb.chunks) // 2, len(kb.chunks) - 1]
        sims = []
        for i in idx:
            v = kb.vectors[i]
            fresh = kbstore.encode_texts(kb, [kb.chunks[i]["text"]])[0]
            sims.append(float(np.dot(v, fresh)))
        print("  向量复算余弦：" + ", ".join(f"{x:.6f}" for x in sims))
        if min(sims) < 0.99:
            print("  ! 库内向量与当前模型不一致，评测前请重建向量")
            ok = False

        if not kb.qa:
            print("  （无 qa.jsonl，跳过样例题；该库仍可被探针 query/retrieve）\n")
            continue
        qa = kb.qa[0]
        dense = kbstore.search(kb, qa["question"], "dense", 4)
        lex = kbstore.search(kb, qa["question"], "bm25", 4)
        gold = set(qa.get("gold_chunk_ids") or [])
        print(f"  样例题 {qa['qid']} | gold={len(gold)} | "
              f"dense 命中={bool(gold & {h['chunk_id'] for h in dense})} "
              f"bm25 命中={bool(gold & {h['chunk_id'] for h in lex})}")
        out = generate.extract(kb, qa["question"], dense)
        print(f"  抽取式答案：{out['answer'][:90]}{'…' if len(out['answer']) > 90 else ''}\n")

    print("自检通过" if ok else "自检有告警，见上面的 ! 行")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
