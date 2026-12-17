"""S3 intake 适配器边界收紧回归（需求 93172）：零模型调用。

覆盖：①脱敏不再仅靠"无密钥值"——白名单裁剪剔除 raw_response（响应原文）与
请求正文形态、超长值拒收、受控语料特征切片拒收；②受控调用记录（含响应原文，
仅受控根）与可分享记录在 manifest 显式区分；③unit_revision 默认 r1 仅适用新题：
修订存档（candidates_rN）存在而当前版本未提升 → STALE_UNIT_REVISION 阻塞。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _run_argv,
    _write_stubs,
)

from openkb_eval.datasets.builder.s2_generate.s3_intake import (  # noqa: E402
    assert_shareable_call,
    build_s3_intake,
    sanitize_call_record,
)


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run_once(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "private_corpora"
    root.mkdir(exist_ok=True)
    batch = _make_private_batch(root, batch_id="B-2026-11-25")
    out = root / "s3_run"
    stubs = _write_stubs(root)
    rc = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 0
    return out, batch


# ① sanitized：raw_response（响应原文）被剔除；白名单字段保留；受控版仍在受控根
def test_sanitized_drops_raw_response_and_marks_controlled(tmp_path) -> None:
    out, batch = _run_once(tmp_path)
    manifest = build_s3_intake(out, batch_dir=batch, repo_root=Path(__file__).resolve().parents[2])
    sanitized = _jl(out / "s3_intake" / "provider_calls_sanitized.jsonl")
    assert len(sanitized) == 3
    for rec in sanitized:
        assert "raw_response" not in rec, "响应原文不得进入可分享记录"
        assert "prompt" not in rec
        for key in ("run_id", "batch_id", "seed_id", "finish_reason", "usage"):
            assert key in rec, key
    # 受控完整版保留在受控根 run 目录（含 raw_response），且 manifest 显式区分
    full = _jl(out / "provider_calls.jsonl")
    assert all("raw_response" in r for r in full)
    cm = manifest["controlled_materials"]
    assert cm["provider_calls_full_controlled_only"].endswith("provider_calls.jsonl")
    assert "仅受控根" in cm["provider_calls_full_note"]
    for f in manifest["files"]:
        assert f["shareable"] is True  # 五件套本身可分享；受控完整版不在此列


# ② 可分享断言负例：超长值 / 语料特征片段 / 禁带键
def test_shareable_assertion_negative_cases() -> None:
    long_val = {"model_configured": "x" * 300}
    with pytest.raises(ValueError, match="值超长"):
        assert_shareable_call(json.dumps(long_val), "t")
    with pytest.raises(ValueError, match="禁带键"):
        assert_shareable_call(json.dumps({"raw_response": "ok"}), "t")
    with pytest.raises(ValueError, match="受控语料特征片段"):
        assert_shareable_call(
            json.dumps(
                {"model_reported": "x", "note": "等待期一百八十天基本保额"},
                ensure_ascii=False,
            ),
            "t",
            corpus_needles=["等待期一百八十天基本保额"],
        )
    # 白名单裁剪：完整记录 → 无 raw_response
    trimmed = sanitize_call_record(
        {
            "batch_id": "B",
            "run_id": "r",
            "seed_id": "s",
            "raw_response": "SECRET-TEXT",
            "finish_reason": "stop",
            "usage": {"total_tokens": 1},
        }
    )
    assert "raw_response" not in trimmed and trimmed["finish_reason"] == "stop"


# ③ unit_revision 收紧：修订存档存在而当前候选仍默认 r1 → STALE_UNIT_REVISION
def test_stale_unit_revision_blocked(tmp_path) -> None:
    out, batch = _run_once(tmp_path)
    # 构造 r1 修订存档（同 case 旧版本在档）
    cands = _jl(out / "candidates.jsonl")
    cid = cands[0]["case"]["case_id"]
    with open(out / "candidates_r1.jsonl", "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(cands[0], ensure_ascii=False) + "\n")
    manifest = build_s3_intake(out, batch_dir=batch)
    assert any(
        b.startswith("STALE_UNIT_REVISION") and cid in b for b in manifest["blocking_findings"]
    ), manifest["blocking_findings"]
    assert manifest["ready_for_s3"] is False

    # 提升当前版本为 r2 后：该阻塞消失（实质修订必须 bump revision）
    for rec in cands:
        if rec["case"]["case_id"] == cid:
            rec["trace"]["unit_revision"] = "r2"
    with open(out / "candidates.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for rec in cands:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    manifest2 = build_s3_intake(out, batch_dir=batch)
    assert not any(b.startswith("STALE_UNIT_REVISION") for b in manifest2["blocking_findings"])


# ④ 非法 revision 形态 → 直接拒绝
def test_invalid_revision_shape_rejected(tmp_path) -> None:
    out, batch = _run_once(tmp_path)
    cands = _jl(out / "candidates.jsonl")
    cands[0]["trace"]["unit_revision"] = "v1"
    with open(out / "candidates.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for rec in cands:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with pytest.raises(ValueError, match="unit_revision 非法"):
        build_s3_intake(out, batch_dir=batch)
