"""99260：门禁空 answer_points 校验回归——两边都空不允许通过。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import (  # noqa: E402
    check_facts_sync,
    package_with_gate,
    unified_export,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256  # noqa: E402


def test_both_empty_answer_points_blocks(tmp_path) -> None:
    """candidate 与 bindings 均为空 answer_points → 违规（不允许一致但都空）。"""
    d = tmp_path / "QAD1-EMPTY"
    d.mkdir()
    c = {"case_id": "QAD1-EMPTY", "question": "空要点测试？", "paraphrases": ["改写"],
         "gold_spans": [{"doc_id": "d", "span": "证据"}], "gold_doc_ids": ["d"],
         "answer_points": [], "digest_sha256": digest_spec_sha256(
             unit_id="QAD1-EMPTY", unit_revision="r1", question="空要点测试？",
             gold_doc_ids=["d"], answer_points=[], gold_spans=["证据"],
             paraphrases=["改写"]), "metadata": {"unit_revision": "r1"}}
    (d / "candidate.json").write_text(json.dumps(c, ensure_ascii=False) + "\n", encoding="utf-8")
    (d / "answer_points_with_bindings.json").write_text(
        json.dumps({"case_id": "QAD1-EMPTY", "rows": []}) + "\n", encoding="utf-8")
    v = check_facts_sync(tmp_path)
    assert any("双空" in x for x in v), "两边都空应被检出"


def test_both_empty_package_blocked(tmp_path) -> None:
    """两边都空时打包入口也阻止。"""
    d = tmp_path / "stage" / "QAD1-EMPTY"
    d.mkdir(parents=True)
    c = {"case_id": "QAD1-EMPTY", "question": "空要点？", "paraphrases": ["改写"],
         "gold_spans": [{"doc_id": "d", "span": "证据"}], "gold_doc_ids": ["d"],
         "answer_points": [],
         "digest_sha256": digest_spec_sha256(
             unit_id="QAD1-EMPTY", unit_revision="r1", question="空要点？",
             gold_doc_ids=["d"], answer_points=[], gold_spans=["证据"],
             paraphrases=["改写"]),
         "metadata": {"unit_revision": "r1"}}
    (d / "candidate.json").write_text(json.dumps(c, ensure_ascii=False) + "\n", encoding="utf-8")
    (d / "answer_points_with_bindings.json").write_text(
        json.dumps({"case_id": "QAD1-EMPTY", "rows": []}) + "\n", encoding="utf-8")
    # SHA256SUMS
    lines = []
    for p in sorted((tmp_path / "stage").rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(tmp_path / 'stage')}")
    (tmp_path / "stage" / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = tmp_path / "blocked.zip"
    assert package_with_gate(tmp_path / "stage", out) is False
    assert not out.exists()


def test_nonempty_answer_points_still_passes(tmp_path) -> None:
    """非空 answer_points（≥1 条）→ 正常通过。"""
    case = {"case_id": "QAD1-OK", "question": "正常测试？",
            "paraphrases": ["改写"], "gold_spans": [{"doc_id": "d", "span": "证据"}],
            "gold_doc_ids": ["d"], "relevance_grades": [], "metadata": {}}
    aps = [{"point": "要点一", "unit_id": "e1"}]
    chunks = [{"chunk_id": "d#c1", "text": "证据", "doc_id": "d"}]
    unified_export(case, aps, chunks, unit_revision="r1", out_dir=tmp_path / "stage" / "QAD1-OK")
    lines = []
    for p in sorted((tmp_path / "stage").rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(tmp_path / 'stage')}")
    (tmp_path / "stage" / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    v = check_facts_sync(tmp_path / "stage")
    assert v == [], f"非空应通过: {v}"
