"""99817：真实事故拦截回归——空占位/无chunk/空要点/分叉/说明代替候选。

覆盖 99817 三类新门禁：
⑤ check_source_chunks：空占位、chunks 空数组、sha 不一致、span 不可定位；
⑥ check_answer_fields：answer_points 空、gold_answer 空/待确认、数量分叉、
   citations 与 key_facts 分叉；
⑦ check_revision_manifest：清单项无候选对象、摘要与候选复算不一致。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from openkb_eval.datasets.builder.s2_generate.delivery_integrity import (
    check_answer_fields,
    check_revision_manifest,
    check_source_chunks,
    pre_package_gate,
)

CHUNK_TEXT = "第四十五条 城市公共交通企业应当…（完整正文）承运人应当在规定时限内保留车票信息。"
SPAN = "承运人应当在规定时限内保留车票信息。"


def _write_case(root: Path, cid: str, *, chunks, spans, answer_points, gold_answer="答案",
                key_facts=None, required_citations=None, bindings=None):
    d = root / cid
    d.mkdir(parents=True, exist_ok=True)
    (d / "evidence_and_snapshot.json").write_text(
        json.dumps({"case_id": cid, "chunks": chunks}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    (d / "candidate.json").write_text(
        json.dumps({"case_id": cid, "question": "Q", "gold_answer": gold_answer,
                     "answer_points": answer_points, "key_facts": key_facts,
                     "required_citations": required_citations,
                     "gold_spans": [{"doc_id": "d", "span": s} for s in spans]},
                    ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    (d / "answer_points_with_bindings.json").write_text(
        json.dumps({"case_id": cid, "rows": bindings if bindings is not None else
                     [{"point": p} for p in answer_points]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n")


def test_empty_placeholder_chunk_blocked(tmp_path):
    _write_case(tmp_path, "QAD5-0008",
                 chunks=[{"chunk_id": "d#c1", "text": "", "sha_note": "见 run 目录"}],
                 spans=[SPAN], answer_points=["要点"])
    v = check_source_chunks(tmp_path)
    assert any("源chunk正文为空占位" in x for x in v), v


def test_empty_chunks_array_blocked(tmp_path):
    _write_case(tmp_path, "QAD5-0012", chunks=[], spans=[SPAN], answer_points=["要点"])
    v = check_source_chunks(tmp_path)
    assert any("源chunks为空数组" in x for x in v), v


def test_sha_mismatch_blocked(tmp_path):
    import hashlib
    _write_case(tmp_path, "C1",
                 chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT,
                           "text_sha256": hashlib.sha256(b"other").hexdigest()}],
                 spans=[SPAN], answer_points=["要点"])
    v = check_source_chunks(tmp_path)
    assert any("sha与正文不一致" in x for x in v), v


def test_span_not_locatable_blocked(tmp_path):
    _write_case(tmp_path, "C2", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=["不存在于随包源文的证据句。"], answer_points=["要点"])
    v = check_source_chunks(tmp_path)
    assert any("gold span 不在随包源文" in x for x in v), v
    # binding span 同样拦截
    _write_case(tmp_path, "C2b", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=[SPAN], answer_points=["要点"],
                 bindings=[{"point": "要点", "evidence_span": "不在源文中的binding。"}])
    v2 = check_source_chunks(tmp_path)
    assert any("binding span 不在随包源文" in x for x in v2), v2


def test_empty_answer_points_and_pending_gold_blocked(tmp_path):
    _write_case(tmp_path, "D2X", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=[SPAN], answer_points=[], gold_answer="")
    v = check_answer_fields(tmp_path)
    assert any("answer_points 为空" in x for x in v), v
    assert any("gold_answer 存在但为空" in x for x in v), v
    _write_case(tmp_path, "D2Y", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=[SPAN], answer_points=["要点"], gold_answer="第55条主体待S3确认")
    v2 = check_answer_fields(tmp_path)
    assert any("待确认" in x for x in v2), v2


def test_cross_field_divergence_blocked(tmp_path):
    _write_case(tmp_path, "Q5X", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=[SPAN], answer_points=["新口径要点"],
                 key_facts=["新口径要点", "第二要点"],
                 required_citations=[{"fact": "旧口径主体推断"}])
    v = check_answer_fields(tmp_path)
    assert any("数量分叉" in x or "分叉" in x for x in v), v


def test_revision_manifest_requires_candidate(tmp_path):
    (tmp_path / "变更清单_x.json").write_text(
        json.dumps({"changes": [{"case_id": "QAD1-0051", "action": "span 收窄→r3",
                                  "r2_digest": "deadbeef"}]}, ensure_ascii=False) + "\n",
        encoding="utf-8", newline="\n")
    v = check_revision_manifest(tmp_path)
    assert any("无对应候选对象" in x for x in v), v
    # 摘要与候选不一致
    _write_case(tmp_path, "QAD1-0051", chunks=[{"chunk_id": "d#c1", "text": CHUNK_TEXT}],
                 spans=[SPAN], answer_points=["要点"])
    v2 = check_revision_manifest(tmp_path)
    assert any("复算不一致" in x for x in v2), v2


def test_pre_package_gate_aggregates_all(tmp_path):
    _write_case(tmp_path, "QAD5-0008",
                 chunks=[{"chunk_id": "d#c1", "text": ""}], spans=[SPAN], answer_points=[])
    v = pre_package_gate(tmp_path)
    assert any("源chunk正文为空占位" in x for x in v)
    assert any("answer_points 为空" in x for x in v)
