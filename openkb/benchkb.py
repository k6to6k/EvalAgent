"""把公共基线集的语料建成一个**独立知识库**（`kb/<name>/`）。

公共基线集的三件套是"语料 + 题目 + qrels"一起发行；要测某个系统，先让它把同一份语料
索引一遍。这个模块负责 OpenKB 这一侧：读 `corpus.jsonl`，校验 manifest 里的语料指纹，
再用标准的 `build_kb` 落成 `kb/<name>/`，并在 `meta.json` 里记下基线包名与指纹，
方便事后核对"这个库到底索引的是哪一版语料"。

    python scripts/bench_build_kb.py --bench benchmarks/pub-zh-wiki-v1 --name pub_zh_v1

注意：库名只能 ASCII（要过 HTTP 头），标题用 `--title` 指定。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import buildkb, config

_CORPUS = "corpus.jsonl"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_corpus(bench_dir: str | Path) -> tuple[dict, list[dict]]:
    """读 manifest + corpus；返回 (manifest, docs)。指纹不符直接拒绝。"""
    root = Path(bench_dir)
    manifest_path = root / "manifest.json"
    corpus_path = root / _CORPUS
    if not manifest_path.is_file() or not corpus_path.is_file():
        raise FileNotFoundError(f"{root} 不是基线包（缺 manifest.json 或 corpus.jsonl）")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = str((manifest.get("sha256") or {}).get(_CORPUS) or "")
    actual = _sha256(corpus_path)
    if expected and expected != actual:
        raise ValueError(f"corpus.jsonl 指纹不符：manifest {expected[:12]}… / 实际 {actual[:12]}…")

    docs: list[dict] = []
    seen: set[str] = set()
    with corpus_path.open("r", encoding="utf-8") as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"corpus.jsonl 第 {i} 行不是合法 JSON") from exc
            doc_id = str(row.get("doc_id") or "").strip()
            text = str(row.get("text") or "")
            if not doc_id or not text.strip():
                raise ValueError(f"corpus.jsonl 第 {i} 行缺 doc_id 或正文为空")
            if doc_id in seen:
                raise ValueError(f"corpus.jsonl 有重复 doc_id：{doc_id}")
            seen.add(doc_id)
            docs.append({"doc_id": doc_id, "title": str(row.get("title") or ""), "text": text})
    if not docs:
        raise ValueError("corpus.jsonl 为空")
    return manifest, docs


def build_from_benchmark(bench_dir: str | Path, name: str, *, overwrite: bool = False,
                         encode: bool = True, title: str = "") -> dict:
    """从基线包建 `kb/<name>/`；返回规模摘要。"""
    manifest, docs = read_corpus(bench_dir)
    if overwrite:
        # 覆盖重建时先清掉旧向量/旧题集：否则 build_kb 会读到与新区块不齐的 vectors.npy
        root = Path(config.KB_DIR) / name
        for stale in ("vectors.npy", "qa.jsonl"):
            (root / stale).unlink(missing_ok=True)
    kb = buildkb.build_kb(
        name,
        docs,
        title=title or str(manifest.get("title") or name),
        lang=str(manifest.get("language") or ""),
        encode=encode,
        overwrite=overwrite,
    )
    meta_path = kb.root / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["benchmark"] = {
        "name": manifest.get("name", ""),
        "version": manifest.get("version", ""),
        "corpus_sha256": str((manifest.get("sha256") or {}).get(_CORPUS) or ""),
        "built_by": "bench_build_kb",
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "name": name,
        "root": str(kb.root),
        "n_docs": len(docs),
        "n_chunks": len(kb.chunks),
        "vectors": kb.vectors is not None,
        "benchmark": meta["benchmark"],
    }
