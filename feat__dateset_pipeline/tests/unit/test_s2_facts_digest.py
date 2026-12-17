"""summary 内嵌 facts 摘要一致性回归（需求 87769）：零模型调用。

背景：87751 重编号后处理改了 verification_facts.json 与 summary 审计字段，
但遗漏重算 summary.verification_facts.sha256（仍指向重编号前字节）。
本回归覆盖：后处理变更后摘要必须由最终落盘文件生成，交付前统一核验拦截。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.facts import write_facts_file
from openkb_eval.datasets.builder.s2_generate.generate import (
    refresh_summary_facts_digest,
    verify_delivery_digests,
)
from tests.unit.test_s2_facts import _facts


def _make_run_dir(tmp_path: Path) -> Path:
    """模拟一个最小运行目录：facts 文件 + 记录了正确摘要的 summary。"""
    d = tmp_path / "run"
    d.mkdir()
    _, sha = write_facts_file(_facts(2), d)
    summary = {
        "batch_id": "B-T",
        "run_id": "run-x",
        "verification_facts": {"sha256": sha, "entries": 2},
    }
    (d / "generation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return d


def test_verify_passes_on_consistent_run(tmp_path: Path) -> None:
    d = _make_run_dir(tmp_path)
    result = verify_delivery_digests(d)
    assert result["ok"] is True and result["recorded"] == result["actual"]


def test_post_mutation_without_refresh_is_blocked(tmp_path: Path) -> None:
    """复现 87769 缺陷：外部后处理改 facts（如重编号键名）但不动 summary →
    交付核验必须失败（run4 事件 881856…≠c7adc7… 的等价场景）。"""
    d = _make_run_dir(tmp_path)
    facts = json.loads((d / "verification_facts.json").read_text(encoding="utf-8"))
    # 模拟重编号：改键不改内容
    renamed = {f"QAD1-{int(k.split('-')[1]) + 10:04d}": v for k, v in facts.items()}
    (d / "verification_facts.json").write_text(
        json.dumps(renamed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="交付核验失败"):
        verify_delivery_digests(d)


def test_refresh_restores_consistency_from_final_file(tmp_path: Path) -> None:
    d = _make_run_dir(tmp_path)
    facts = json.loads((d / "verification_facts.json").read_text(encoding="utf-8"))
    renamed = {f"QAD1-{int(k.split('-')[1]) + 10:04d}": v for k, v in facts.items()}
    (d / "verification_facts.json").write_text(
        json.dumps(renamed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    r = refresh_summary_facts_digest(d)
    assert r["refreshed"] is True and r["old"] != r["new"]
    # summary 只更新 sha256/entries，其余字段（含审计字段）不动
    s = json.loads((d / "generation_summary.json").read_text(encoding="utf-8"))
    assert s["verification_facts"]["sha256"] == r["new"]
    assert s["batch_id"] == "B-T" and s["run_id"] == "run-x"  # 运行身份不变
    assert verify_delivery_digests(d)["ok"] is True


def test_refresh_noop_when_already_consistent(tmp_path: Path) -> None:
    d = _make_run_dir(tmp_path)
    r = refresh_summary_facts_digest(d)
    assert r["refreshed"] is False  # 已一致时不改写 summary
