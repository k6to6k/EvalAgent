"""98973-②：D5 编号登记根修复回归——统一权威登记范围（id_scan_root 并入扫描）。

覆盖三类已占编号：历史 T1（QAD5-0004）、恢复件（QAD5-0005）、本批（QAD5-0006/0007）
——新批与恢复式分配均不得重新分配已占编号；不新增编号框架（复用
scan_qad3_allocated_ids 递归扫描与 CaseIdAllocator）。离线零网络。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_qad5_gen_97945 import (  # noqa: E402
    CPT,
    _ok_payload,
    _spec,
    _StubProvider,
)

from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    plan_d5_gen,
    run_d5_gen,
)


def _registry_root(root: Path, ids: list[str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    lines = []
    for cid in ids:
        lines.append(
            json.dumps(
                {
                    "case": {"case_id": cid, "dataset_id": "QA-D5", "question": "q"},
                    "trace": {"case_id": cid},
                }
            )
        )
    (root / "candidates.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return root


def _prepared(task_id: str):
    spec = _spec(task_id)
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    return spec


def test_new_batch_does_not_reallocate_occupied_ids(tmp_path) -> None:
    """data_root=0001~0003、id_scan_root=0004(T1)/0005(恢复)/0006/0007(本批)
    → 新任务得 QAD5-0008，不重配已占号。"""
    data_root = _registry_root(tmp_path / "data_root", ["QAD5-0001", "QAD5-0002", "QAD5-0003"])
    scan_root = _registry_root(
        tmp_path / "scan_root", ["QAD5-0004", "QAD5-0005", "QAD5-0006", "QAD5-0007"]
    )
    spec = _prepared("TNEW1")
    summary = run_d5_gen(
        [spec],
        provider=_StubProvider(_ok_payload()),
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=data_root,
        chars_per_token=CPT,
        pre_call_cap=999_999,
        id_scan_root=scan_root,
    )
    case_id = json.loads(
        (tmp_path / "out" / spec.run_id / "candidates.jsonl").read_text(encoding="utf-8")
    )["case"]["case_id"]
    assert case_id == "QAD5-0008", f"应避开全部已占编号，得到 {case_id}"
    assert summary["task_ledger"]["TNEW1"]["status"] == "DONE"


def test_recovery_style_allocation_avoids_occupied_ids(tmp_path) -> None:
    """恢复式分配（同一并集直接建 allocator）→ 下一号同样不撞已占编号。"""
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    data_root = _registry_root(tmp_path / "dr2", ["QAD5-0001", "QAD5-0002", "QAD5-0003"])
    scan_root = _registry_root(
        tmp_path / "sr2", ["QAD5-0004", "QAD5-0005", "QAD5-0006", "QAD5-0007"]
    )
    existing = {
        cid
        for root in (data_root, scan_root)
        for cid in scan_qad3_allocated_ids(root)
        if cid.startswith("QAD5-")
    }
    allocator = CaseIdAllocator.from_existing_ids(sorted(existing), dataset_id="QA-D5")
    assert allocator.next_id() == "QAD5-0008"
    assert allocator.next_id() == "QAD5-0009"


def test_without_scan_root_keeps_documented_scope(tmp_path) -> None:
    """未提供 id_scan_root → 保持 data_root 既有口径（文档化行为，不隐式改语义）。"""
    data_root = _registry_root(tmp_path / "dr3", ["QAD5-0001", "QAD5-0002", "QAD5-0003"])
    scan_root = _registry_root(tmp_path / "sr3", ["QAD5-0004"])
    spec = _prepared("TOLD")
    run_d5_gen(
        [spec],
        provider=_StubProvider(_ok_payload()),
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=data_root,
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    case_id = json.loads(
        (tmp_path / "out" / spec.run_id / "candidates.jsonl").read_text(encoding="utf-8")
    )["case"]["case_id"]
    assert case_id == "QAD5-0004", "缺省行为不变（登记根由调用方负责配置）"
    assert scan_root is not None
