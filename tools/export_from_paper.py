"""从 D:\\论文 的原始实验目录导出独立的知识库到 D:\\OpenKB\\kb。

只读原目录，不修改任何源文件；只做字段归一化、gold 段落解析与向量搬运。
运行方式（需要 numpy，用论文自带的 venv 即可）：

    D:\\论文\\实验一\\.venv\\Scripts\\python.exe D:\\OpenKB\\tools\\export_from_paper.py

导出结果（每个库一个目录）：

    kb/<name>/meta.json   库元信息（语言、规模、嵌入模型、来源）
    kb/<name>/docs.jsonl  原始文档（doc_id, title, text）
    kb/<name>/chunks.jsonl 检索单位（chunk_id, doc_id, title, text, pos）
    kb/<name>/vectors.npy 预计算向量 (n_chunks, 768) float32，与 chunks.jsonl 同序
    kb/<name>/qa.jsonl    评测题（qid, question, type, reference_answer, gold_chunk_ids, answerable）
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np

PAPER = Path(r"D:\论文")
OUT = Path(r"D:\OpenKB\kb")

E1 = PAPER / "实验一"
E2 = PAPER / "实验二"
E3 = PAPER / "实验三"


# ---------------------------------------------------------------- helpers
def read_jsonl(p: Path) -> list[dict]:
    with p.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(p: Path, rows: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_meta(dirname: str, **kw) -> None:
    d = OUT / dirname
    d.mkdir(parents=True, exist_ok=True)
    with (d / "meta.json").open("w", encoding="utf-8") as f:
        json.dump(kw, f, ensure_ascii=False, indent=2)


def resolve_gold_by_anchor(qa: dict, chunks: list[dict]) -> list[str]:
    """锚点串落在哪些块里 → gold chunk（原文 run_rag.py 的口径，确定性）。"""
    hits: list[str] = []
    for a in qa.get("anchors") or []:
        if not a:
            continue
        for c in chunks:
            if a in c["text"] and c["chunk_id"] not in hits:
                hits.append(c["chunk_id"])
    return hits


def resolve_gold_by_title(titles: list[str], chunks: list[dict]) -> list[str]:
    want = set(titles or [])
    return [c["chunk_id"] for c in chunks if c.get("title") in want]


def check_vectors(name: str, vecs: np.ndarray, n_chunks: int) -> dict:
    norms = np.linalg.norm(vecs, axis=1)
    return {
        "shape": list(vecs.shape),
        "dim": int(vecs.shape[1]),
        "aligned": bool(vecs.shape[0] == n_chunks),
        "l2_normalized": bool(np.allclose(norms, 1.0, atol=1e-3)),
        "norm_min": round(float(norms.min()), 4),
        "norm_max": round(float(norms.max()), 4),
    }


# ---------------------------------------------------------------- E1: 人民网 / MDN
def export_people_daily(kb: str, name: str, lang: str, title: str, origin: str) -> dict:
    corpus = json.loads((E1 / f"data/raw/corpus_kb{kb}.json").read_text(encoding="utf-8"))
    docs = [
        {"doc_id": d["doc_id"], "title": d["title"], "text": d["text"], "url": d.get("url", "")}
        for d in corpus["docs"]
    ]
    raw_chunks = read_jsonl(E1 / f"data/kb/chunks_kb{kb}.jsonl")
    chunks = [
        {
            "chunk_id": c["chunk_id"],
            "doc_id": c["doc_id"],
            "title": c.get("doc_title", ""),
            "text": c["text"],
            "pos": int(c.get("pos_in_doc", 0)),
        }
        for c in raw_chunks
    ]
    z = np.load(E1 / f"data/kb/index_kb{kb}.npz", allow_pickle=True)
    vecs = np.asarray(z["vectors"], dtype=np.float32)
    ids = list(z["ids"])
    assert ids == [c["chunk_id"] for c in chunks], f"{name}: 向量顺序与 chunks 不一致"

    qa_rows = read_jsonl(E1 / f"data/qa/qa_kb{kb}.jsonl")
    qa = []
    for q in qa_rows:
        gold = resolve_gold_by_anchor(q, chunks)
        qa.append({
            "qid": q["qid"],
            "question": q["question"],
            "type": q.get("type", ""),
            "reference_answer": q.get("reference_answer", ""),
            "key_facts": q.get("key_facts") or [],
            "anchors": q.get("anchors") or [],
            "gold_chunk_ids": gold,
            "answerable": q.get("type") != "unanswerable",
            "notes": q.get("notes", ""),
        })

    d = OUT / name
    write_jsonl(d / "docs.jsonl", docs)
    write_jsonl(d / "chunks.jsonl", chunks)
    write_jsonl(d / "qa.jsonl", qa)
    np.save(d / "vectors.npy", vecs)
    vinfo = check_vectors(name, vecs, len(chunks))
    write_meta(
        name,
        name=name,
        title=title,
        lang=lang,
        embed_model="BAAI/bge-base-zh-v1.5",
        embed_model_local="models/bge-base-zh-v1.5",
        embedding_dim=vinfo["dim"],
        n_docs=len(docs),
        n_chunks=len(chunks),
        n_qa=len(qa),
        n_answerable=sum(1 for q in qa if q["answerable"]),
        chunk_size=300,
        chunk_overlap=50,
        top_k_default=4,
        gold_rule="anchor substring match over chunks（与原文 run_rag.py 一致）",
        vectors=vinfo,
        origin=origin,
        source_paths=[
            f"实验一/data/raw/corpus_kb{kb}.json",
            f"实验一/data/kb/chunks_kb{kb}.jsonl",
            f"实验一/data/kb/index_kb{kb}.npz",
            f"实验一/data/qa/qa_kb{kb}.jsonl",
        ],
    )
    return {"name": name, "docs": len(docs), "chunks": len(chunks), "qa": len(qa),
            "gold_empty": sum(1 for q in qa if not q["gold_chunk_ids"]), "vectors": vinfo}


# ---------------------------------------------------------------- E2: 双文体孪生库
def export_twin(kb: str, name: str, title: str, origin: str) -> dict:
    raw_docs = read_jsonl(E2 / f"data/kb/kb_{kb.lower()}_docs.jsonl")
    docs = [{"doc_id": d["doc_id"], "title": d["title"], "text": d["text"],
             "style": d.get("style", ""), "fact_ids": d.get("fact_ids", [])} for d in raw_docs]
    raw_chunks = read_jsonl(E2 / f"data/kb/chunks_kb{kb}.jsonl")
    chunks = [
        {"chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "title": c.get("title", ""),
         "text": c["text"], "pos": int(c.get("chunk_index", 0))}
        for c in raw_chunks
    ]
    z = np.load(E2 / f"data/kb/index_kb{kb}.npz", allow_pickle=True)
    vecs = np.asarray(z["vectors"], dtype=np.float32)
    assert vecs.shape[0] == len(chunks), f"{name}: 向量数 {vecs.shape[0]} != 块数 {len(chunks)}"

    qa_rows = read_jsonl(E2 / "data/qa/eligible_questions.jsonl")
    qa = []
    missing_titles = 0
    for q in qa_rows:
        gold = resolve_gold_by_title(q.get("gold_titles"), chunks)
        if len(gold) < len(q.get("gold_titles") or []):
            missing_titles += 1
        qa.append({
            "qid": q["qid"],
            "question": q["question"],
            "type": q.get("type", ""),
            "level": q.get("level", ""),
            "reference_answer": q.get("answer", ""),
            "gold_titles": q.get("gold_titles") or [],
            "gold_chunk_ids": gold,
            "answerable": True,
        })

    d = OUT / name
    write_jsonl(d / "docs.jsonl", docs)
    write_jsonl(d / "chunks.jsonl", chunks)
    write_jsonl(d / "qa.jsonl", qa)
    np.save(d / "vectors.npy", vecs)
    vinfo = check_vectors(name, vecs, len(chunks))
    write_meta(
        name,
        name=name,
        title=title,
        lang="en",
        embed_model="BAAI/bge-base-en-v1.5",
        embed_model_local="models/bge-base-en-v1.5",
        embedding_dim=vinfo["dim"],
        n_docs=len(docs),
        n_chunks=len(chunks),
        n_qa=len(qa),
        n_answerable=len(qa),
        chunk_size=300,
        chunk_overlap=50,
        top_k_default=4,
        gold_rule="gold_titles → 该标题文档的全部块（与原文一致）",
        vectors=vinfo,
        origin=origin,
        qa_titles_missing=missing_titles,
        source_paths=[
            f"实验二/data/kb/kb_{kb.lower()}_docs.jsonl",
            f"实验二/data/kb/chunks_kb{kb}.jsonl",
            f"实验二/data/kb/index_kb{kb}.npz",
            "实验二/data/qa/eligible_questions.jsonl",
        ],
    )
    return {"name": name, "docs": len(docs), "chunks": len(chunks), "qa": len(qa),
            "gold_empty": sum(1 for q in qa if not q["gold_chunk_ids"]),
            "titles_missing": missing_titles, "vectors": vinfo}


# ---------------------------------------------------------------- E3: 目标 + 干扰段落
def export_distractor(kb: str, name: str, title: str, origin: str) -> dict:
    raw_docs = read_jsonl(E3 / f"data/kb/kb_{kb.lower()}_docs.jsonl")
    docs = [{"doc_id": d["doc_id"], "title": d["title"], "text": d["text"],
             "source": d.get("source", ""), "style": d.get("style", "")} for d in raw_docs]
    raw_chunks = read_jsonl(E3 / f"data/kb/chunks_kb{kb}.jsonl")
    chunks = [
        {"chunk_id": c["chunk_id"], "doc_id": c["doc_id"], "title": c.get("title", ""),
         "text": c["text"], "pos": int(c.get("chunk_index", 0)), "source": c.get("source", "")}
        for c in raw_chunks
    ]
    z = np.load(E3 / f"data/kb/index_kb{kb}.npz", allow_pickle=True)
    vecs = np.asarray(z["vectors"], dtype=np.float32)
    assert vecs.shape[0] == len(chunks), f"{name}: 向量数 {vecs.shape[0]} != 块数 {len(chunks)}"

    qa_rows = read_jsonl(E2 / "data/qa/eligible_questions.jsonl")
    qa = []
    for q in qa_rows:
        gold = resolve_gold_by_title(q.get("gold_titles"), chunks)
        qa.append({
            "qid": q["qid"],
            "question": q["question"],
            "type": q.get("type", ""),
            "level": q.get("level", ""),
            "reference_answer": q.get("answer", ""),
            "gold_titles": q.get("gold_titles") or [],
            "gold_chunk_ids": gold,
            "answerable": True,
        })

    d = OUT / name
    write_jsonl(d / "docs.jsonl", docs)
    write_jsonl(d / "chunks.jsonl", chunks)
    write_jsonl(d / "qa.jsonl", qa)
    np.save(d / "vectors.npy", vecs)
    vinfo = check_vectors(name, vecs, len(chunks))
    n_target = sum(1 for c in chunks if c.get("source") == "target")
    write_meta(
        name,
        name=name,
        title=title,
        lang="en",
        embed_model="BAAI/bge-base-en-v1.5",
        embed_model_local="models/bge-base-en-v1.5",
        embedding_dim=vinfo["dim"],
        n_docs=len(docs),
        n_chunks=len(chunks),
        n_target_chunks=n_target,
        n_distractor_chunks=len(chunks) - n_target,
        n_qa=len(qa),
        n_answerable=len(qa),
        chunk_size=300,
        chunk_overlap=50,
        top_k_default=4,
        gold_rule="gold_titles → 该标题文档的全部块（与原文一致）",
        vectors=vinfo,
        origin=origin,
        source_paths=[
            f"实验三/data/kb/kb_{kb.lower()}_docs.jsonl",
            f"实验三/data/kb/chunks_kb{kb}.jsonl",
            f"实验三/data/kb/index_kb{kb}.npz",
            "实验二/data/qa/eligible_questions.jsonl",
        ],
    )
    return {"name": name, "docs": len(docs), "chunks": len(chunks), "qa": len(qa),
            "target_chunks": n_target, "gold_empty": sum(1 for q in qa if not q["gold_chunk_ids"]),
            "vectors": vinfo}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    summary = []
    summary.append(export_people_daily("A", "people_daily", "zh",
                                       "人民网文化频道（中文，真实异构知识库 A）",
                                       "论文实验一 kbA"))
    summary.append(export_people_daily("B", "mdn", "zh",
                                       "MDN Web Docs 中文文档（zh-CN，真实异构知识库 B）",
                                       "论文实验一 kbB"))
    summary.append(export_twin("A", "facts_narrative",
                               "HotpotQA 共同事实 · 叙述体（英文）", "论文实验二 kbA"))
    summary.append(export_twin("B", "facts_spec",
                               "HotpotQA 共同事实 · 规范说明体（英文）", "论文实验二 kbB"))
    summary.append(export_distractor("A", "facts_narrative_distractor",
                                     "叙述体 + 659 篇干扰文档（英文）", "论文实验三 kbA cond1"))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
