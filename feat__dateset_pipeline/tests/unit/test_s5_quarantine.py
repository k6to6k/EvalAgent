"""S5 隔离仓单向复制与完整性复核单测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.errors import ArtifactWriteError, ConfigurationError
from openkb_eval.datasets.builder.s5_release.quarantine import (
    copy_to_quarantine,
    verify_quarantine,
)


def _make_release(root: Path, name: str = "v0.1.0") -> Path:
    """构造一个最小 releases 目录。"""
    release = root / name
    (release / "B-2026-10-30").mkdir(parents=True)
    (release / "B-2026-10-30" / "questions.jsonl").write_text(
        '{"unit_id":"QA-D1-0001","question":"q"}\n', encoding="utf-8"
    )
    (release / "B-2026-10-30" / "gold.jsonl").write_text(
        '{"unit_id":"QA-D1-0001","gold_doc_ids":["d1"]}\n', encoding="utf-8"
    )
    (release / "B-2026-10-30" / "metadata.jsonl").write_text(
        '{"unit_id":"QA-D1-0001","lang":"zh"}\n', encoding="utf-8"
    )
    (release / "manifest.json").write_text('{"version":"v0.1.0"}', encoding="utf-8")
    return release


class TestCopyToQuarantine:
    def test_copy_success_with_audit(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"

        dest = copy_to_quarantine(release, quarantine, operator="陈宇")

        assert dest == quarantine / release.name
        assert (dest / "B-2026-10-30" / "questions.jsonl").is_file()
        assert (dest / "manifest.json").is_file()
        # 审计记录存在且包含全部文件
        audits = list((quarantine / "_audit").glob("quarantine_audit_*.json"))
        assert len(audits) == 1
        record = json.loads(audits[0].read_text(encoding="utf-8"))
        assert record["file_count"] == 4
        assert record["operator"] == "陈宇"
        assert record["source_dir"] == str(release)

    def test_verify_after_copy_returns_no_mismatch(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"
        dest = copy_to_quarantine(release, quarantine, operator="陈宇")

        assert verify_quarantine(release, dest) == []

    def test_tampered_file_detected(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"
        dest = copy_to_quarantine(release, quarantine, operator="陈宇")
        (dest / "manifest.json").write_text("tampered", encoding="utf-8")

        mismatches = verify_quarantine(release, dest)

        assert len(mismatches) == 1
        assert "manifest.json" in mismatches[0]

    def test_missing_file_detected(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"
        dest = copy_to_quarantine(release, quarantine, operator="陈宇")
        (dest / "manifest.json").unlink()

        mismatches = verify_quarantine(release, dest)

        assert len(mismatches) == 1
        assert "缺失文件" in mismatches[0]

    def test_refuses_overwrite_by_default(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"
        copy_to_quarantine(release, quarantine, operator="陈宇")

        with pytest.raises(ArtifactWriteError, match="拒绝覆盖"):
            copy_to_quarantine(release, quarantine, operator="陈宇")

    def test_allow_overwrite_replaces_content(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")
        quarantine = tmp_path / "quarantine"
        copy_to_quarantine(release, quarantine, operator="陈宇")

        dest = copy_to_quarantine(release, quarantine, operator="陈宇", allow_overwrite=True)

        assert dest.is_dir()
        assert (dest / "manifest.json").is_file()

    def test_empty_source_rejected(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()

        with pytest.raises(ConfigurationError, match="源目录为空"):
            copy_to_quarantine(empty, tmp_path / "quarantine", operator="陈宇")

    def test_missing_source_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="源目录不存在"):
            copy_to_quarantine(tmp_path / "nonexistent", tmp_path / "quarantine", operator="陈宇")

    def test_empty_operator_rejected(self, tmp_path: Path) -> None:
        release = _make_release(tmp_path / "releases")

        with pytest.raises(ConfigurationError, match="operator 不能为空"):
            copy_to_quarantine(release, tmp_path / "quarantine", operator="  ")
