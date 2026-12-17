"""智能体接口测试的公共夹具：造 RUN / 快照 / 提案 / 基线包。

只用标准库与仓库内模块；不加载嵌入模型、不发 HTTP。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


def iso(offset_days: int = 0, *, base: datetime | None = None) -> str:
    moment = (base or datetime.now(timezone.utc).astimezone()).replace(microsecond=0)
    return (moment + timedelta(days=offset_days)).isoformat()


def metric(mid: str = "M1-02", value: float | None = 0.5, *, light: str = "yellow",
           target: float = 0.55, direction: str = ">=",
           ci: tuple[float | None, float | None] = (0.45, 0.55),
           name: str = "跨域检索 recall@5", n: int = 192) -> dict:
    return {
        "mid": mid, "name": name, "tier": "M1", "value": value, "n": n, "k": 5,
        "ci": {"low": ci[0], "high": ci[1], "method": "wilson"},
        "target": target, "direction": direction, "light": light,
        "light_reason": "测试", "na_reason": None if value is not None else "缺字段",
        "note": "",
    }


def make_run(run_id: str, at: str, metrics: list[dict], *, kb: str = "wiki_zh") -> dict:
    return {
        "run_id": run_id,
        "created_at": at,
        "kb": {"name": kb, "n_docs": 100, "n_chunks": 1000, "lang": "zh"},
        "dataset": {"path": f"kb/{kb}/qa.jsonl", "sha256": "b93ddff9b8", "n": 192},
        "system": {"name": "in-process", "retriever": "dense", "answer_mode": "extract",
                   "k_map": {"M1-02": 5}},
        "versions": {"embed_model": "bge-base-zh-v1.5", "dim": 768,
                     "chunk_size": 300, "probe_version": "1.0.0"},
        "n": 192,
        "counts": {"computed": len(metrics), "na": 0, "by_light": {}},
        "metrics": metrics,
        "observations": {},
    }


def write_run(directory: Path, run: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run['run_id']}.json"
    path.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    return path


def export(home: Path, runs: list[dict]) -> dict:
    from openkb_eval.report import snapshot

    runs_dir = home / "runs"
    for run in runs:
        write_run(runs_dir, run)
    return snapshot.export(runs_dir, home=home, source="runs")


def proposal_payload(*, metric_id: str = "M1-02", refs: list[str] | None = None,
                     target: float = 0.55, deadline: str = "") -> dict:
    payload = {
        "kb": "wiki_zh",
        "trigger": {
            "rule": "consecutive_decline",
            "metrics": [metric_id],
            "window": {"from": "2026-10-01T00:00:00+08:00",
                       "to": "2026-10-25T00:00:00+08:00"},
            "evidence_refs": refs or ["SNAP-20260101-0001", "CHG-20260101-0001"],
        },
        "root_cause": {"category": "data", "detail": "向量模型新旧版本混跑"},
        "confidence": "medium",
        "risk": "medium",
        "change": {
            "target": "config/embedding_version_check",
            "summary": "把版本一致性校验纳入每次快测",
            "rollback_plan": "恢复上一版配置并复测",
            "expected_outcome": {"metric_id": metric_id, "target": target},
        },
    }
    if deadline:
        payload["verification_deadline"] = deadline
    return payload


def make_benchmark(root: Path, *, name: str = "tiny", docs: int = 2,
                   queries: int = 2) -> Path:
    """写一个最小但合法的基线包；返回目录。"""
    root.mkdir(parents=True, exist_ok=True)
    doc_rows = [{"doc_id": f"d{i}", "title": f"t{i}", "text": f"正文 {i}"}
                for i in range(docs)]
    query_rows = [{"query_id": f"q{i}", "question": f"问题 {i}", "answerable": True,
                   "type": "fact"} for i in range(queries)]
    qrel_rows = [{"query_id": f"q{i}", "doc_id": f"d{i % docs}", "grade": 2}
                 for i in range(queries)]
    for filename, rows in (("corpus.jsonl", doc_rows), ("queries.jsonl", query_rows),
                           ("qrels.jsonl", qrel_rows)):
        with (root / filename).open("w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    hashes = {}
    for filename in ("corpus.jsonl", "queries.jsonl", "qrels.jsonl"):
        hashes[filename] = hashlib.sha256((root / filename).read_bytes()).hexdigest()
    manifest = {
        "name": name, "version": "1.0.0", "title": "测试集", "language": "zh",
        "license": "test", "source": "test",
        "doc_count": docs, "query_count": queries, "qrel_count": queries,
        "sha256": hashes,
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False),
                                        encoding="utf-8")
    return root
