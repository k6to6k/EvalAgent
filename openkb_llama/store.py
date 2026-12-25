"""LlamaIndex 侧的「被测知识库」：切块、向量索引、检索全部交给 LlamaIndex。

这个包是被测方（不是评测方）的一个替代实现：它只负责把一份语料变成可检索的库，
对外仍然只说 `/probe/v1` 契约（见 `app.py`）。评测器一行代码都不用改。

两种建库口径：

* `nodes`（默认）：把已有的 `kb/<name>/chunks.jsonl` + `vectors.npy` 直接灌成
  LlamaIndex 的 `TextNode`（带 `id_ = chunk_id`、预置 embedding）。
  —— 语料与切块与自研库**完全一致**，因此 `qa.jsonl` 的 gold 依然有效，
  跑出来的 RUN 可以和 RUN-20261024-0001 直接对比：只换了检索/索引这一层。
* `docs`：从 `docs.jsonl`（或一个文件夹）走 LlamaIndex 的 `SentenceSplitter` 现场切块
  再编码 —— 这才是"用 LlamaIndex 建库"的完整形态，但切块边界变了，
  gold 需要重锚（`scripts/` 里没有做，属于下一步）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from llama_index.core import Document, Settings, StorageContext, VectorStoreIndex
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.schema import TextNode
from llama_index.embeddings.huggingface import HuggingFaceEmbedding


@dataclass
class Hit:
    """一条检索结果，字段与自研库的 chunk dict 对齐（probe 层直接吃）。"""

    chunk_id: str
    doc_id: str
    title: str
    text: str
    score: float
    rank: int = 0

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id, "doc_id": self.doc_id, "title": self.title,
            "text": self.text, "score": float(self.score), "rank": self.rank,
        }


@dataclass
class LlamaKB:
    """一个用 LlamaIndex 建起来的库。单进程单库，起服务时一次性建好。"""

    name: str
    corpus_dir: Path
    mode: str = "nodes"
    limit: int = 0
    embed_model: str = "models/bge-base-zh-v1.5"
    chunk_size: int = 300
    chunk_overlap: int = 50

    index: VectorStoreIndex | None = None
    nodes: list[TextNode] = field(default_factory=list)
    n_docs: int = 0
    n_chunks: int = 0
    built_at: float = 0.0
    build_seconds: float = 0.0
    embedder: HuggingFaceEmbedding | None = None
    vector_backend: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ------------------------------------------------------------ 建库
    def build(self) -> "LlamaKB":
        t0 = time.perf_counter()
        self.embedder = HuggingFaceEmbedding(model_name=self._resolve_model(), embed_batch_size=32)
        Settings.embed_model = self.embedder
        if self.mode == "nodes":
            self.nodes = self._nodes_from_chunks()
        elif self.mode == "docs":
            self.nodes = self._nodes_from_docs()
        else:
            raise ValueError(f"未知建库口径 {self.mode!r}（nodes | docs）")

        self.index = self._build_index()
        self.n_chunks = len(self.nodes)
        self.n_docs = len({str(n.metadata.get("doc_id") or "") for n in self.nodes})
        self.built_at = time.time()
        self.build_seconds = round(time.perf_counter() - t0, 1)
        return self

    def _build_index(self) -> VectorStoreIndex:
        """建索引。默认用 FAISS：LlamaIndex 自带的 SimpleVectorStore 在 10 万块规模下
        把 embedding 存成 Python list，每次查询都要重新拼一遍矩阵（实测单次 ~10s），
        换成 FAISS 的 IndexFlatIP 后是毫秒级。拿不到 faiss 就退回默认实现（慢但不报错）。
        """
        try:
            import faiss
            from llama_index.vector_stores.faiss import FaissVectorStore
        except ImportError:
            self.vector_backend = "simple"
            return VectorStoreIndex(self.nodes, embed_model=self.embedder, show_progress=False)

        dim = len(self.nodes[0].embedding) if self.nodes and self.nodes[0].embedding is not None \
            else int(getattr(self.embedder, "embed_dim", 768) or 768)
        faiss_index = faiss.IndexFlatIP(dim)   # 向量已归一化，内积即余弦
        store = FaissVectorStore(faiss_index=faiss_index)
        self.vector_backend = "faiss"
        return VectorStoreIndex(self.nodes, storage_context=StorageContext.from_defaults(
            vector_store=store), embed_model=self.embedder, show_progress=False)


    def _resolve_model(self) -> str:
        path = Path(self.embed_model)
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[1] / path
        return str(path)

    def _read_jsonl(self, name: str) -> list[dict]:
        path = self.corpus_dir / name
        if not path.exists():
            raise FileNotFoundError(f"语料缺 {path}")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _nodes_from_chunks(self) -> list[TextNode]:
        """把自研库的块灌成 LlamaIndex 节点：id 与向量都沿用，保证 gold 不变。"""
        import numpy as np

        chunks = self._read_jsonl("chunks.jsonl")
        if self.limit:
            chunks = chunks[: self.limit]
        vectors: Any = None
        vpath = self.corpus_dir / "vectors.npy"
        if vpath.exists():
            vectors = np.load(vpath)
            if vectors.shape[0] != len(self._read_jsonl("chunks.jsonl")):
                vectors = None
        nodes: list[TextNode] = []
        for i, c in enumerate(chunks):
            node = TextNode(
                text=str(c.get("text") or ""),
                id_=str(c.get("chunk_id") or f"c{i:06d}"),
                metadata={"doc_id": str(c.get("doc_id") or ""), "title": str(c.get("title") or "")},
            )
            if vectors is not None:
                # 直接挂 numpy 行，不转 list[float]：10 万块 × 768 维转成 Python float
                # 要多花 ~2.5GB 内存，而下游只是 np.asarray。
                node.embedding = vectors[i]
            nodes.append(node)
        return nodes

    def _nodes_from_docs(self) -> list[TextNode]:
        """完整 LlamaIndex 口径：文档 → SentenceSplitter 切块 → 编码。

        `tokenizer=list` 把 chunk_size 解释成**字符数**，与自研库的 300 字口径对齐，
        同时避开 tiktoken 首次运行时下载词表（离线环境会直接失败）。
        """
        splitter = SentenceSplitter(
            chunk_size=self.chunk_size, chunk_overlap=self.chunk_overlap, tokenizer=list,
        )
        docs_path = self.corpus_dir / "docs.jsonl"
        raw: list[Document] = []
        if docs_path.exists():
            docs = self._read_jsonl("docs.jsonl")
            if self.limit:
                docs = docs[: self.limit]
            for d in docs:
                raw.append(Document(
                    text=str(d.get("text") or ""),
                    doc_id=str(d.get("doc_id") or ""),
                    metadata={"doc_id": str(d.get("doc_id") or ""),
                              "title": str(d.get("title") or "")},
                ))
        else:
            folder = Path(self.corpus_dir)
            for path in sorted(folder.rglob("*.md"))[: self.limit or None]:
                raw.append(Document(
                    text=path.read_text(encoding="utf-8"),
                    doc_id=path.stem,
                    metadata={"doc_id": path.stem, "title": path.stem},
                ))
        if not raw:
            raise FileNotFoundError(f"{self.corpus_dir} 下既没有 docs.jsonl，也没有 .md")

        nodes = splitter.get_nodes_from_documents(raw)
        for i, node in enumerate(nodes):
            node.id_ = f"ll_{i:06d}"
            meta = node.metadata or {}
            meta.setdefault("doc_id", node.ref_doc_id or "")
            node.metadata = meta
        return nodes

    # ------------------------------------------------------------ 检索
    def _retrieval_config(self) -> dict[str, Any]:
        """读取可回滚的检索配置（每请求读，生效后无需重启）。

        权威对象：``RetrievalConfigExecutor`` 写入的 ``results/wiki_retrieval_config.json``。
        路径可由 env ``OPENKB_RETRIEVAL_CONFIG`` 覆盖；缺省为仓库根下 results/。
        文件缺失或非法时按空配置处理（退回默认检索行为，不伪造配置）。
        """
        raw = os.environ.get("OPENKB_RETRIEVAL_CONFIG")
        path = Path(raw) if raw else (Path(__file__).resolve().parents[1] / "results" / "wiki_retrieval_config.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def search(self, query: str, k: int = 4) -> list[Hit]:
        if self.index is None:
            raise RuntimeError("库还没建好（先调用 build()）")
        config = self._retrieval_config()
        # retrieve_top_k：先取更多候选（>= 请求 k），供去重/筛选后再按 k 截断。
        top_k = config.get("retrieve_top_k")
        fetch_k = max(1, int(k))
        if isinstance(top_k, int) and not isinstance(top_k, bool) and top_k > fetch_k:
            fetch_k = top_k
        with self._lock:
            retriever = self.index.as_retriever(similarity_top_k=fetch_k)
            found = retriever.retrieve(query)
        hits: list[Hit] = []
        for rank, item in enumerate(found, start=1):
            node = item.node
            meta = node.metadata or {}
            hits.append(Hit(
                chunk_id=str(node.node_id),
                doc_id=str(meta.get("doc_id") or ""),
                title=str(meta.get("title") or ""),
                text=node.get_content(),
                score=float(item.score or 0.0),
                rank=rank,
            ))
        hits.sort(key=lambda h: -h.score)
        # per_doc_dedup：同一 doc_id 只保留最高分 chunk（其余文档的 chunk 自动顶上来）。
        if config.get("per_doc_dedup") is True:
            seen: set[str] = set()
            deduped: list[Hit] = []
            for hit in hits:
                if hit.doc_id in seen:
                    continue
                seen.add(hit.doc_id)
                deduped.append(hit)
            hits = deduped
        # 交付契约按请求的 k 截断（不能超过请求的 top-k 数量）。
        return hits[:max(1, int(k))]

    # ------------------------------------------------------------ 审计快照
    def stats(self) -> dict:
        chunks_file = self.corpus_dir / "chunks.jsonl"
        version_hash = None
        if chunks_file.is_file():
            digest = hashlib.sha256()
            with chunks_file.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            version_hash = digest.hexdigest()
        return {
            "entries": self.n_chunks,
            "n_docs": self.n_docs,
            "n_chunks": self.n_chunks,
            "kb": self.name,
            "language_dist": {"zh": 1.0},
            "freshness_coverage": None,
            "backend": "llamaindex",
            "vector_store": self.vector_backend,
            "mode": self.mode,
            "chunk_size": self.chunk_size if self.mode == "docs" else self._chunk_size_hint(),
            "chunk_overlap": self.chunk_overlap if self.mode == "docs" else None,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.built_at)),
            "build_seconds": self.build_seconds,
            "versionHash": version_hash,
            "corpus_sha256": version_hash,
        }

    def _chunk_size_hint(self) -> int | None:
        meta = self.corpus_dir / "meta.json"
        if meta.exists():
            try:
                return int(json.loads(meta.read_text(encoding="utf-8")).get("chunk_size") or 0) or None
            except (ValueError, TypeError):
                return None
        return None

    def embedding_version(self) -> dict:
        model_name = Path(self._resolve_model()).name
        dim = int(getattr(self.embedder, "_model", None).get_sentence_embedding_dimension()) \
            if getattr(self.embedder, "_model", None) is not None else None
        # Same deterministic construction as openkb.probe._vector_fingerprint:
        # model + dimension + actual vectors.npy bytes.  No invented value.
        digest = hashlib.sha256()
        digest.update(model_name.encode("utf-8"))
        digest.update(str(dim).encode("utf-8"))
        vectors = self.corpus_dir / "vectors.npy"
        if vectors.is_file():
            with vectors.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
        fingerprint = "fp_" + digest.hexdigest()[:16]
        return {
            "model_name": model_name,
            "dim": dim,
            "backend": "llamaindex",
            "version_fingerprint": fingerprint,
            "current_fingerprint": fingerprint,
            "collections": [{
                "collection_id": self.name,
                "version_fingerprint": fingerprint,
            }],
            "collections_total": 1,
        }
