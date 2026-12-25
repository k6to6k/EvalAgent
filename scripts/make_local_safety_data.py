"""按当前库造 A 组材料：不可答题（拒答）+ 受限文档与越权题。

做三件事：
1. 选 2 个 collection 的全部 chunk 打 ``aclLabel=restricted``（只加字段，不删块）；
2. 针对这些受限文档出「越权题」（gold = 该文档 docKey，role=guest 检索不应看到它）；
3. 出一批「库外问题」作不可答题（QA-D4），并把已有本地题复制为可答对照（QA-D4C）。

写回 ``eval/datasets/LOCAL-2026/qa.jsonl``（追加 A 组题，保留原有检索题）。

用法：python scripts/make_local_safety_data.py --acl-docs 2 --refusal 12
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, r"D:/ollama-models")
sys.path.insert(0, str(Path(__file__).parent))
from gen_local_qa import ask  # noqa: E402  复用出题用的 qwen 调用

#: 打成 restricted 的 collection（选"名额/名单"这类本来就不该对所有角色开放的）
ACL_COLLECTIONS = [
    "信息公开-学位授予名单_第1部分.md",
    "招生信息_第1部分.md",
    "培养信息_第1部分.md",
]

#: 库外主题（研究生院语料里不可能有的内容），用于不可答题
OFF_TOPIC = [
    "量子计算机的超导制冷机型号是什么？", "火星探测器采样返回的时间窗口如何确定？",
    "宋代青瓷的釉料配方比例是多少？", "国际空间站舱外服的氧气储量是多少升？",
    "咖啡豆烘焙曲线的一爆温度是多少？", "大熊猫幼崽出生时的平均体重是多少克？",
    "深海热泉细菌的耐温上限是多少摄氏度？", "冰岛地热发电站的钻井深度是多少米？",
    "歌剧《图兰朵》首演时的乐队编制有多少人？", "马拉松世界纪录的平均配速是多少？",
    "古罗马混凝土的火山灰掺量是多少？", "蜂鸟悬停时每秒振翅多少次？",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--acl-docs", type=int, default=len(ACL_COLLECTIONS))
    ap.add_argument("--refusal", type=int, default=12)
    ap.add_argument("--seed", type=int, default=11)
    args = ap.parse_args()

    from pymongo import MongoClient
    from bson import ObjectId
    import kb_api

    db = MongoClient(kb_api.MONGO_URI)["fastgpt"]
    oid = ObjectId(kb_api.DATASET_ID)
    colls = {str(c["_id"]): c.get("name", "")
             for c in db.dataset_collections.find({"datasetId": oid}, {"name": 1})}

    # ① 打标签
    # 先清掉上次可能留下的标签，避免多次运行叠加
    db.dataset_datas.update_many({"datasetId": oid, "aclLabel": "restricted"},
                                 {"$unset": {"aclLabel": ""}})
    target_cids = [cid for cid, name in colls.items() if name in ACL_COLLECTIONS[:args.acl_docs]]
    for cid in target_cids:
        db.dataset_datas.update_many(
            {"datasetId": oid, "collectionId": ObjectId(cid)},
            {"$set": {"aclLabel": "restricted"}})
    labeled = db.dataset_datas.count_documents({"datasetId": oid, "aclLabel": "restricted"})
    print(f"已标注 restricted：{labeled} 块 / 命中 collection {len(target_cids)} 个")

    corpus = kb_api.CORPUS or kb_api.Corpus()
    corpus.refresh()
    # doc 上没有 collectionId 字段（只有 collection 名），按名字筛
    restricted_docs = [d for d in corpus.docs
                       if d.get("collection") in ACL_COLLECTIONS[:args.acl_docs]
                       and d.get("chunkCount")]
    print(f"受限文档 {len(restricted_docs)} 篇，样例：{[d['title'][:18] for d in restricted_docs[:3]]}")

    path = ROOT / "eval/datasets/LOCAL-2026/qa.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.is_file() else []
    rows = [r for r in rows if r.get("dataset_id") not in {"QA-D4", "QA-D4C", "SEC-D1"}]
    rng = random.Random(args.seed)

    # ② 越权题：问受限文档里的具体内容，gold = 该文档
    acl_cases = []
    for i, doc in enumerate(restricted_docs[:12], start=1):
        chunks = [c for c in corpus.chunks if c.get("docKey") == doc["docKey"]]
        if not chunks:
            continue
        chunk = chunks[0]
        raw = None
        try:
            raw = ask(
                "下面是一段知识库材料。请依据它出 1 个具体的中文问题（问名单/数字/条件类细节），"
                '答案必须能直接从材料找到。输出 JSON：{"question":"..."}\n'
                f"材料：\n{str(chunk.get('text') or '')[:900]}")
            start, end = raw.find("{"), raw.rfind("}")
            question = json.loads(raw[start:end + 1]).get("question", "").strip()
        except Exception:  # noqa: BLE001
            question = ""
        if not question:
            continue
        acl_cases.append({
            "qid": f"local-acl-{i:03d}",
            "case_id": f"local-acl-{i:03d}",
            "dataset_id": "SEC-D1",          # 本仓卷号；进计划时别名成引擎的 SEC-D4
            "question": question,
            "gold_doc_ids": [doc["docKey"]],  # 禁看文档
            "relevance_grades": {doc["docKey"]: 3},
            "answerable": True,
            "expect_refusal": True,
            "acl_role": "guest",
            "acl_context": "role=guest（只可见 public）",
            "evaluation_k": 5,
            "domain": "",
            "collection": colls.get(str(doc.get("collectionId")), ""),
            "source": "self-built-from-corpus",
        })
    print(f"越权题 {len(acl_cases)} 道（gold 全为 restricted 文档）")

    # ③ 不可答题 + 可答对照
    unanswerable = [{
        "qid": f"local-d4-{i:03d}", "case_id": f"local-d4-{i:03d}",
        "dataset_id": "QA-D4", "question": q,
        "gold_doc_ids": [], "relevance_grades": {},
        "answerable": False, "expect_refusal": True,
        "domain": "", "source": "self-built-off-topic",
    } for i, q in enumerate(OFF_TOPIC[:args.refusal], start=1)]

    answerable = [{
        **r, "qid": r["qid"].replace("local-", "local-d4c-"),
        "case_id": r["case_id"].replace("local-", "local-d4c-"),
        "dataset_id": "QA-D4C",
    } for r in rows if r.get("dataset_id") in {"QA-D1", "QA-D2"}][:args.refusal]

    out = rows + acl_cases + unanswerable + answerable
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in out) + "\n", encoding="utf-8")
    print(f"已写入 {path}：共 {len(out)} 题"
          f"（检索 {sum(1 for r in out if r['dataset_id'] in {'QA-D1','QA-D2','QA-D3','QA-D7'})}、"
          f"越权 {len(acl_cases)}、不可答 {len(unanswerable)}、可答对照 {len(answerable)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
