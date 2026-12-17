"""评测子集：从现有基线派生"只换题、不换语料"的临时基线包。

用途是 EvalAgent 的 `dataset.derive_subset` / `run.evaluate_subset`：当某个指标
劣化时只补测相关题，而不是整包重跑。纪律：

    * **语料指纹不变**：`corpus.jsonl` 原样复制，`corpus_sha256` 与父包一致，
      这样补测结果才能和父包的历史快照对齐；
    * `name` 变为 `<父包>-subset-<n>q-<指纹>`，`version` 继承父包，避免子集被
      误当成新版本水位；
    * 子集只在 `eval/subsets/` 下生成，可随时删除重来；不发布、不进 `benchmarks/`。

目录名由题号集合指纹决定，同一批题重复派生会复用已有目录（幂等）。
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .validator import HASHED_FILES, BenchmarkError, _sha256, load_benchmark


def _raw_rows(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _fingerprint(qids: Sequence[str]) -> str:
    text = "\n".join(sorted(str(q) for q in qids))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def derive(bench, qids: Sequence[str], out_root: str | Path = "eval/subsets",
           *, reason: str = "", reuse: bool = True) -> dict:
    """派生/复用一个子集，返回 `{path, name, qids, summary, reused}`。

    `qids` 必须全部存在于父包；重复题号会去重，保持提交顺序。
    """
    wanted = [str(q) for q in qids if str(q).strip()]
    if not wanted:
        raise BenchmarkError("子集必须至少指定一个题号")
    known = {q.query_id for q in bench.queries}
    missing = [q for q in wanted if q not in known]
    if missing:
        raise BenchmarkError(f"父包里没有这些题号：{', '.join(missing[:10])}")
    wanted = list(dict.fromkeys(wanted))

    root = Path(out_root)
    fingerprint = _fingerprint(wanted)
    name = f"{bench.name}-subset-{len(wanted)}q-{fingerprint}"
    target = root / name
    manifest_path = target / "manifest.json"
    if reuse and manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        same = (manifest.get("subset") or {}).get("qids") == wanted
        if same:
            try:
                summary = load_benchmark(target).summary()
                return {"path": str(target), "name": name, "qids": wanted,
                        "summary": summary, "reused": True}
            except BenchmarkError:
                pass  # 目录坏了就重建

    target.mkdir(parents=True, exist_ok=True)
    parent_corpus = bench.root / "corpus.jsonl"
    shutil.copyfile(parent_corpus, target / "corpus.jsonl")

    rows = {str(row.get("query_id") or row.get("qid")): row
            for row in _raw_rows(bench.root / "queries.jsonl")}
    _write_jsonl(target / "queries.jsonl", [rows[qid] for qid in wanted])
    qrels_rows = [row for row in _raw_rows(bench.root / "qrels.jsonl")
                  if str(row.get("query_id")) in set(wanted)]
    _write_jsonl(target / "qrels.jsonl", qrels_rows)

    manifest = {
        "name": name,
        "version": bench.version,
        "title": f"{bench.manifest.get('title') or bench.name}（子集 {len(wanted)} 题）",
        "language": bench.language,
        "license": bench.manifest.get("license", ""),
        "source": bench.manifest.get("source", ""),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "doc_count": len(bench.doc_ids),
        "query_count": len(wanted),
        "qrel_count": len(qrels_rows),
        "doc_id_scheme": bench.manifest.get("doc_id_scheme", ""),
        "max_grade": bench.manifest.get("max_grade"),
        "evaluation": bench.manifest.get("evaluation", {}),
        "disclaimer": bench.manifest.get("disclaimer", ""),
        "sha256": {file: _sha256(target / file) for file in HASHED_FILES},
        "subset": {
            "of": bench.name,
            "parent_version": bench.version,
            "parent_corpus_sha256": bench.hashes.get("corpus.jsonl", ""),
            "qids": wanted,
            "reason": reason,
            "partition": "derived",
        },
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    summary = load_benchmark(target).summary()
    return {"path": str(target), "name": name, "qids": wanted,
            "summary": summary, "reused": False}


def list_subsets(out_root: str | Path = "eval/subsets") -> list[dict]:
    """列出已派生的子集；坏的目录保留并标 `error`，不静默跳过。"""
    root = Path(out_root)
    if not root.is_dir():
        return []
    items: list[dict] = []
    for path in sorted(p for p in root.iterdir() if p.is_dir()):
        if not (path / "manifest.json").is_file():
            continue
        try:
            bench = load_benchmark(path)
        except BenchmarkError as exc:
            items.append({"name": path.name, "path": str(path), "error": str(exc)})
            continue
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        items.append({
            **bench.summary(),
            "path": str(path),
            "of": (manifest.get("subset") or {}).get("of"),
            "qids": (manifest.get("subset") or {}).get("qids", []),
            "reason": (manifest.get("subset") or {}).get("reason", ""),
        })
    return items
