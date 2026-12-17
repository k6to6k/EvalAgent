"""98807-②A：撤『无 seed 统一阻塞』——keep_chunks 超出 seed 时改从同批次受控
语料构造（授权边界不变）；批次语料外仍拒绝。

口径：98727「seed=材料入口非边界」+ 98807 用户指示——已授权文档可用可追溯
TaskSpec 准备，不要求 S1 为每个新知识点补 seed；复用既有 _make_context 路径
最小扩展（fallback 到 reader.load_corpus 精确关联，不新建入口）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _chunk  # noqa: E402


def _seed_row(seed_id: str, chunk_ids: list[str]) -> dict:
    return {
        "seed_id": seed_id,
        "chunk_ids": chunk_ids,
        "domain": "insurance",
        "track": "PRIVATE",
        "scenario": "same_domain",
        "target_datasets": ["QA-D1"],
        "quality_score": 0.9,
        "sampled_at": "2026-11-18T00:00:00Z",
    }


import json  # noqa: E402
import tempfile  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    _make_context,
)


def _batch(root: Path) -> Path:
    d = root / "B-98807-fallback"
    d.mkdir(parents=True, exist_ok=True)
    in_seed = _chunk("ins-docA", "c1", "docA 种子内 chunk。产品A等待期九十天。", te=8)
    out_seed = _chunk("ins-docB", "c9", "docB 种子外 chunk。产品B等待期一百八十天。", ts=0, te=7)
    rows = [in_seed, out_seed]
    with open(d / "corpus.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for c in rows:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    with open(d / "seed_queue.jsonl", "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(_seed_row("SEED-000001", ["ins-docA#c1"]), ensure_ascii=False) + "\n")
    return d


def _spec(batch: Path, keep: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T-98807",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-98807-T",
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=25,
    )


def test_keep_beyond_seed_falls_back_to_batch_corpus(tmp_path) -> None:
    """keep 超出 seed 但在同批次受控语料 → 正常构造（保序），不要求补 seed。"""
    batch = _batch(tmp_path)
    ctx = _make_context(_spec(batch, ["ins-docB#c9", "ins-docA#c1"]))
    assert [c.chunk_id for c in ctx.chunks] == ["ins-docB#c9", "ins-docA#c1"], "按 spec 顺序"
    assert ctx.doc_ids == ["ins-docB", "ins-docA"]
    assert ctx.seed.seed_id == "SEED-000001"


def test_keep_outside_batch_corpus_still_rejected(tmp_path) -> None:
    """批次语料外 chunk → 拒绝（授权边界不扩大）。"""
    batch = _batch(tmp_path)
    try:
        _make_context(_spec(batch, ["ins-docX#c1"]))
    except ValueError as exc:
        assert "不属于 seed 也不在批次受控语料" in str(exc)
    else:
        raise AssertionError("批次外 keep 必须拒绝")


def test_keep_within_seed_unchanged(tmp_path) -> None:
    """seed 内 keep 行为不变（回归保护）。"""
    batch = _batch(tmp_path)
    ctx = _make_context(_spec(batch, ["ins-docA#c1"]))
    assert [c.chunk_id for c in ctx.chunks] == ["ins-docA#c1"]


def main() -> None:  # pragma: no cover - 手动运行入口
    with tempfile.TemporaryDirectory() as td:
        batch = _batch(Path(td))
        test_keep_beyond_seed_falls_back_to_batch_corpus(Path(td))
        assert batch is not None


if __name__ == "__main__":  # pragma: no cover
    main()
