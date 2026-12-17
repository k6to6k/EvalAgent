"""从文档生成知识库：把一个装 .txt/.md 的文件夹，变成 `kb/<name>/`。

这是"不懂技术也能用"的那一步。产出的库与既有库结构一致，探针、`/search`、
`openkb_eval` 全部直接可用。

    python scripts/build_kb.py --name 我的库 --from 资料/

生成后：
    docs.jsonl    每份文件一条
    chunks.jsonl  按句切块（带 pos，供引用区间回填）
    vectors.npy   向量（--no-embed 可跳过，首次检索时再补）
    meta.json     规模、语种、模型
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from . import changelog, config, kbstore

TEXT_SUFFIXES = (".txt", ".md", ".markdown", ".text")
# 库名要用在 HTTP 头的 X-OpenKB-KB 里，而 HTTP 头只能放 ASCII —— 所以名字限英文数字。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_docs_from_folder(folder: Path, *, suffixes: tuple[str, ...] = TEXT_SUFFIXES) -> list[dict]:
    """一个文件 = 一篇文档。文件名当 doc_id，首个 `#` 标题或首行当前 60 字当标题。"""
    docs: list[dict] = []
    files = sorted(p for p in folder.rglob("*") if p.suffix.lower() in suffixes and p.is_file())
    for path in files:
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            continue
        rel = path.relative_to(folder).with_suffix("")
        title = ""
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            title = line.lstrip("#").strip()[:60]
            break
        docs.append({
            "doc_id": str(rel).replace("\\", "-").replace("/", "-"),
            "title": title,
            "text": text,
            "source_path": str(path),
        })
    return docs


def build_kb(
    name: str,
    docs: list[dict],
    *,
    title: str = "",
    lang: str = "",
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    encode: bool = True,
    overwrite: bool = False,
) -> kbstore.KB:
    """把文档写成标准知识库目录并返回 KB（已编码时可直接检索）。

    `encode=False` 只写文本，第一次检索时才编码并落盘——适合先把库建起来、
    想先看切块效果再决定要不要花时间算向量。
    """
    name = str(name or "").strip()
    if not name or not _NAME_RE.match(name):
        raise ValueError(
            f"知识库名只能用字母、数字、下划线、连字符（收到 {name!r}）。\n"
            f"原因：库名要通过 HTTP 请求头 X-OpenKB-KB 传递，而 HTTP 头只能放 ASCII。\n"
            f"中文名字请用 --title 指定，例如：--name my_kb --title \"我的知识库\"")
    if not docs:
        raise ValueError("没有任何文档可导入（检查文件夹里有没有 .txt / .md）")

    root = config.KB_DIR / name
    if root.exists() and not overwrite:
        raise FileExistsError(f"知识库已存在：{root}（要覆盖请加 --rebuild）")
    root.mkdir(parents=True, exist_ok=True)

    lang = lang or kbstore.guess_lang("".join(str(d.get("text") or "")[:500] for d in docs[:10]))
    size = int(chunk_size or kbstore.DEFAULT_CHUNK_SIZE.get(lang, 300))
    overlap = int(kbstore.DEFAULT_CHUNK_OVERLAP if chunk_overlap is None else chunk_overlap)

    clean_docs: list[dict] = []
    for i, d in enumerate(docs):
        text = str(d.get("text") or "")
        if not text.strip():
            continue
        clean_docs.append({
            "doc_id": str(d.get("doc_id") or f"doc{i:03d}"),
            "title": str(d.get("title") or ""),
            "text": text,
            **({"source_path": d["source_path"]} if d.get("source_path") else {}),
        })

    chunks: list[dict] = []
    for d in clean_docs:
        for i, (text, pos) in enumerate(kbstore.split_document(d["text"], size, overlap)):
            chunks.append({
                "chunk_id": f"{d['doc_id']}_c{i:03d}",
                "doc_id": d["doc_id"],
                "title": d["title"],
                "text": text,
                "pos": pos,
            })

    meta: dict = {
        "name": name,
        "title": title or name,
        "lang": lang,
        "embed_model_local": kbstore.default_model_path(lang),
        "embedding_dim": 0,
        "n_docs": len(clean_docs),
        "n_chunks": len(chunks),
        "n_qa": 0,
        "chunk_size": size,
        "chunk_overlap": overlap,
        "origin": "build_kb",
        "created_at": _now(),
    }

    kbstore.write_jsonl(root / "docs.jsonl", clean_docs)
    kbstore.write_jsonl(root / "chunks.jsonl", chunks)
    kbstore.write_json(root / "meta.json", meta)
    changelog.append(name, "build", actor="build_kb", scope="corpus",
                     detail=f"从文档重建知识库 {name}",
                     after={"n_docs": len(clean_docs), "n_chunks": len(chunks),
                            "chunk_size": size, "chunk_overlap": overlap})
    kbstore.forget(name)

    kb = kbstore.KB(name, root)
    if encode:
        kb.ensure_vectors()  # 内部会回写 meta 的 embedding_dim / vectors 字段
    return kb
