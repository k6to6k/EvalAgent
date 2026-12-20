"""Serve a deterministic FastGPT-compatible snapshot of the local KB.

The dataset is filtered in memory from the real FastGPT bridge reader. Its
document count and corpus version change per stage; no FastGPT database row is
modified and the original :8091 service remains untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import defaultdict
from http.server import ThreadingHTTPServer
from pathlib import Path

DEFAULT_QA = "eval/datasets/LOCAL-2026/qa.jsonl"


def _gold_doc_ids(path: Path) -> set[str]:
    gold: set[str] = set()
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row, dict):
                gold.update(
                    str(item) for item in row.get("gold_doc_ids", []) if item
                )
    return gold


def _select_keys(docs: list[dict], gold: set[str], doc_count: int) -> list[str]:
    by_key: dict[str, list[dict]] = defaultdict(list)
    for doc in docs:
        if doc.get("collection") == "__eval_inject__":
            continue
        by_key[str(doc["docKey"])].append(doc)
    selected: list[str] = []
    count = 0
    for key in sorted(by_key, key=lambda item: (item not in gold, item)):
        if count >= doc_count:
            break
        selected.append(key)
        count += len(by_key[key])
    if count != doc_count:
        raise SystemExit(
            f"cannot select exactly {doc_count} document entries; got {count}"
        )
    return selected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kb-api-dir", default=r"D:\ollama-models")
    parser.add_argument("--qa", default=DEFAULT_QA)
    parser.add_argument("--port", type=int, default=8111)
    parser.add_argument("--doc-count", type=int, required=True)
    parser.add_argument("--label", default="sim")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(args.kb_api_dir).resolve()))
    import kb_api  # type: ignore[import-not-found]

    corpus = kb_api.Corpus()
    original_docs = len(corpus.docs)
    original_chunks = len(corpus.chunks)
    selected = _select_keys(corpus.docs, _gold_doc_ids(Path(args.qa)), args.doc_count)
    keys = set(selected)
    docs = [
        doc for doc in corpus.docs
        if doc.get("collection") != "__eval_inject__" and doc["docKey"] in keys
    ]
    chunks = [
        chunk for chunk in corpus.chunks
        if chunk.get("collectionName") != "__eval_inject__"
        and chunk["docKey"] in keys
    ]
    digest = hashlib.sha256()
    for key in sorted(chunk["chunkKey"] for chunk in chunks):
        digest.update(key.encode("utf-8"))
    corpus.docs = docs
    corpus.chunks = chunks
    corpus.by_key = {chunk["chunkKey"]: chunk for chunk in chunks}
    corpus.doc_by_key = {doc["docKey"]: doc for doc in docs}
    corpus.version = digest.hexdigest()[:16]
    corpus.loaded_at = time.time()
    kb_api.CORPUS = corpus
    kb_api.INDEX_TTL = 10**12
    kb_api._by_pgid_version = None
    kb_api._by_pgid = {}

    metadata = {
        "label": args.label,
        "doc_count": len(docs),
        "chunk_count": len(chunks),
        "unique_doc_keys": len({doc["docKey"] for doc in docs}),
        "corpus_version": corpus.version,
        "original_docs": original_docs,
        "original_chunks": original_chunks,
        "port": args.port,
    }
    print(json.dumps(metadata, ensure_ascii=False), flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), kb_api.Handler)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
