"""s3_intake 闭环状态参数回归（需求 93634）：doc_mapping 填充映射、count_resolved 关闭计数阻塞。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _run_argv,
    _write_stubs,
)

from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake  # noqa: E402


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run_once(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "private_corpora"
    root.mkdir(exist_ok=True)
    batch = _make_private_batch(root, batch_id="B-2026-11-25")
    out = root / "s3_run"
    rc = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(_write_stubs(root)),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 0
    return out, batch


def _fake_mapping(root: Path, doc: str) -> Path:
    p = root / "path_mapping.json"
    p.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "doc_id": doc,
                        "in_corpus": True,
                        "original_relative_path": "产品资料卡片/示例.md",
                        "raw_sha256": "a" * 64,
                    },
                ]
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return p


# ① doc_mapping 提供 → 映射填充 + 阻塞关闭；count_resolved → 计数关闭
def test_mapping_and_count_resolved(tmp_path) -> None:
    out, batch = _run_once(tmp_path)
    cands = _jl(out / "candidates.jsonl")
    doc = cands[0]["trace"]["doc_ids"][0]
    mapping = _fake_mapping(out.parent, doc)
    m = build_s3_intake(
        out,
        batch_dir=batch,
        repo_root=Path(__file__).resolve().parents[2],
        doc_mapping=mapping,
        count_resolved=True,
    )
    idx = {r["doc_id"]: r for r in _jl(out / "s3_intake" / "evidence_index.jsonl")}
    assert idx[doc]["controlled_original_ref"] == {
        "original_relative_path": "产品资料卡片/示例.md",
        "original_file_sha256": "a" * 64,
    }
    cm = m["controlled_materials"]
    assert cm["doc_original_fingerprint_mapping_complete"] is True
    cr = m["count_reconciliation"]
    assert cr["resolved"] is True and "r1 冻结书面口径" in cr["authoritative_field"]
    blocking = set(m["blocking_findings"])
    assert "DOC_TO_ORIGINAL_SHA256_MAPPING_MISSING" not in blocking
    assert "DOCUMENT_COUNT_12_11_10_NOT_RECONCILED" not in blocking
    assert "NO_GENERATED_CANDIDATES" not in blocking  # 有候选
    # 93647 语义：组装检查通过 ≠ 正式接收就绪（stub 运行 is_test_output=true）
    assert m["assembly_checks_passed"] is True
    assert "FORMAL_INTAKE_NOT_READY_IS_TEST_OUTPUT" in blocking
    assert "S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT" in blocking
    assert m["ready_for_s3"] is False
    assert "assembly_checks_passed" in m["ready_for_s3_note"]


# ② 默认参数（不传 mapping/count）保持旧行为：两阻塞仍在
def test_defaults_keep_old_blockers(tmp_path) -> None:
    out, batch = _run_once(tmp_path)
    m = build_s3_intake(out, batch_dir=batch)
    blocking = set(m["blocking_findings"])
    assert "DOC_TO_ORIGINAL_SHA256_MAPPING_MISSING" in blocking
    assert "DOCUMENT_COUNT_12_11_10_NOT_RECONCILED" in blocking
    assert m["count_reconciliation"]["resolved"] is False
    idx = _jl(out / "s3_intake" / "evidence_index.jsonl")
    assert all(r["controlled_original_ref"] is None for r in idx)
