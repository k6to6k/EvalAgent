"""99158：交付完整性硬门禁回归——用 S3 复核发现的三类真实缺陷做正反回归。

反例（必须阻止打包）：98798 六路径错误 / 0054~0056 摘要登记错位 / 修订后 facts 未同步。
正例（必须通过）：正常原始候选与修订候选。离线零网络。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import (  # noqa: E402
    check_canonical_recompute,
    check_facts_sync,
    check_file_shas,
    check_manifest_paths,
    pre_package_gate,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256  # noqa: E402


def _sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _mk_candidate(
    dir_: Path,
    cid: str = "QAD1-TEST",
    question: str = "测试题面？",
    aps: list[str] | None = None,
    spans: list[str] | None = None,
    paraphrases: list[str] | None = None,
    digest: str | None = None,
    aps_bindings_n: int | None = None,
) -> None:
    dir_.mkdir(parents=True, exist_ok=True)
    aps = aps or ["要点一"]
    spans = spans or ["证据 span 原文"]
    paraphrases = paraphrases or ["改写一", "改写二"]
    d = digest or digest_spec_sha256(
        unit_id=cid,
        unit_revision="r1",
        question=question,
        gold_doc_ids=["doc-1"],
        answer_points=aps,
        gold_spans=spans,
        paraphrases=paraphrases,
    )
    c = {
        "case_id": cid,
        "question": question,
        "paraphrases": paraphrases,
        "gold_spans": [{"doc_id": "doc-1", "span": s} for s in spans],
        "gold_doc_ids": ["doc-1"],
        "answer_points": aps,
        "digest_sha256": d,
        "metadata": {"unit_revision": "r1"},
    }
    (dir_ / "candidate.json").write_text(json.dumps(c, ensure_ascii=False) + "\n", encoding="utf-8")
    n = aps_bindings_n if aps_bindings_n is not None else len(aps)
    rows = [{"point": aps[i] if i < len(aps) else "多出", "unit_id": f"e0000{i}",
                 "doc_id": "doc-x", "chunk_id": "doc-x#c1", "evidence_span": aps[i][:12],
                 "char_start": 0, "char_end": len(aps[i]) if i < len(aps) else 2} for i in range(n)]
    (dir_ / "answer_points_with_bindings.json").write_text(
        json.dumps({"case_id": cid, "rows": rows}) + "\n", encoding="utf-8"
    )


def _mk_sums(stage: Path) -> None:
    lines = []
    for p in sorted(stage.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS.txt":
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage)}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ==================== 反例：98798 六路径错误 ====================


def test_missing_manifest_path_blocks(tmp_path) -> None:
    """清单中列出但不存在的路径→违规。"""
    manifest = {"files": ["exists.json", "identity_corrected/QAD2-0001/candidates.jsonl"]}
    (tmp_path / "exists.json").write_text("{}", encoding="utf-8")
    v = check_manifest_paths(tmp_path, manifest)
    assert any("identity_corrected" in x for x in v), "缺失路径应被检出"


# ==================== 反例：0054 摘要登记错位 ====================


def test_wrong_digest_blocks(tmp_path) -> None:
    """登记 digest 与实际内容复算不一致→违规。"""
    _mk_candidate(tmp_path / "QAD1-TEST", digest="0" * 64)  # 故意错的登记值
    v = check_canonical_recompute(tmp_path)
    assert any("canonical 不一致" in x for x in v), "摘要错位应被检出"


# ==================== 反例：修订后 facts 未同步 ====================


def test_facts_out_of_sync_blocks(tmp_path) -> None:
    """candidate answer_points 与 bindings rows 数不一致→违规。"""
    _mk_candidate(
        tmp_path / "QAD1-TEST", aps=["要点一", "要点二", "要点三"], aps_bindings_n=2
    )  # bindings 少一条
    v = check_facts_sync(tmp_path)
    assert any("facts 未同步" in x for x in v), "facts 不同步应被检出"


# ==================== 正例：正常原始候选 ====================


def test_normal_candidate_passes(tmp_path) -> None:
    """正确候选+一致 sha+一致 canonical+同步 facts→零违规。"""
    _mk_candidate(tmp_path / "QAD1-OK")
    _mk_sums(tmp_path)
    manifest = {
        "files": [
            "QAD1-OK/candidate.json",
            "QAD1-OK/answer_points_with_bindings.json",
            "SHA256SUMS.txt",
        ]
    }
    v = pre_package_gate(tmp_path, manifest)
    assert v == [], f"正常候选不应有违规: {v}"


# ==================== 正例：修订候选（r2） ====================


def test_revised_candidate_passes(tmp_path) -> None:
    """修订候选（r2+正确 digest+同步 facts）→零违规。"""
    aps = ["修订后要点A", "修订后要点B"]
    d = digest_spec_sha256(
        unit_id="QAD1-REV",
        unit_revision="r2",
        question="修订后题面？",
        gold_doc_ids=["doc-2"],
        answer_points=aps,
        gold_spans=["修订后 span"],
        paraphrases=["改写X", "改写Y"],
    )
    _mk_candidate(
        tmp_path / "QAD1-REV",
        cid="QAD1-REV",
        question="修订后题面？",
        aps=aps,
        spans=["修订后 span"],
        paraphrases=["改写X", "改写Y"],
        digest=d,
    )
    (tmp_path / "QAD1-REV" / "candidate.json").write_text(
        json.dumps(
            {
                "case_id": "QAD1-REV",
                "question": "修订后题面？",
                "paraphrases": ["改写X", "改写Y"],
                "gold_spans": [{"doc_id": "doc-2", "span": "修订后 span"}],
                "gold_doc_ids": ["doc-2"],
                "answer_points": aps,
                "digest_sha256": d,
                "metadata": {"unit_revision": "r2"},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "QAD1-REV" / "answer_points_with_bindings.json").write_text(
        json.dumps(
            {
                "case_id": "QAD1-REV",
                "rows": [{"point": a, "unit_id": f"e0000{i}", "doc_id": "doc-x", "chunk_id": "doc-x#c1",
                          "evidence_span": a[:12], "char_start": 0, "char_end": len(a)} for i, a in enumerate(aps)],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _mk_sums(tmp_path)
    v = pre_package_gate(tmp_path)
    assert v == [], f"修订候选不应有违规: {v}"


# ==================== 正例：SHA 不一致检测 ====================


def test_sha_mismatch_blocks(tmp_path) -> None:
    """文件内容变更后未更新 SHA256SUMS→违规。"""
    _mk_candidate(tmp_path / "QAD1-TEST")
    _mk_sums(tmp_path)
    # 变更文件内容
    (tmp_path / "QAD1-TEST" / "candidate.json").write_text("{}\n", encoding="utf-8")
    v = check_file_shas(tmp_path)
    assert any("sha 不一致" in x for x in v), "文件篡改应被检出"
