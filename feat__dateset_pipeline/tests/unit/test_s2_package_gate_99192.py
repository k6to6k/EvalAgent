"""99158-③：打包入口级验证——真实打包函数（package_with_gate）失败/成功用例。

模块单测（test_s2_delivery_integrity_99158）不能替代本入口接入证据：
本文件验证的是正式打包函数在真实目录上的行为。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import (  # noqa: E402
    package_with_gate,
    unified_export,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256  # noqa: E402


def _sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _mk_stage(tmp: Path, cid: str = "QAD1-OK") -> Path:
    case = {
        "case_id": cid,
        "question": "测试题面？",
        "paraphrases": ["改写一", "改写二"],
        "gold_spans": [{"doc_id": "doc-1", "span": "证据原文"}],
        "gold_doc_ids": ["doc-1"],
        "relevance_grades": [],
        "metadata": {},
    }
    aps = [{"point": "要点一", "unit_id": "e00001", "doc_id": "doc-1", "chunk_id": "doc-1#c1",
            "evidence_span": "证据原文", "char_start": 0, "char_end": 4}]
    chunks = [{"chunk_id": "doc-1#c1", "text": "证据原文", "doc_id": "doc-1"}]
    unified_export(case, aps, chunks, unit_revision="r1", out_dir=tmp / cid)
    lines = []
    for p in sorted(tmp.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(tmp)}")
    (tmp / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp


def test_gate_pass_produces_zip(tmp_path) -> None:
    """正常内容 → 打包成功产生 ZIP。"""
    stage = _mk_stage(tmp_path / "stage")
    out = tmp_path / "ok.zip"
    assert package_with_gate(stage, out) is True
    assert out.exists() and out.stat().st_size > 0


def test_gate_fail_no_zip_produced(tmp_path) -> None:
    """篡改 candidate 后 sha 不一致 → 打包失败，无新 ZIP，旧包不受影响。"""
    stage = _mk_stage(tmp_path / "stage")
    # 篡改文件（不更新 SHA256SUMS）
    (stage / "QAD1-OK" / "candidate.json").write_text("{}\n", encoding="utf-8")
    # 先建一个"旧包"
    old_zip = tmp_path / "old.zip"
    old_zip.write_bytes(b"old content")
    out = tmp_path / "new.zip"
    assert package_with_gate(stage, out) is False
    assert not out.exists(), "门禁失败不应产生新 ZIP"
    assert old_zip.read_bytes() == b"old content", "旧包不受影响"


def test_gate_fail_wrong_digest_no_zip(tmp_path) -> None:
    """终态摘要错位 → 打包失败，无 ZIP。"""
    stage = _mk_stage(tmp_path / "stage")
    c = json.loads((stage / "QAD1-OK" / "candidate.json").read_text(encoding="utf-8"))
    c["digest_sha256"] = "0" * 64  # 故意错的摘要
    (stage / "QAD1-OK" / "candidate.json").write_text(
        json.dumps(c, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    # 更新 SHA256SUMS（使 sha 检查通过——隔离摘要错位测试）
    lines = []
    for p in sorted(stage.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage)}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / "new.zip"
    assert package_with_gate(stage, out) is False
    assert not out.exists()


def test_gate_fail_facts_fork_no_zip(tmp_path) -> None:
    """facts 分叉（candidate 3 条 vs bindings 2 条）→ 打包失败。"""
    stage = _mk_stage(tmp_path / "stage")
    c = json.loads((stage / "QAD1-OK" / "candidate.json").read_text(encoding="utf-8"))
    c["answer_points"] = ["要点一", "要点二", "要点三"]
    # 重新计算正确 digest（隔离 facts 分叉测试）
    c["digest_sha256"] = digest_spec_sha256(
        unit_id="QAD1-OK",
        unit_revision="r1",
        question=c["question"],
        gold_doc_ids=c["gold_doc_ids"],
        answer_points=c["answer_points"],
        gold_spans=[g["span"] for g in c["gold_spans"]],
        paraphrases=c["paraphrases"],
    )
    (stage / "QAD1-OK" / "candidate.json").write_text(
        json.dumps(c, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    lines = []
    for p in sorted(stage.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage)}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / "new.zip"
    assert package_with_gate(stage, out) is False
    assert not out.exists()


def test_gate_fail_missing_manifest_path_no_zip(tmp_path) -> None:
    """清单路径不存在 → 打包失败。"""
    stage = _mk_stage(tmp_path / "stage")
    manifest = {"files": ["exists.json", "not_exists/QAD2-0001/candidates.jsonl"]}
    (stage / "exists.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "new.zip"
    assert package_with_gate(stage, out, manifest) is False
    assert not out.exists()


def test_gate_revised_candidate_passes(tmp_path) -> None:
    """修订候选（r2 + 正确 digest + 同源 facts）→ 打包成功。"""
    case = {
        "case_id": "QAD1-REV",
        "question": "修订后题面？",
        "paraphrases": ["改写X", "改写Y"],
        "gold_spans": [{"doc_id": "doc-2", "span": "修订后 span"}],
        "gold_doc_ids": ["doc-2"],
        "relevance_grades": [],
        "metadata": {},
    }
    aps = [
        {"point": "修订后要点A", "unit_id": "e00001", "doc_id": "doc-2", "chunk_id": "doc-2#c1", "evidence_span": "修订后 span", "char_start": 0, "char_end": 5},
        {"point": "修订后要点B", "unit_id": "e00002", "doc_id": "doc-2", "chunk_id": "doc-2#c1", "evidence_span": "修订后 span", "char_start": 0, "char_end": 5},
    ]
    chunks = [{"chunk_id": "doc-2#c1", "text": "修订后 span", "doc_id": "doc-2"}]
    unified_export(case, aps, chunks, unit_revision="r2", out_dir=tmp_path / "stage" / "QAD1-REV")
    lines = []
    for p in sorted((tmp_path / "stage").rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(
                f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(tmp_path / 'stage')}"
            )
    (tmp_path / "stage" / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / "rev.zip"
    assert package_with_gate(tmp_path / "stage", out) is True
    assert out.exists()


def test_unified_export_same_source(tmp_path) -> None:
    """unified_export 产生的三文件来自同一最终对象——digest 可从任一文件复算。"""
    case = {
        "case_id": "QAD1-SRC",
        "question": "同源测试？",
        "paraphrases": ["改写A"],
        "gold_spans": [{"doc_id": "d", "span": "span原文"}],
        "gold_doc_ids": ["d"],
        "relevance_grades": [],
        "metadata": {},
    }
    aps = [{"point": "同源要点", "unit_id": "e1", "doc_id": "doc-y", "chunk_id": "doc-y#c1", "evidence_span": "同源要点原文", "char_start": 0, "char_end": 5}]
    chunks = [{"chunk_id": "d#c1", "text": "span原文", "doc_id": "d"}]
    files = unified_export(case, aps, chunks, unit_revision="r1", out_dir=tmp_path / "SRC")
    # 从 candidate.json 读取并独立复算
    c = json.loads((tmp_path / "SRC" / "candidate.json").read_text(encoding="utf-8"))
    computed = digest_spec_sha256(
        unit_id="QAD1-SRC",
        unit_revision="r1",
        question=c["question"],
        gold_doc_ids=c["gold_doc_ids"],
        answer_points=c["answer_points"],
        gold_spans=[g["span"] for g in c["gold_spans"]],
        paraphrases=c["paraphrases"],
    )
    assert computed == c["digest_sha256"], "同源导出 digest 应可独立复算"
    # 从 answer_points_with_bindings.json 读取并复算
    aps2 = json.loads(
        (tmp_path / "SRC" / "answer_points_with_bindings.json").read_text(encoding="utf-8")
    )
    pts = [r["point"] for r in aps2["rows"]]
    computed2 = digest_spec_sha256(
        unit_id="QAD1-SRC",
        unit_revision="r1",
        question=c["question"],
        gold_doc_ids=c["gold_doc_ids"],
        answer_points=pts,
        gold_spans=[g["span"] for g in c["gold_spans"]],
        paraphrases=c["paraphrases"],
    )
    assert computed2 == c["digest_sha256"], "从 bindings 文件复算应一致"
    assert len(files) == 3
