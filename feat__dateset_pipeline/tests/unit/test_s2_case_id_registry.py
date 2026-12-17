"""编号机制回归（需求 87758）：只递增不回填 + 统一登记覆盖归档 + 冲突报错。

覆盖三场景（均零模型调用、tmp 隔离）：
① 历史编号仅存于交接归档目录（不手工传目录）——统一扫描能发现；
② 存在历史空洞——分配从 max+1 递增，不回填；
③ 连续两次运行——第二跑编号接续第一跑，不重叠。
另含：生成前跨文件冲突即报错；生成后核验（含自身目录重扫）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.generate import (
    assert_no_duplicate_allocation,
    scan_allocated_case_ids,
    verify_post_run_uniqueness,
)
from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator


def _write_candidates(directory: Path, case_ids: list[str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"case": {"case_id": cid}, "trace": {"case_id": cid}}, ensure_ascii=False)
        for cid in case_ids
    ]
    (directory / "candidates.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory / "candidates.jsonl"


# ---------------------------------------------------------------------------
# ① 历史编号仅在交接归档：统一扫描可发现（无需手工拼目录）
# ---------------------------------------------------------------------------


def test_ids_only_in_handover_archive_are_registered(tmp_path: Path) -> None:
    _write_candidates(
        tmp_path / "data/s3_handover/QA-D1_B-10-29_v2", ["QAD1-0001", "QAD1-0002", "QAD1-0003"]
    )
    registry = scan_allocated_case_ids(tmp_path / "data")
    assert set(registry) == {"QAD1-0001", "QAD1-0002", "QAD1-0003"}
    assert all(len(fs) == 1 for fs in registry.values())
    # run4 撞号场景复现防护：即使运行目录一棵树为空，归档编号也占位
    alloc = CaseIdAllocator.from_existing_ids(registry)
    assert alloc.next_id() == "QAD1-0004"  # 不再产出 0001-0003


# ---------------------------------------------------------------------------
# ② 存在历史空洞：只递增，不回填
# ---------------------------------------------------------------------------


def test_allocator_never_backfills_holes() -> None:
    alloc = CaseIdAllocator.from_existing_ids(["QAD1-0001", "QAD1-0003", "QAD1-0007"])
    got = [alloc.next_id() for _ in range(3)]
    assert got == ["QAD1-0008", "QAD1-0009", "QAD1-0010"]  # 空洞 2/4/5/6 不被回填


def test_fresh_allocator_still_starts_at_one() -> None:
    alloc = CaseIdAllocator()
    assert alloc.next_id() == "QAD1-0001"  # 全新运行不受影响


# ---------------------------------------------------------------------------
# ③ 连续两次运行：第二跑接续，不重叠
# ---------------------------------------------------------------------------


def test_two_consecutive_runs_continue_without_overlap(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_candidates(root / "runs/run_a", ["QAD1-0001", "QAD1-0002"])
    reg1 = scan_allocated_case_ids(root)
    a1 = CaseIdAllocator.from_existing_ids(reg1)
    run_a_new = [a1.next_id() for _ in range(2)]  # 0003,0004
    _write_candidates(root / "runs/run_a", ["QAD1-0001", "QAD1-0002", *run_a_new])
    reg2 = scan_allocated_case_ids(root)
    a2 = CaseIdAllocator.from_existing_ids(reg2)
    run_b = [a2.next_id() for _ in range(3)]  # 0005..
    assert run_a_new == ["QAD1-0003", "QAD1-0004"]
    assert run_b == ["QAD1-0005", "QAD1-0006", "QAD1-0007"]
    assert not (set(run_b) & {"QAD1-0001", "QAD1-0002", *run_a_new})


# ---------------------------------------------------------------------------
# 冲突检测与生成后核验
# ---------------------------------------------------------------------------


def test_pre_generation_conflict_raises(tmp_path: Path) -> None:
    _write_candidates(tmp_path / "run_a", ["QAD1-0001"])
    _write_candidates(tmp_path / "archive", ["QAD1-0001"])  # 跨文件重复
    registry = scan_allocated_case_ids(tmp_path)
    with pytest.raises(ValueError, match="跨文件冲突"):
        assert_no_duplicate_allocation(registry)  # 无 scan_root：严格口径


def test_delivery_copy_same_content_allowed(tmp_path: Path) -> None:
    run = tmp_path / "run_a"
    _write_candidates(run, ["QAD1-0001", "QAD1-0002"])
    archive = tmp_path / "s3_handover/pkg"
    archive.mkdir(parents=True)
    (archive / "candidates.jsonl").write_bytes((run / "candidates.jsonl").read_bytes())
    registry = scan_allocated_case_ids(tmp_path)
    # 副本同内容：提供 scan_root 比对后放行（交付归档常态）
    assert assert_no_duplicate_allocation(registry, scan_root=tmp_path) == []


def test_same_id_different_content_conflicts(tmp_path: Path) -> None:
    _write_candidates(tmp_path / "run_a", ["QAD1-0001"])
    other = tmp_path / "run_b"
    other.mkdir()
    (other / "candidates.jsonl").write_text(
        json.dumps({"case": {"case_id": "QAD1-0001", "question": "不同内容"}}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    registry = scan_allocated_case_ids(tmp_path)
    with pytest.raises(ValueError, match="跨文件冲突"):
        assert_no_duplicate_allocation(registry, scan_root=tmp_path)


def test_post_run_verification(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _write_candidates(root / "archive", ["QAD1-0001"])
    run = root / "runs/run_x"
    _write_candidates(run, ["QAD1-0001", "QAD1-0002"])  # 0001 与归档撞号
    with pytest.raises(ValueError, match="生成后核验失败"):
        verify_post_run_uniqueness(root, run)
    # 无冲突场景：自身独占编号通过；同编号仅存自身文件不算冲突
    run_ok = root / "runs/run_ok"
    _write_candidates(run_ok, ["QAD1-0009"])
    post = verify_post_run_uniqueness(root, run_ok)
    assert post["ids_in_run"] == 1 and post["cross_file_conflicts"] == 0
