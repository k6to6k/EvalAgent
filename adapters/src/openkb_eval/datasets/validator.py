"""公共基线集（BEIR 式）：语料 + 题目 + qrels 一起发行。

为什么要有这一层：知识库数据集只能测"它自己那个库"；换一个库，gold 文档不在索引里，
指标会变成假 0。公共基线集反过来——**语料随题发行**，任何被测系统先把同一份语料索引一遍，
再回答同一批题，比的是系统而不是语料。

目录约定（`benchmarks/<name>/`）：

    manifest.json     名称、版本、许可、语料/题目/qrels 的 sha256、统计量、评测参数
    corpus.jsonl      {"doc_id", "title", "text", "url"?}
    queries.jsonl     {"query_id", "question", "answerable", "type"}
    qrels.jsonl       {"query_id", "doc_id", "grade"}   grade≥2 才算相关（对齐设计 §3.2）

本模块只做加载与校验：文件齐全、sha256 指纹、qrels 指向、id 唯一。**不导入 openkb**——
把语料变成知识库是被测方/工具链的事（见 `openkb/benchkb.py` 与 `scripts/bench_build_kb.py`）。

指标口径（与 BEIR / 设计 §3.2 对齐）：

  * 检索结果先按 `doc_id` 去重，同文档保留最早 rank，再截到 k；
  * `recall@k = |top-k ∩ gold| / |gold|`；
  * `ndcg@k = DCG@k / IDCG@k`，增益取 `2^grade - 1`（grade≥2 为相关，与设计一致）；
  * `mrr@k`、`hit@k` 为辅助诊断；
  * 均值附 95% bootstrap 置信区间（固定种子，可复现）。

适用性门（防止把"题不对库"算成系统差）：

  * 所有查询返回的文档里，属于本基准语料的占比 < 50% → `corpus_mismatch`，拒绝打分；
  * 一条都没返回 → `no_results`；
  * 通过才输出指标。报告里始终带 `corpus_overlap`，让人能自己判断。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

BENCH_FILES = ("manifest.json", "corpus.jsonl", "queries.jsonl", "qrels.jsonl")
# manifest 记录的是另外三个文件的指纹（manifest 不能记录自己的哈希）
HASHED_FILES = ("corpus.jsonl", "queries.jsonl", "qrels.jsonl")
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]+")


class BenchmarkError(ValueError):
    """基线包不合法（缺文件、指纹不符、qrels 指向不存在的文档等）。"""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BenchmarkError(f"{path.name} 第 {i} 行不是合法 JSON：{exc}") from exc
            if not isinstance(row, dict):
                raise BenchmarkError(f"{path.name} 第 {i} 行必须是对象")
            rows.append(row)
    return rows


@dataclass(frozen=True)
class Query:
    query_id: str
    question: str
    answerable: bool = True
    type: str = ""


@dataclass(frozen=True)
class Qrel:
    query_id: str
    doc_id: str
    grade: int


@dataclass
class Benchmark:
    root: Path
    manifest: dict
    queries: list[Query]
    qrels: dict[str, list[Qrel]]
    doc_ids: set[str]
    hashes: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------ 元信息
    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.root.name)

    @property
    def version(self) -> str:
        return str(self.manifest.get("version") or "0")

    @property
    def language(self) -> str:
        return str(self.manifest.get("language") or "")

    def gold(self, query_id: str) -> dict[str, int]:
        """query_id -> {doc_id: grade}（只保留 grade≥2，对齐设计的相关性口径）。"""
        return {q.doc_id: q.grade for q in self.qrels.get(query_id, []) if q.grade >= 2}

    def summary(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "title": self.manifest.get("title", ""),
            "language": self.language,
            "license": self.manifest.get("license", ""),
            "source": self.manifest.get("source", ""),
            "doc_count": len(self.doc_ids),
            "query_count": len(self.queries),
            "qrel_count": sum(len(v) for v in self.qrels.values()),
            "corpus_sha256": self.hashes.get("corpus.jsonl", ""),
            "qrels_sha256": self.hashes.get("qrels.jsonl", ""),
            "disclaimer": self.manifest.get("disclaimer", ""),
        }

    # ------------------------------------------------------------ 校验
    def validate(self, *, check_hashes: bool = True) -> list[str]:
        """返回问题列表；空列表表示通过。哈希不符直接抛 BenchmarkError。"""
        problems: list[str] = []
        ids = [q.query_id for q in self.queries]
        if len(ids) != len(set(ids)):
            problems.append("query_id 有重复")
        if not self.queries:
            problems.append("queries.jsonl 为空")
        if not self.doc_ids:
            problems.append("corpus.jsonl 为空")

        for q in self.queries:
            gold = self.qrels.get(q.query_id, [])
            if q.answerable and not gold:
                problems.append(f"{q.query_id} 是可答题但没有 qrel")
            for rel in gold:
                if rel.doc_id not in self.doc_ids:
                    problems.append(f"{q.query_id} 的 qrel 指向不存在的文档 {rel.doc_id}")
                if rel.grade < 0:
                    problems.append(f"{q.query_id} 的 grade 不能为负")

        unknown = set(self.qrels) - set(ids)
        if unknown:
            problems.append(f"qrels 含未知 query_id：{sorted(unknown)[:5]}")
        if not any(r.grade >= 2 for rows in self.qrels.values() for r in rows):
            problems.append("没有任何 grade≥2 的相关文档，recall 无从计算")

        for name in HASHED_FILES:
            expected = str((self.manifest.get("sha256") or {}).get(name) or "")
            if not expected:
                problems.append(f"manifest 缺 {name} 的 sha256")
            elif check_hashes and expected != self.hashes.get(name):
                raise BenchmarkError(
                    f"{name} 指纹不符：manifest 记录 {expected[:12]}…，实际 {self.hashes.get(name, '')[:12]}…"
                    "（文件被改过或 manifest 未重新生成）")

        doc_count = self.manifest.get("doc_count")
        if doc_count is not None and int(doc_count) != len(self.doc_ids):
            problems.append(f"manifest.doc_count={doc_count}，实际 {len(self.doc_ids)}")
        query_count = self.manifest.get("query_count")
        if query_count is not None and int(query_count) != len(self.queries):
            problems.append(f"manifest.query_count={query_count}，实际 {len(self.queries)}")
        return problems


def load_benchmark(path: str | Path, *, check_hashes: bool = True) -> Benchmark:
    root = Path(path)
    if not root.is_dir():
        raise BenchmarkError(f"基线目录不存在：{root}")
    missing = [n for n in BENCH_FILES if not (root / n).is_file()]
    if missing:
        raise BenchmarkError(f"{root} 缺文件：{', '.join(missing)}")

    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise BenchmarkError("manifest.json 必须是对象")
    if not isinstance(manifest.get("sha256"), dict):
        raise BenchmarkError("manifest.json 缺 sha256 对象（corpus/queries/qrels 三份指纹）")

    doc_ids: set[str] = set()
    with (root / "corpus.jsonl").open("r", encoding="utf-8") as f:
        for i, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BenchmarkError(f"corpus.jsonl 第 {i} 行不是合法 JSON：{exc}") from exc
            if not isinstance(row, dict):
                raise BenchmarkError(f"corpus.jsonl 第 {i} 行必须是对象")
            doc_id = str(row.get("doc_id") or "").strip()
            if not doc_id:
                raise BenchmarkError(f"corpus.jsonl 第 {i} 行缺 doc_id")
            if doc_id in doc_ids:
                raise BenchmarkError(f"corpus.jsonl 有重复 doc_id：{doc_id}")
            if not str(row.get("text") or "").strip():
                raise BenchmarkError(f"corpus.jsonl 第 {i} 行（{doc_id}）正文为空")
            doc_ids.add(doc_id)
    if not doc_ids:
        raise BenchmarkError("corpus.jsonl 为空")

    queries: list[Query] = []
    for i, row in enumerate(_read_jsonl(root / "queries.jsonl"), start=1):
        qid = str(row.get("query_id") or row.get("qid") or "").strip()
        question = str(row.get("question") or "").strip()
        if not qid or not question:
            raise BenchmarkError(f"queries.jsonl 第 {i} 行缺 query_id / question")
        queries.append(Query(
            query_id=qid,
            question=question,
            answerable=bool(row.get("answerable", True)),
            type=str(row.get("type") or ""),
        ))

    qrels: dict[str, list[Qrel]] = {}
    for i, row in enumerate(_read_jsonl(root / "qrels.jsonl"), start=1):
        qid = str(row.get("query_id") or "").strip()
        doc_id = str(row.get("doc_id") or "").strip()
        if not qid or not doc_id:
            raise BenchmarkError(f"qrels.jsonl 第 {i} 行缺 query_id / doc_id")
        try:
            grade = int(row.get("grade", 1))
        except (TypeError, ValueError) as exc:
            raise BenchmarkError(f"qrels.jsonl 第 {i} 行 grade 不是整数") from exc
        if any(existing.doc_id == doc_id for existing in qrels.get(qid, [])):
            raise BenchmarkError(f"qrels.jsonl 有重复项：{qid} × {doc_id}")
        qrels.setdefault(qid, []).append(Qrel(qid, doc_id, grade))

    hashes = {name: _sha256(root / name) for name in HASHED_FILES}
    bench = Benchmark(root=root, manifest=manifest, queries=queries,
                      qrels=qrels, doc_ids=doc_ids, hashes=hashes)
    problems = bench.validate(check_hashes=check_hashes)
    if problems:
        raise BenchmarkError("；".join(problems))
    return bench


# ---------------------------------------------------------------- 指标
