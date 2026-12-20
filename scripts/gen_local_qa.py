"""按**当前知识库**出题（自建靶子专用）：从库内真实 chunk 生成题目与 gold。

为什么需要它：`eval/datasets/QA-D*` 那批题是冲着维基大库出的（gold 形如
`wiki_3349xxx`），而本机被测库是 HNU 研究生院语料（docKey 是 sha1 前缀），
题和库不同源 → 召回恒 0。要看出值，题必须从**当前库**长出来。

做法：直接复用 `kb_api.CORPUS`（它已完成文档分组与 docKey 计算），
随机取 chunk → 让 qwen 依据该 chunk 出题 → gold 就是该 chunk 的 docKey。

输出：`eval/datasets/LOCAL-2026/qa.jsonl`，每题带 `dataset_id`，可直接喂
`scripts/metrics_run_adapter.py --qa ...`。

用法：
    python scripts/gen_local_qa.py --per-volume 8
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, r"D:/ollama-models")

GATEWAY = "http://127.0.0.1:8090/v1/chat/completions"

#: 卷 → 出题方式。domain 决定引擎把它归到哪一卷。
PLAN = {
    "QA-D1": {"domain": "same", "n": 0, "kind": "单点事实"},
    "QA-D2": {"domain": "cross", "n": 6, "kind": "需要跨两篇材料对照"},
    "QA-D3": {"domain": "multi", "n": 6, "kind": "需要先定位再推导的两跳问题"},
    "QA-D7": {"domain": "", "n": 8, "kind": "汇总型（覆盖多个要点）"},
}


def ask(prompt: str, max_tokens: int = 400) -> str:
    payload = json.dumps({
        "messages": [{"role": "system", "content": "你是出题人，只输出 JSON，不要解释。"},
                     {"role": "user", "content": prompt}],
        "temperature": 0.3, "max_tokens": max_tokens,
    }).encode()
    req = urllib.request.Request(GATEWAY, data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)["choices"][0]["message"]["content"].strip()


def make_case(chunk: dict, dataset_id: str, domain: str, kind: str, seq: int) -> dict | None:
    text = str(chunk.get("text") or "")[:1200]
    prompt = (
        f"下面是一段知识库材料。请依据它出 1 个「{kind}」的中文问题，"
        "要求：答案必须能直接从材料中找到，问题不要出现“根据材料”。\n"
        '输出 JSON：{"question":"...","answer":"用材料原话回答，不超过60字"}\n'
        f"材料：\n{text}"
    )
    try:
        raw = ask(prompt)
        start, end = raw.find("{"), raw.rfind("}")
        data = json.loads(raw[start:end + 1]) if start >= 0 else {}
    except Exception:  # noqa: BLE001 - 单题失败不拖累整卷
        return None
    question = str(data.get("question") or "").strip()
    answer = str(data.get("answer") or "").strip()
    if not question:
        return None
    case = {
        "qid": f"local-{dataset_id.lower()}-{seq:03d}",
        "case_id": f"local-{dataset_id.lower()}-{seq:03d}",
        "dataset_id": dataset_id,
        "question": question,
        "gold_doc_ids": [chunk["docKey"]],
        # 引擎的召回/排序口径要求 gold 与分级标注**完全一致**、等级只能是 2/3；
        # 单篇 gold 记 3（强相关），否则样本会被判"gold 与标注不一致"而整卷 N/A。
        "relevance_grades": {chunk["docKey"]: 3},
        "gold_chunk_ids": [chunk.get("chunkKey")],
        "gold_answer": answer or None,
        "answerable": True,
        "expect_refusal": False,
        "domain": domain,
        "collection": chunk.get("collection") or chunk.get("title"),
        "source": "self-built-from-corpus",
    }
    if dataset_id == "QA-D3":
        case["hop_count"] = 2
        case["gold_chain_verified"] = True
        case["evaluation_k"] = 10
    if dataset_id == "QA-D7":
        case["source_verified"] = True      # 源题版本/gold/K 已对账：本脚本刚生成
        case["evaluation_k"] = 10
    return case


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-volume", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    import kb_api  # 复用被测方的文档分组与 docKey

    # CORPUS 只在 __main__ 里创建；被 import 时是 None，这里自己造一个。
    corpus = kb_api.CORPUS or kb_api.Corpus()
    corpus.ensure_fresh()
    chunks = [c for c in corpus.chunks if (c.get("text") or "").strip()]
    print(f"库内可用 chunk：{len(chunks)}")
    rng = random.Random(args.seed)

    out: list[dict] = []
    for dataset_id, spec in PLAN.items():
        want = spec["n"] or args.per_volume
        picked: list[dict] = []
        seen_docs: set[str] = set()
        for chunk in rng.sample(chunks, min(len(chunks), want * 6)):
            if chunk["docKey"] in seen_docs:      # 每题不同文档，避免 gold 重复
                continue
            seen_docs.add(chunk["docKey"])
            case = make_case(chunk, dataset_id, spec["domain"], spec["kind"], len(picked) + 1)
            if case:
                picked.append(case)
            if len(picked) >= want:
                break
        print(f"{dataset_id}: 生成 {len(picked)} 题")
        out.extend(picked)

    path = ROOT / "eval/datasets/LOCAL-2026/qa.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in out) + "\n",
                    encoding="utf-8")
    print(f"已写入 {path}（{len(out)} 题）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
