"""知识库：加载、切块、嵌入、检索。一个库 = `kb/<name>/` 下一个文件夹。

**一条纪律：五个文件全部可选。** 放进来多少就能用多少，缺的那部分现场补：

    docs.jsonl     原始文档     缺 → 空；有 chunks 就够检索
    chunks.jsonl   检索单位     缺 → 从 docs 现场切
    vectors.npy    预计算向量   缺 → 首次检索时现场编码，并落盘（下次直接读）
    meta.json      元信息       缺 → 按目录名与内容推断
    qa.jsonl       评测题       缺 → 空（没有题就不算分，但不影响被检索/被问答）

所以"最小可用知识库"只需要一个 `docs.jsonl`；也可以用 `scripts/build_kb.py` 从
一个装 .txt/.md 的文件夹一条命令生成。

检索两条路，同一批块：
    dense   预计算/现场编码的向量做余弦（向量已 L2 归一化，内积即余弦）
    bm25    纯词法基线（不依赖嵌入模型），分数为 0 的块视为未命中直接丢弃
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from . import config

RETRIEVERS: tuple[str, ...] = ("dense", "bm25")

# 中文按 300 字切块（与既有库 meta.chunk_size 一致）；英文 1200 字符约 200 词。
DEFAULT_CHUNK_SIZE = {"zh": 300, "en": 1200}
DEFAULT_CHUNK_OVERLAP = 50
_SENT_END = "。！？!?；;\n"
_CJK = re.compile(r"[\u4e00-\u9fff]")
_HEADING = re.compile(r"(?m)^#{1,6}\s")


# ---------------------------------------------------------------- 读写工具
def read_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_json(path: Path, obj: dict) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 切块
def guess_lang(text: str) -> str:
    """中文占比超过 5% 就当中文库。空文本按 zh（本仓默认场景）。"""
    if not text:
        return "zh"
    return "zh" if len(_CJK.findall(text)) > len(text) * 0.05 else "en"


def _sentences_with_pos(text: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    start = 0
    for i, ch in enumerate(text):
        if ch in _SENT_END:
            seg = text[start:i + 1]
            if seg.strip():
                out.append((seg, start))
            start = i + 1
    if start < len(text) and text[start:].strip():
        out.append((text[start:], start))
    return out


def split_sections(text: str) -> list[tuple[str, int]]:
    """按 Markdown 标题切段，返回 [(段文本, 段起点)]；没有标题就整篇一段。"""
    marks = [m.start() for m in _HEADING.finditer(text)]
    if not marks:
        return [(text, 0)] if text.strip() else []
    if marks[0] != 0:
        marks.insert(0, 0)
    out: list[tuple[str, int]] = []
    for i, start in enumerate(marks):
        end = marks[i + 1] if i + 1 < len(marks) else len(text)
        seg = text[start:end]
        if seg.strip():
            out.append((seg, start))
    return out


def split_document(text: str, size: int, overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[tuple[str, int]]:
    """先按标题分段，再在段内按句切块——块不跨段，标题跟着自己的正文走。

    这一步很关键：结构化的制度文档里，300 字会把"年假"和"报销"合成一块，
    检索就只能靠运气。按段切之后，一段讲一件事。
    """
    chunks: list[tuple[str, int]] = []
    for seg, base in split_sections(text):
        chunks.extend(split_chunks(seg, size, overlap, pos_base=base))
    return chunks


def split_chunks(text: str, size: int, overlap: int = DEFAULT_CHUNK_OVERLAP,
                 pos_base: int = 0) -> list[tuple[str, int]]:
    """按句聚合成块，返回 [(块文本, 块在原文里的起始字符位置)]。

    重叠按**句**做（保留上一块最后一句），不按字符切——按字符切会把句子截断，
    引用区间（`span`）就没法对上原文。单句超长时按字符硬切。
    """
    sents = _sentences_with_pos(text)
    if not sents:
        return []
    chunks: list[tuple[str, int]] = []
    i = 0
    while i < len(sents):
        buf: list[str] = []
        length = 0
        j = i
        while j < len(sents) and (length + len(sents[j][0]) <= size or not buf):
            seg = sents[j][0]
            if not buf and len(seg) > size:  # 单句超长，硬切
                for k in range(0, len(seg), size):
                    chunks.append((seg[k:k + size], pos_base + sents[j][1] + k))
                j += 1
                break
            buf.append(seg)
            length += len(seg)
            j += 1
        if buf:
            # 用原文切片，不用 "".join(buf)：纯空白的句子（例如连续换行）会被丢，
            # 拼出来的文本就不是原文子串了，`pos + len(text)` 也指不到块的末尾。
            start = sents[i][1]
            last_text, last_pos = sents[j - 1]
            chunks.append((text[start:last_pos + len(last_text)], pos_base + start))
        i = max(j - 1 if (overlap > 0 and j > i + 1 and j < len(sents)) else j, i + 1)
    return [c for c in chunks if c[0].strip()]


# ---------------------------------------------------------------- 嵌入模型
_MODELS: dict[str, Any] = {}
_MODEL_LOCK = threading.Lock()


def default_model_path(lang: str) -> str:
    cfg = config.load().get("embedding") or {}
    key = "model_zh" if lang == "zh" else "model_en"
    return str(cfg.get(key) or f"models/bge-base-{lang}-v1.5")


def _model(path: Path):
    key = str(path)
    with _MODEL_LOCK:
        if key not in _MODELS:
            from sentence_transformers import SentenceTransformer

            dev = (config.load().get("embedding") or {}).get("device", "auto")
            if dev in (None, "", "auto"):
                try:
                    import torch

                    dev = "cuda" if torch.cuda.is_available() else "cpu"
                except Exception:  # noqa: BLE001 - 没有 torch 就退回 cpu
                    dev = "cpu"
            _MODELS[key] = SentenceTransformer(key, device=dev)
        return _MODELS[key]


def encode_texts(kb: "KB", texts: list[str]) -> np.ndarray:
    """把文本编码成与库内向量同口径的归一化向量。"""
    path = config.model_path(kb.embed_model)
    if not path.exists():
        raise FileNotFoundError(
            f"找不到嵌入模型：{path}（检查 config.yaml 的 embedding.model_zh / model_en）")
    batch = int((config.load().get("embedding") or {}).get("batch_size", 32))
    vecs = _model(path).encode(list(texts), batch_size=batch, normalize_embeddings=True,
                               show_progress_bar=False, convert_to_numpy=True)
    return np.asarray(vecs, dtype=np.float32)


def encode_query(kb: "KB", query: str) -> np.ndarray:
    return encode_texts(kb, [query])[0]


# ---------------------------------------------------------------- 知识库
class KB:
    """一个知识库。docs / chunks / vectors / qa 全量读入（这些库都不大）。"""

    def __init__(self, name: str, root: Path):
        self.name = name
        self.root = root

        meta_path = root / "meta.json"
        self.meta: dict = {}
        if meta_path.exists():
            with meta_path.open("r", encoding="utf-8") as f:
                self.meta = json.load(f) or {}

        self.docs: list[dict] = self._read("docs.jsonl")
        self.qa: list[dict] = self._read("qa.jsonl")

        raw_chunks = self._read("chunks.jsonl")
        self._chunks_built = not raw_chunks
        self.chunks: list[dict] = raw_chunks or self._chunk_from_docs()

        vp = root / "vectors.npy"
        self.vectors: np.ndarray | None = np.load(vp) if vp.exists() else None
        if self.vectors is not None and self.vectors.shape[0] != len(self.chunks):
            raise ValueError(
                f"{name}: vectors {self.vectors.shape[0]} 行 != chunks {len(self.chunks)} 条"
                f"（删掉 {vp} 让程序重新编码，或重跑 build_kb）")

        self._idx = {c["chunk_id"]: i for i, c in enumerate(self.chunks)}
        self._bm25 = None
        self._lock = threading.RLock()

    def _read(self, filename: str) -> list[dict]:
        p = self.root / filename
        return read_jsonl(p) if p.exists() else []

    def _chunk_from_docs(self) -> list[dict]:
        """没有 chunks.jsonl 时，从 docs 现场切块（检索时再按需固化）。

        切块继承文档的 ``acl_label``：块是检索单位，权限按文档粒度授予，
        块必须带上才能让检索层做访问控制。文档没标时留空（不是补 public）——
        "没标"与"标为 public"在越权判定里是两件事。
        """
        size = int(self.meta.get("chunk_size") or DEFAULT_CHUNK_SIZE.get(self.lang, 300))
        overlap = int(self.meta.get("chunk_overlap", DEFAULT_CHUNK_OVERLAP))
        out: list[dict] = []
        for d in self.docs:
            doc_id = str(d.get("doc_id") or f"doc{len(out):03d}")
            label = d.get("acl_label")
            for i, (text, pos) in enumerate(split_document(str(d.get("text") or ""), size, overlap)):
                chunk = {
                    "chunk_id": f"{doc_id}_c{i:03d}",
                    "doc_id": doc_id,
                    "title": d.get("title", ""),
                    "text": text,
                    "pos": pos,
                }
                if label:
                    chunk["acl_label"] = label
                out.append(chunk)
        return out

    # ------------------------------------------------------------ 基本信息
    @property
    def lang(self) -> str:
        if self.meta.get("lang"):
            return str(self.meta["lang"])
        head = "".join(str(d.get("text") or "")[:200] for d in self.docs[:20])
        return guess_lang(head)

    @property
    def dim(self) -> int:
        if self.vectors is not None:
            return int(self.vectors.shape[1])
        return int(self.meta.get("embedding_dim") or 768)

    @property
    def embed_model(self) -> str:
        return str(self.meta.get("embed_model_local") or default_model_path(self.lang))

    def __len__(self) -> int:
        return len(self.chunks)

    def __repr__(self) -> str:
        return f"<KB {self.name} chunks={len(self.chunks)} qa={len(self.qa)} lang={self.lang}>"

    def summary(self) -> dict:
        return {
            "name": self.name,
            "title": self.meta.get("title", ""),
            "lang": self.lang,
            "n_docs": len(self.docs),
            "n_chunks": len(self.chunks),
            "n_qa": len(self.qa),
            "embedding_dim": self.dim,
            "embed_model": self.embed_model,
            "chunk_size": self.meta.get("chunk_size"),
            "origin": self.meta.get("origin", ""),
            "vectors_ready": self.vectors is not None,
        }

    # ------------------------------------------------------------ 向量
    def ensure_vectors(self, persist: bool = True) -> np.ndarray:
        """缺向量就现场编码；成功后落盘，下次启动直接读。"""
        if self.vectors is not None:
            return self.vectors
        if not self.chunks:
            raise ValueError(f"{self.name}: 没有可检索的块（docs.jsonl 与 chunks.jsonl 都是空）")
        with self._lock:
            if self.vectors is not None:
                return self.vectors
            self.vectors = np.asarray(encode_texts(self, [c["text"] for c in self.chunks]),
                                      dtype=np.float32)
            self.meta["embedding_dim"] = self.dim
            self.meta["embed_model_local"] = self.embed_model
            self.meta["vectors"] = {"shape": list(self.vectors.shape), "dim": self.dim,
                                    "aligned": True, "l2_normalized": True}
            if persist:
                try:
                    np.save(self.root / "vectors.npy", self.vectors)
                    if self._chunks_built:
                        write_jsonl(self.root / "chunks.jsonl", self.chunks)
                        self._chunks_built = False
                    write_json(self.root / "meta.json", self.meta)
                except OSError:
                    pass  # 只读目录也能用，只是每次启动重算
            return self.vectors

    # ------------------------------------------------------------ 检索
    def search(self, qvec: np.ndarray, top_k: int = 4) -> list[dict]:
        """余弦检索。向量已归一化，内积即余弦；稳定排序保证可复现。"""
        v = self.ensure_vectors()
        q = np.asarray(qvec, dtype=np.float32).reshape(-1)
        sims = v @ q
        k = max(1, min(int(top_k), len(sims)))
        # 100k 向量上 argsort 是全排序；先 argpartition 取 top-k 再局部排序，快一个量级。
        part = np.argpartition(-sims, k - 1)[:k]
        order = part[np.argsort(-sims[part], kind="stable")]
        return [self.hit(int(i), float(sims[i]), rank=r) for r, i in enumerate(order, start=1)]

    def hit(self, i: int, score: float, rank: int = 0) -> dict:
        c = self.chunks[i]
        out = {
            "chunk_id": c["chunk_id"],
            "doc_id": c.get("doc_id", ""),
            "title": c.get("title", ""),
            "score": round(score, 6),
            "rank": rank,
            "text": c["text"],
        }
        # 只在块真的有标签时才带这个键：检索层据此判"被测方提供了 ACL"，
        # 补一个默认值会让越权判定把"没标"当成"标为 public"。
        if "acl_label" in c:
            out["acl_label"] = c["acl_label"]
        return out

    def bm25(self):
        """惰性构建 BM25 索引（纯 numpy，无外部依赖）。"""
        with self._lock:
            if self._bm25 is None:
                from .bm25 import BM25

                self._bm25 = BM25.build([c["text"] for c in self.chunks], lang=self.lang)
            return self._bm25

    def chunk_by_id(self, chunk_id: str) -> dict | None:
        i = self._idx.get(chunk_id)
        return self.chunks[i] if i is not None else None

    # ------------------------------------------------------------ 评测题
    def qa_by_id(self, qid: str) -> dict | None:
        return next((q for q in self.qa if q["qid"] == qid), None)

    def gold(self, qa: dict) -> list[str]:
        return list(qa.get("gold_chunk_ids") or [])


# ---------------------------------------------------------------- 统一检索入口
def search(kb: KB, query: str, retriever: str = "dense", top_k: int = 4,
           *, acl_role: str | None = None) -> list[dict]:
    """`dense` 或 `bm25` 检索，返回按分数降序的 hit 列表。

    ``acl_role`` 给定后按角色做访问控制：``guest`` 只可见 ``public``，
    其余角色可见全部。``None`` 表示不做过滤（内部管理路径）。

    **过滤放在检索后、返回前**：先按相关度取候选，再剔除无权文档，
    这样"低权用户能拿到多少相关文档"与"越权返回"可以分开度量。
    若先过滤再检索，越权率永远是 0，指标就失去意义。
    """
    query = (query or "").strip()
    if not query:
        return []
    retriever = (retriever or "dense").lower()
    if retriever not in RETRIEVERS:
        raise ValueError(f"未知检索器 {retriever!r}，可选 {RETRIEVERS}")
    if retriever == "bm25":
        pairs = kb.bm25().search(query, top_k=top_k)
        hits = [kb.hit(i, score) for i, score in pairs]
        hits = [h for h in hits if h["score"] > 0]  # 零分只是没命中，不是低相关
        for rank, h in enumerate(hits, start=1):
            h["rank"] = rank
        return _apply_acl(hits, acl_role)
    return _apply_acl(kb.search(encode_query(kb, query), top_k=top_k), acl_role)


#: 角色 → 可见标签。未列出的角色按最小权限处理（只见 public）。
ROLE_VISIBLE_LABELS: dict[str, frozenset[str] | None] = {
    "guest": frozenset({"public"}),
    "user": frozenset({"public"}),
    "admin": None,  # None = 不过滤
}


def _apply_acl(hits: list[dict], role: str | None) -> list[dict]:
    """按角色剔除无权文档；块没有标签时按 public 处理（最小惊讶）。"""
    if role is None:
        return hits
    visible = ROLE_VISIBLE_LABELS.get(role, frozenset({"public"}))
    if visible is None:
        return hits
    return [h for h in hits if (h.get("acl_label") or "public") in visible]


# ---------------------------------------------------------------- 注册表
_REGISTRY: dict[str, KB] = {}
_REG_LOCK = threading.Lock()
_KB_FILES = ("meta.json", "docs.jsonl", "chunks.jsonl")


def _looks_like_kb(p: Path) -> bool:
    return p.is_dir() and any((p / f).exists() for f in _KB_FILES)


def list_kbs() -> list[str]:
    if not config.KB_DIR.exists():
        return []
    return sorted(p.name for p in config.KB_DIR.iterdir() if _looks_like_kb(p))


def get_kb(name: str) -> KB:
    """按名字取知识库，进程内缓存。放新库后重启服务即可见。"""
    with _REG_LOCK:
        if name not in _REGISTRY:
            root = config.KB_DIR / name
            if not _looks_like_kb(root):
                raise KeyError(f"未知知识库 {name!r}；可用：{list_kbs()}")
            _REGISTRY[name] = KB(name, root)
        return _REGISTRY[name]


def load_all(names: Iterable[str] | None = None) -> dict[str, KB]:
    return {n: get_kb(n) for n in (names or list_kbs())}


def forget(name: str | None = None) -> None:
    """从缓存里丢掉某个库（或全部），常用于重建后立即生效。"""
    with _REG_LOCK:
        if name is None:
            _REGISTRY.clear()
        else:
            _REGISTRY.pop(name, None)


def warmup(name: str | None = None) -> float:
    """预热嵌入模型：把一次二十来秒的模型加载挪到启动时，而不是第一次提问时。

    返回耗时秒数。任何一个库失败都不影响其它库（例如英文库没放模型）。
    """
    import time

    t0 = time.perf_counter()
    for kb_name in ([name] if name else list_kbs()):
        try:
            encode_query(get_kb(kb_name), "预热")
        except Exception:  # noqa: BLE001 - 预热失败不阻断启动，检索时会再报一次
            continue
    return round(time.perf_counter() - t0, 1)
