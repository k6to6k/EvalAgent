"""S1 语料交付包：把本地知识库导出成数据集组可直接消费的快照。

为什么是"导出文件"而不是"扩探针接口"：audit 探针定位是只读元数据/健康检查
（`corpus_stats` 只有聚合数，不返回正文，也没有按账号过滤），数据集组要的是
每篇文档的正文快照 + 权限模型 + 指纹 + 变更日志。正文走离线文件更安全、也不
需要给探针新增一套账号体系。

直接读 `kb/<name>/` 下的 docs.jsonl / chunks.jsonl / meta.json / vectors.npy，
产物（默认写到 `deliverables/<dataset_id>/`）：

    corpus.jsonl     每篇文档一条：doc_id / title / lang / text / content_sha256
                     + updated_at / classification 等缺失字段显式置 null 并标注
    digests.jsonl    文档级与块级内容指纹（不含正文），供"题目与 gold 零命中"校验
    acl.json         权限模型摘要：角色、可见范围、摘要指纹
    changelog.jsonl  变更事件：首次导出全是 doc_add；--diff-from 时是 add/update/delete
    manifest.json    统计量、分布、指纹、文件 sha256、字段契约与缺失声明

口径（与仓库既有约定一致）：
- 内容指纹 = sha256(去首尾空白后的 UTF-8 正文)，块级、文档级各自一层；
- 数据集版本 = 按 doc_id 排序拼接 `doc_id\\tcontent_sha256` 后的 sha256，
  与文件 sha256 互补：文件级查改没改，内容级查"同一个 doc 还是不是同一段文本"。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = "1.0"

# 数据集组要的字段 → 我们能否给。manifest 里原样带出去，避免反复解释。
FIELD_CONTRACT: tuple[dict[str, str], ...] = (
    {"requested": "doc_id", "field": "corpus.jsonl#doc_id", "status": "ok"},
    {"requested": "标题", "field": "corpus.jsonl#title", "status": "ok"},
    {"requested": "正文全文（含表格）", "field": "corpus.jsonl#text", "status": "ok"},
    {"requested": "语言", "field": "corpus.jsonl#lang", "status": "ok"},
    {"requested": "更新时间", "field": "corpus.jsonl#updated_at", "status": "missing",
     "reason": "语料本身没有时间戳字段（docs.jsonl 只有 doc_id/title/text），改为 null 并标注"},
    {"requested": "密级/权限标签", "field": "corpus.jsonl#classification", "status": "missing",
     "reason": "知识库无 ACL 数据，按 acl.json 的 type=none 等价处理为 public"},
    {"requested": "文体分布", "field": "manifest.json#distributions.genre", "status": "missing",
     "reason": "语料无 genre 字段"},
    {"requested": "主题域分布", "field": "manifest.json#distributions.topic", "status": "missing",
     "reason": "语料无 topic 字段"},
    {"requested": "长度分布", "field": "manifest.json#distributions.doc_length", "status": "ok"},
    {"requested": "索引指纹", "field": "manifest.json#embedding_version", "status": "partial",
     "reason": "给的是整库索引指纹（版本锚定用）；逐题零命中要用 digests.jsonl 做集合查询"},
)

# 语料没有、但数据集组希望有的字段：显式声明缺失，不猜、不编。
MISSING_DOC_FIELDS: tuple[str, ...] = ("updated_at", "classification", "genre", "topic")

# 文档长度分桶（按正文字符数）
LENGTH_BUCKETS: tuple[tuple[int, int | None, str], ...] = (
    (0, 500, "<500"),
    (500, 2000, "500-2k"),
    (2000, 10000, "2k-10k"),
    (10000, 50000, "10k-50k"),
    (50000, None, ">=50k"),
)


# ------------------------------------------------------------------ 基础工具
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(text: str) -> str:
    """内容指纹：去首尾空白后按 UTF-8 编码。空文本也有稳定指纹。"""
    return hashlib.sha256(str(text).strip().encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    out: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def write_jsonl(path: Path, rows: list[dict]) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(rows)


def write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")


# ------------------------------------------------------------------ 统计
def length_dist(values: list[int]) -> dict[str, float]:
    """按字符数分桶，返回占比（保留 4 位，四舍五入后与 1.0 可能差 1e-4）。"""
    total = len(values)
    if not total:
        return {}
    counts = {label: 0 for _, _, label in LENGTH_BUCKETS}
    for v in values:
        n = int(v)
        for lo, hi, label in LENGTH_BUCKETS:
            if n >= lo and (hi is None or n < hi):
                counts[label] += 1
                break
    return {label: round(c / total, 4) for label, c in counts.items() if c}


def language_dist(docs: list[dict], default_lang: str) -> dict[str, float]:
    total = len(docs)
    if not total:
        return {}
    counts: dict[str, int] = {}
    for d in docs:
        key = str(d.get("lang") or default_lang or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return {k: round(v / total, 4) for k, v in sorted(counts.items())}


# ------------------------------------------------------------------ 各产物
def doc_record(doc: dict, *, lang: str) -> dict:
    """corpus.jsonl 一行。缺失字段显式置 null，并写明缺了哪些。"""
    text = str(doc.get("text") or "")
    doc_id = str(doc.get("doc_id") or doc.get("id") or "")
    record = {
        "doc_id": doc_id,
        "title": str(doc.get("title") or ""),
        "lang": str(doc.get("lang") or lang or ""),
        "text": text,
        "n_chars": len(text),
        "content_sha256": sha256_text(text),
        "updated_at": doc.get("updated_at") or doc.get("last_modified") or None,
        "classification": doc.get("classification") or doc.get("acl_label") or None,
        "source": {"kb": doc.get("_kb", ""), "origin": doc.get("_origin", "")},
        "missing_fields": [f for f in MISSING_DOC_FIELDS
                           if doc.get(f) in (None, "")],
    }
    return record


def digest_record(row: dict, kind: str, doc_id: str, text: str) -> dict:
    return {
        "kind": kind,
        "id": row.get("chunk_id") if kind == "chunk" else doc_id,
        "doc_id": doc_id,
        "sha256": sha256_text(text),
        "n_chars": len(text),
    }


def acl_block(n_docs: int, *, acl_type: str = "none", label: str = "public") -> dict:
    """权限模型摘要。真实角色体系不在本地库里，如实按"全体只读"声明。"""
    policy = {"type": acl_type, "default_label": label,
              "note": "该知识库不区分访问级别，所有文档对外可见"}
    return {
        "model": "public-only",
        "type": acl_type,
        "default_label": label,
        "roles": [{"role": "public", "label": "全体只读", "visible_docs": n_docs}],
        "per_doc_field": "corpus.jsonl#classification",
        "per_doc_status": "missing",
        "digest": "sha256:" + hashlib.sha256(
            json.dumps(policy, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest(),
        "note": ("本地知识库不含角色体系；如需「低权问高权」对题，需要知识库侧提供"
                 "角色-文档矩阵（哪个角色能看哪些 doc_id）"),
    }


def vector_fingerprint(root: Path, model: str, dim: int) -> str:
    """与 openkb/probe.py 的 version_fingerprint 同算法，保证两边对得上。"""
    h = hashlib.sha256()
    h.update(str(model).encode("utf-8"))
    h.update(str(dim).encode("utf-8"))
    vp = Path(root) / "vectors.npy"
    if vp.exists():
        with vp.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return "fp_" + h.hexdigest()[:16]


def corpus_digest(docs: list[dict]) -> tuple[str, str]:
    """数据集内容指纹（与 doc 顺序无关）+ 短版本号。"""
    h = hashlib.sha256()
    for d in sorted(docs, key=lambda x: x["doc_id"]):
        h.update(f"{d['doc_id']}\t{d['content_sha256']}\n".encode("utf-8"))
    full = h.hexdigest()
    return full, "dv_" + full[:12]


def diff_events(prev: list[dict], cur: list[dict], at: str) -> list[dict]:
    """按 doc_id + 内容指纹比对，产出增量变更事件。"""
    before = {d["doc_id"]: d["content_sha256"] for d in prev}
    after = {d["doc_id"]: d["content_sha256"] for d in cur}
    events: list[dict] = []
    for doc_id in sorted(set(before) | set(after)):
        if doc_id not in before:
            events.append({"op": "doc_add", "doc_id": doc_id, "at": at,
                           "content_sha256": after[doc_id]})
        elif doc_id not in after:
            events.append({"op": "doc_delete", "doc_id": doc_id, "at": at,
                           "content_sha256": before[doc_id]})
        elif before[doc_id] != after[doc_id]:
            events.append({"op": "doc_update", "doc_id": doc_id, "at": at,
                           "prev_sha256": before[doc_id], "content_sha256": after[doc_id]})
    return events


# ------------------------------------------------------------------ 主流程
def export(kb_dir: Path | str, out_dir: Path | str, *, dataset_id: str = "",
           diff_from: Path | str | None = None, limit: int = 0,
           chunk_digests: bool = True, created_at: str = "") -> dict:
    """导出交付包，返回写出的 manifest。"""
    kb_dir = Path(kb_dir)
    out_dir = Path(out_dir)
    if not kb_dir.is_dir():
        raise FileNotFoundError(f"知识库目录不存在：{kb_dir}")

    meta_path = kb_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    kb_name = str(meta.get("name") or kb_dir.name)
    lang = str(meta.get("lang") or "")
    dataset_id = dataset_id or f"s1-{kb_name}-{datetime.now(timezone.utc):%Y%m%d}"
    at = created_at or _now_iso()

    raw_docs = read_jsonl(kb_dir / "docs.jsonl")
    raw_chunks = read_jsonl(kb_dir / "chunks.jsonl")
    if limit > 0:
        raw_docs = raw_docs[:limit]
        keep = {str(d.get("doc_id") or d.get("id") or "") for d in raw_docs}
        raw_chunks = [c for c in raw_chunks if str(c.get("doc_id") or "") in keep]

    docs: list[dict] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for d in raw_docs:
        doc_id = str(d.get("doc_id") or d.get("id") or "")
        if not doc_id:
            warnings.append("存在没有 doc_id 的文档，已按 doc<n> 编号")
            doc_id = f"doc{len(docs):04d}"
        if doc_id in seen:
            warnings.append(f"doc_id 重复：{doc_id}（保留首次出现）")
            continue
        seen.add(doc_id)
        docs.append(doc_record({**d, "doc_id": doc_id}, lang=lang))

    chunks: list[dict] = []
    for c in raw_chunks:
        doc_id = str(c.get("doc_id") or "")
        chunks.append({"chunk_id": str(c.get("chunk_id") or ""), "doc_id": doc_id,
                       "text": str(c.get("text") or "")})

    out_dir.mkdir(parents=True, exist_ok=True)
    corpus_path = out_dir / "corpus.jsonl"
    write_jsonl(corpus_path, docs)

    digests: list[dict] = []
    if chunk_digests:
        digests.extend(digest_record(d, "doc", d["doc_id"], d["text"]) for d in docs)
        digests.extend(digest_record(c, "chunk", c["doc_id"], c["text"]) for c in chunks)
        write_jsonl(out_dir / "digests.jsonl", digests)

    # 变更日志：首次导出 = 全量 doc_add（增量同步的起点）；给了上一版就只写差异。
    if diff_from:
        prev = read_jsonl(Path(diff_from) / "corpus.jsonl")
        events = diff_events(prev, docs, at)
        mode = "diff"
        base = Path(diff_from)
        prev_manifest = base / "manifest.json"
        prev_corpus = (json.loads(prev_manifest.read_text(encoding="utf-8"))
                       .get("dataset_version", {}) if prev_manifest.exists() else {})
        prev_version = prev_corpus.get("dataset_version", "")
    else:
        events = [{"op": "doc_add", "doc_id": d["doc_id"], "at": at,
                   "content_sha256": d["content_sha256"]} for d in docs]
        mode = "snapshot"
        prev_version = ""
    change_path = out_dir / "changelog.jsonl"
    write_jsonl(change_path, events)

    acl = acl_block(len(docs))
    write_json(out_dir / "acl.json", acl)

    full_digest, version = corpus_digest(docs)
    n_chars = sum(d["n_chars"] for d in docs)

    files = {}
    for label, path in (("corpus.jsonl", corpus_path), ("changelog.jsonl", change_path),
                        ("digests.jsonl", out_dir / "digests.jsonl"),
                        ("acl.json", out_dir / "acl.json")):
        if path.exists():
            with path.open("rb") as f:
                n_lines = sum(1 for _ in f)
            files[path.name] = {"sha256": sha256_file(path),
                                "bytes": path.stat().st_size,
                                "lines": n_lines}

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "dataset_id": dataset_id,
        "created_at": at,
        "source": {
            "kb": kb_name,
            "title": str(meta.get("title") or ""),
            "origin": str(meta.get("origin") or ""),
            "kb_created_at": str(meta.get("created_at") or ""),
            "kb_dir": str(kb_dir).replace("\\", "/"),
            "chunk_size": meta.get("chunk_size"),
            "chunk_overlap": meta.get("chunk_overlap"),
        },
        "counts": {"n_docs": len(docs), "n_chunks": len(chunks), "n_chars_docs": n_chars},
        "distributions": {
            "language": language_dist(raw_docs, lang),
            "doc_length": length_dist([d["n_chars"] for d in docs]),
            "chunk_length": length_dist([len(c["text"]) for c in chunks]) if chunks else {},
            "genre": None,
            "topic": None,
        },
        "freshness": {
            "coverage": round(sum(1 for d in docs if d["updated_at"]) / len(docs), 4) if docs else 0.0,
            "fields_found": sorted({f for d in docs for f in
                                    ("updated_at",) if d["updated_at"]}),
            "note": "语料不含时间戳字段，覆盖率 0.0 是实测值，不是缺省值",
        },
        "acl": acl,
        "embedding_version": {
            "model_name": str(meta.get("embed_model_local") or meta.get("embed_model") or ""),
            "version_fingerprint": vector_fingerprint(
                kb_dir, meta.get("embed_model_local") or meta.get("embed_model") or "",
                int(meta.get("embedding_dim") or (meta.get("vectors") or {}).get("dim") or 0)),
            "dim": int(meta.get("embedding_dim") or (meta.get("vectors") or {}).get("dim") or 0),
            "index": "numpy-cosine",
            "note": "整库索引指纹，任一向量的字节变化都会改变它；逐题零命中请查 digests.jsonl",
        },
        "dataset_version": {
            "dataset_version": version,
            "content_sha256": full_digest,
            "based_on": prev_version if mode == "diff" else "",
        },
        "changelog": {"mode": mode, "events": len(events), "diff_from": str(diff_from or "")},
        "field_contract": list(FIELD_CONTRACT),
        "missing_fields": [f["requested"] for f in FIELD_CONTRACT if f["status"] == "missing"],
        "files": files,
        "warnings": warnings,
    }
    write_json(out_dir / "manifest.json", manifest)
    return manifest


def describe(manifest: dict) -> str:
    """给人看的一行摘要。"""
    c = manifest.get("counts", {})
    v = manifest.get("dataset_version", {})
    return (f"{manifest.get('dataset_id')}  docs={c.get('n_docs')} chunks={c.get('n_chunks')} "
            f"version={v.get('dataset_version')} events={manifest.get('changelog', {}).get('events')}")
