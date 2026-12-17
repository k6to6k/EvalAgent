"""历史编号目录显式配置测试（需求 85836）：零模型调用、零网络。

- load_existing_case_ids：目录不存在 → 明确报错（不静默跳过）；
  目录存在但无 candidates.jsonl → 0 条（全新输出目录合法）。
- resolve_existing_dirs：CLI 优先 > 环境变量（: / , 分隔）；
  未配置 / 空串 → 明确报错并列出配置方式；无硬编码默认回落。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.generate import load_existing_case_ids
from openkb_eval.datasets.builder.s2_generate.trial import (
    ENV_EXISTING_DIRS,
    resolve_existing_dirs,
)


def _write_candidates(directory: Path, case_ids: list[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"case": {"case_id": cid}, "trace": {"case_id": cid}}, ensure_ascii=False)
        for cid in case_ids
    ]
    (directory / "candidates.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# load_existing_case_ids：目录存在性严格校验
# ---------------------------------------------------------------------------


def test_load_missing_dir_raises(tmp_path: Path) -> None:
    gone = tmp_path / "not-exists"
    with pytest.raises(ValueError, match="历史编号目录不存在"):
        load_existing_case_ids(gone)


def test_load_reports_missing_path_in_message(tmp_path: Path) -> None:
    ok = tmp_path / "ok"
    _write_candidates(ok, ["QAD1-0001"])
    gone = tmp_path / "renamed-away"
    with pytest.raises(ValueError) as exc:
        load_existing_case_ids(ok, gone)
    assert "renamed-away" in str(exc.value)  # 报错给出具体路径，可执行修正
    assert "撞号" in str(exc.value)


def test_load_existing_dir_without_candidates_is_zero(tmp_path: Path) -> None:
    empty = tmp_path / "fresh-run"
    empty.mkdir()
    assert load_existing_case_ids(empty) == []  # 全新输出目录：0 条合法


def test_load_collects_ids_across_dirs(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    _write_candidates(a, ["QAD1-0001", "QAD1-0002"])
    _write_candidates(b, ["QAD1-0009"])
    assert load_existing_case_ids(a, b) == ["QAD1-0001", "QAD1-0002", "QAD1-0009"]


# ---------------------------------------------------------------------------
# resolve_existing_dirs：显式配置，无硬编码默认
# ---------------------------------------------------------------------------


def test_resolve_no_config_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_EXISTING_DIRS, raising=False)
    with pytest.raises(ValueError, match="历史编号目录未配置") as exc:
        resolve_existing_dirs(None)
    assert ENV_EXISTING_DIRS in str(exc.value)  # 报错写明配置入口
    assert "--existing-dirs" in str(exc.value)


def test_resolve_blank_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_EXISTING_DIRS, "   ")  # 变量存在但为空 = 未配置
    with pytest.raises(ValueError, match="历史编号目录未配置"):
        resolve_existing_dirs(None)


def test_resolve_env_colon_and_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_EXISTING_DIRS, "/a:/b , /c")
    assert resolve_existing_dirs(None) == [Path("/a"), Path("/b"), Path("/c")]


def test_resolve_cli_takes_precedence_over_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_EXISTING_DIRS, "/from-env")
    cli = [tmp_path / "from-cli"]
    assert resolve_existing_dirs(cli) == cli  # CLI 显式传入优先


def test_end_to_end_env_missing_dir_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 环境变量指向不存在目录：resolve 通过（路径字符串合法），
    # load 阶段明确报错——链路上任何一处都不静默漏载
    gone = tmp_path / "stale-path"
    monkeypatch.setenv(ENV_EXISTING_DIRS, str(gone))
    dirs = resolve_existing_dirs(None)
    with pytest.raises(ValueError, match="历史编号目录不存在"):
        load_existing_case_ids(*dirs)
