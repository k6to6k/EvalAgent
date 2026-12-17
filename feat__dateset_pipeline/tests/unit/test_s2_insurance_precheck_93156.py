"""保险语料受控预检回归（需求 93156）：零模型调用；真实私有正文不入 Git（测试用合成语料）。"""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.insurance_precheck import (
    main as precheck_main,
)
from openkb_eval.datasets.builder.s2_generate.insurance_precheck import (
    precheck_insurance_batch,
)

REPO = Path(__file__).resolve().parents[2]


def _make_batch(
    root: Path, *, batch_id: str = "B-INS-2026-11-24", mode: str = "insurance_private"
) -> Path:
    d = root / batch_id
    d.mkdir(parents=True)
    (d / "corpus.jsonl").write_text(
        json.dumps(
            {
                "chunk_id": "ins-policy-001#c1",
                "doc_id": "ins-policy-001",
                "text": "合成保险条款正文（测试）",
                "token_start": 0,
                "token_end": 4,
                "token_len": 4,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (d / "seed_queue.jsonl").write_text(
        json.dumps(
            {"seed_id": "SEED-000001", "chunk_ids": ["ins-policy-001#c1"], "domain": "insurance"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (d / "s1_report.json").write_text(
        json.dumps(
            {
                "batch_id": batch_id,
                "mode": mode,
                "generated_at": "2026-11-18T00:00:00Z",
                "config_snapshot": {
                    "operator": "陈宇",
                    "tokenizer": "whitespace.v1",
                    "pii_model_version": "regex-only.v1",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return d


def test_precheck_pass_in_private_root(tmp_path) -> None:
    d = _make_batch(tmp_path)
    r = precheck_insurance_batch(d, private_root=tmp_path)
    assert r["ok"] and not r["issues"]
    assert r["batch_identity"]["batch_id"] == "B-INS-2026-11-24"
    assert r["counts"]["seeds"] == 1 and r["counts"]["corpus_chunks"] == 1
    # 输出无私有正文（指标-only）
    blob = json.dumps(r, ensure_ascii=False)
    assert "保险条款正文" not in blob


def test_guard_outside_private_root(tmp_path) -> None:
    root = tmp_path / "private"
    root.mkdir()
    d = _make_batch(tmp_path)  # 在受控根外
    r = precheck_insurance_batch(d, private_root=root)
    assert not r["ok"] and any("受控根" in i for i in r["issues"])


def test_guard_public_batch_id_collision(tmp_path) -> None:
    d = _make_batch(tmp_path, batch_id="B-2026-11-24")  # 与 TAT-QA 公开批次同名
    r = precheck_insurance_batch(d, private_root=tmp_path)
    assert not r["ok"] and any("混淆风险" in i for i in r["issues"])


def test_guard_tatqa_mode_mismatch(tmp_path) -> None:
    d = _make_batch(tmp_path, mode="tatqa_public")  # 疑似公开轨
    r = precheck_insurance_batch(d, private_root=tmp_path)
    assert not r["ok"] and any("疑似公开轨" in i for i in r["issues"])


def test_guard_missing_seed_reference(tmp_path) -> None:
    d = _make_batch(tmp_path)
    (d / "seed_queue.jsonl").write_text(
        json.dumps(
            {"seed_id": "SEED-000002", "chunk_ids": ["ins-policy-999#c1"]}, ensure_ascii=False
        )
        + "\n",
        encoding="utf-8",
    )
    r = precheck_insurance_batch(d, private_root=tmp_path)
    assert not r["ok"] and any("缺片" in i for i in r["issues"])


def test_cli_exit_codes(tmp_path, monkeypatch) -> None:
    root = tmp_path / "private"
    root.mkdir()
    monkeypatch.setenv("OPENKB_PRIVATE_ROOT", str(root))
    d = _make_batch(root)
    assert precheck_main(["--batch-dir", str(d)]) == 0
    d2 = _make_batch(tmp_path / "outside", batch_id="B-OUT")  # 受控根外
    assert precheck_main(["--batch-dir", str(d2)]) == 2
