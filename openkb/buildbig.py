"""下载公开语料，建一个大知识库（默认 `kb/wiki_zh`）。

**为什么需要它**：原先随包的 `mdn` / `people_daily` 各 10 篇、115 块，`top_k=4` 时
四选一地命中，检索指标基本没有区分度——`hit@4` 高不代表检索好，只代表库小
（这两个库已于 2026-10-24 删除，只保留本模块建出的 `wiki_zh`）。
这个模块把库做到几万到几十万块量级。

语料：中文维基百科 20231101 快照（`wikimedia/wikipedia`，CC BY-SA 4.0），
直接从 HuggingFace 取 parquet 分片，不需要账号。

产物结构与 `build_kb` 一致：docs / chunks / vectors / meta。**不生成 qa.jsonl**：
这个库只有语料，`kbstore` 的口径允许缺（"没有题就不算分，但不影响被检索/被问答"），
所以 `/search`、`query` / `retrieve` / `inject` / `audit` 探针全部可用，
`eval_kb.py` 会明确提示"没有 qa.jsonl"。

用法见 `scripts/build_open_kb.py`。
"""
from __future__ import annotations

import hashlib
import json
import random
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator

from . import changelog, config, kbstore

WIKI_REPO = "wikimedia/wikipedia"
WIKI_CONFIG = "20231101.zh"
N_SHARDS = 6
RAW_DIR = config.ROOT / "data" / "raw"

# 只取一个分片就够：20231101.zh 的第 2 片有 23 万篇，其中 2.1 万篇 ≥800 字，
# 足够切出十万块。要更大的干扰池，把 DEFAULT_SHARDS 改成 (0, 2, 4) 之类。
DEFAULT_SHARDS: tuple[int, ...] = (2,)

# 维基条目末尾的附属段落，对检索没价值（正文里没有这些词，却会被切成块）
_TAIL_MARKERS = (
    "参考文献", "参考来源", "参考资料", "外部链接", "参见", "注释", "延伸阅读", "相关条目",
)


# ---------------------------------------------------------------- 下载
def fetch_wikipedia(dest: Path | None = None, *, shards: Iterable[int] = DEFAULT_SHARDS,
                    log: Callable[[str], None] = print) -> list[Path]:
    """下载中文维基快照的指定分片，返回 parquet 路径列表。"""
    from huggingface_hub import hf_hub_download

    dest = Path(dest or RAW_DIR / "wikipedia")
    out: list[Path] = []
    for i in shards:
        name = f"{WIKI_CONFIG}/train-{int(i):05d}-of-{N_SHARDS:05d}.parquet"
        t0 = time.perf_counter()
        p = Path(hf_hub_download(WIKI_REPO, name, repo_type="dataset", local_dir=str(dest)))
        out.append(p)
        log(f"  分片{i}：{p.stat().st_size / 1e6:.0f}MB "
            f"（{time.perf_counter() - t0:.1f}s）-> {p}")
    return out


# ---------------------------------------------------------------- 读取
def strip_tail(text: str) -> str:
    """砍掉"参考文献 / 外部链接 / 参见"之后的附属段。正文不足 200 字就原样返回。"""
    lines = text.splitlines()
    cut = len(lines)
    for i, line in enumerate(lines):
        if line.strip() in _TAIL_MARKERS and i > 0:
            cut = i
            break
    head = "\n".join(lines[:cut]).strip()
    return head if len(head) >= 200 else text.strip()


def iter_articles(paths: Iterable[Path], *, min_chars: int = 800) -> Iterator[dict]:
    """逐篇产出维基文章（先在 Arrow 层过滤掉不足 `min_chars` 字的短条目）。"""
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    for path in paths:
        table = pq.read_table(path, columns=["id", "title", "text", "url"])
        table = table.filter(pc.greater_equal(pc.utf8_length(table["text"]), min_chars))
        for r in table.to_pylist():
            text = strip_tail(str(r.get("text") or ""))
            if len(text) < min_chars:
                continue
            yield {"page_id": str(r.get("id")), "title": str(r.get("title") or ""),
                   "text": text, "url": str(r.get("url") or "")}


def _text_hash(text: str) -> str:
    return hashlib.sha1(text[:400].encode("utf-8", "ignore")).hexdigest()


# ---------------------------------------------------------------- 编码
def _load_encoder(model_dir: Path, *, dtype: str = "fp32"):
    """返回 (encode, dim)。比 `kbstore.encode_texts` 快的两条原因：

    1. 显式 `inference_mode`、按句长排序批处理、只 pad 到批内最长；
    2. 省掉 sentence-transformers 每批的封装开销（实测慢约 4 倍）。
    口径不变：同一个模型、CLS 池化、L2 归一化、fp32 落盘。
    """
    import torch
    from transformers import AutoModel, AutoTokenizer

    model_dir = Path(model_dir)
    if not model_dir.exists():
        raise FileNotFoundError(f"找不到嵌入模型：{model_dir}")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        # 显存硬上限。不设的话 PyTorch 会把显存吃到接近天花板，Windows 显示驱动
        # 随后开始把页换出到内存，编码速度从几百块/秒掉到个位数。
        torch.cuda.set_per_process_memory_fraction(0.70)
    tok = AutoTokenizer.from_pretrained(str(model_dir))
    model = AutoModel.from_pretrained(str(model_dir), attn_implementation="sdpa").eval().to(device)
    if dtype in ("fp16", "half"):
        model = model.half()
    dim = int(model.config.hidden_size)

    def encode(texts: list[str], *, batch: int = 64):
        import numpy as np

        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = np.zeros((len(texts), dim), dtype=np.float32)
        for s in range(0, len(order), batch):
            idx = order[s:s + batch]
            # 块最长 300 字（约 300 token），384 够用；512 只是白占注意力显存。
            enc = tok([texts[i] for i in idx], padding=True, truncation=True,
                      max_length=384, return_tensors="pt").to(device)
            with torch.inference_mode():
                hidden = model(**enc).last_hidden_state[:, 0]
            hidden = torch.nn.functional.normalize(hidden.float(), dim=1)
            out[idx] = hidden.cpu().numpy()
        return out

    return encode, dim


def encode_to_vectors(texts: list[str], path: Path, *, model_dir: Path,
                      dtype: str = "fp32", batch: int = 64,
                      log: Callable[[str], None] = print) -> None:
    """编码并写 `path`（标准 .npy）。可断点续跑：中断后重跑会从上次进度继续。"""
    import gc

    import numpy as np
    import torch

    encode, dim = _load_encoder(model_dir, dtype=dtype)
    n = len(texts)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".npy.part")
    state_file = path.with_suffix(".npy.progress")
    done = 0
    if tmp.exists() and state_file.exists():
        done = int(json.loads(state_file.read_text(encoding="utf-8")).get("done", 0))
    if tmp.exists():
        try:
            probe = np.lib.format.open_memmap(tmp, mode="r")
            ok = tuple(probe.shape) == (n, dim) and probe.dtype == np.dtype(np.float32)
            del probe
        except Exception:  # noqa: BLE001 - 头坏了就当没有
            ok = False
        if not ok:
            log(f"  上次的部分文件与本次 {n}×{dim} 不符，丢弃重来")
            tmp.unlink()
            done = 0
        elif done:
            log(f"  续跑：已完成 {done}/{n} 块")
    arr = np.lib.format.open_memmap(tmp, mode="r+" if tmp.exists() else "w+",
                                    dtype=np.float32, shape=(n, dim))
    order = sorted(range(n), key=lambda i: len(texts[i]))[done:]
    step = max(1, batch * 20)
    pos = done
    started = time.perf_counter()
    while pos < n:
        take = order[:step]
        order = order[step:]
        t_step = time.perf_counter()
        arr[take] = encode([texts[i] for i in take], batch=batch)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()  # 每步回收，避免显存缓存放大到挤走显示驱动
        pos += len(take)
        state_file.write_text(json.dumps({"done": pos, "n": n}), encoding="utf-8")
        spent = time.perf_counter() - started
        rate = (pos - done) / max(1e-9, spent)
        eta = (n - pos) / rate if rate > 0 else 0
        log(f"  编码 {pos}/{n} 块 · {rate:.0f} 块/秒 · 本步 {time.perf_counter() - t_step:.1f}s"
            f" · 还需约 {eta / 60:.1f} 分钟")
    arr.flush()
    del arr
    gc.collect()  # Windows 上 memmap 没释放时改名会 PermissionError
    if path.exists():
        path.unlink()
    tmp.replace(path)
    state_file.unlink(missing_ok=True)


# ---------------------------------------------------------------- 建库
def build(name: str = "wiki_zh", *, wiki_paths: Iterable[Path],
          target_chunks: int = 100_000, min_chars: int = 800, max_articles: int = 0,
          chunk_size: int = 300, overlap: int = 50, seed: int = 42,
          dtype: str = "fp32", batch: int = 64, overwrite: bool = False,
          log: Callable[[str], None] = print) -> kbstore.KB:
    """建库并返回 KB（已带向量，可直接检索）。

    `target_chunks` 是**软上限**：按随机顺序逐篇切块累加，到量就停。
    `max_articles` 非 0 时再按篇数兜一层。
    """
    root = config.KB_DIR / name
    if root.exists() and not overwrite:
        raise FileExistsError(f"知识库已存在：{root}（要覆盖请加 --rebuild）")

    wiki_paths = list(wiki_paths)
    if not wiki_paths:
        raise ValueError("没有维基分片（先跑 fetch）")

    cand = list(iter_articles(wiki_paths, min_chars=min_chars))
    if not cand:
        raise ValueError(f"没有 ≥{min_chars} 字的文章，把 --min-chars 调小")
    random.Random(seed).shuffle(cand)
    log(f"候选文章 {len(cand)} 篇（≥{min_chars} 字）")

    docs: list[dict] = []
    chunks: list[dict] = []
    seen: set[str] = set()
    target_chunks = int(target_chunks) if target_chunks else 0
    for r in cand:
        h = _text_hash(r["text"])
        if h in seen:
            continue
        doc_id = f"wiki_{r['page_id']}"
        d = {"doc_id": doc_id, "title": r["title"], "text": r["text"],
             "source": "wikipedia", **({"url": r["url"]} if r["url"] else {})}
        got = [{
            "chunk_id": f"{doc_id}_c{i:03d}",
            "doc_id": doc_id,
            "title": r["title"],
            "text": t,
            "pos": pos,
        } for i, (t, pos) in enumerate(kbstore.split_document(r["text"], chunk_size, overlap))]
        if not got:
            continue
        docs.append(d)
        chunks.extend(got)
        seen.add(h)
        if (target_chunks and len(chunks) >= target_chunks) or (
                max_articles and len(docs) >= max_articles):
            break
    log(f"入选 {len(docs)} 篇 -> {len(chunks)} 块")

    root.mkdir(parents=True, exist_ok=True)
    kbstore.write_jsonl(root / "docs.jsonl", docs)
    kbstore.write_jsonl(root / "chunks.jsonl", chunks)
    meta = {
        "name": name,
        "title": f"中文维基百科（{WIKI_CONFIG} 快照，{len(docs)} 篇 / {len(chunks)} 块）",
        "lang": "zh",
        "embed_model_local": kbstore.default_model_path("zh"),
        "embedding_dim": 0,
        "n_docs": len(docs),
        "n_chunks": len(chunks),
        "n_qa": 0,
        "chunk_size": chunk_size,
        "chunk_overlap": overlap,
        "top_k_default": 4,
        "origin": "build_open_kb",
        "gold_rule": "无（本库只有语料，没有 qa.jsonl）",
        "sources": [{
            "name": f"{WIKI_REPO} {WIKI_CONFIG}",
            "license": "CC BY-SA 4.0",
            "url": f"https://huggingface.co/datasets/{WIKI_REPO}",
            "shards": [p.name for p in wiki_paths],
            "min_chars": min_chars,
            "note": "维基条目末尾的参考文献/外部链接等段落已切除",
        }],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    kbstore.write_json(root / "meta.json", meta)
    kbstore.forget(name)

    log(f"编码 {len(chunks)} 块（{dtype}，batch={batch}）……")
    t0 = time.perf_counter()
    encode_to_vectors([c["text"] for c in chunks], root / "vectors.npy",
                      model_dir=config.model_path(str(meta["embed_model_local"])),
                      dtype=dtype, batch=batch, log=log)
    log(f"编码完成，用时 {(time.perf_counter() - t0) / 60:.1f} 分钟")

    changelog.append(name, "build", actor="build_kb", scope="corpus",
                     detail=f"从公开语料重建大库 {name}",
                     after={"n_docs": len(docs), "n_chunks": len(chunks),
                            "chunk_size": chunk_size, "chunk_overlap": overlap})
    kb = kbstore.KB(name, root)
    kb.meta["embedding_dim"] = kb.dim
    kb.meta["vectors"] = {"shape": list(kb.vectors.shape), "dim": kb.dim,
                          "aligned": True, "l2_normalized": True}
    kbstore.write_json(root / "meta.json", kb.meta)
    return kb
