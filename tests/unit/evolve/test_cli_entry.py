"""CLI 入口回归：``python -m openkb_eval`` 与 ``openkb-eval demo`` 只做转发，不改变业务行为。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

# ``openkb_eval.cli`` 依赖可选扩展 ``[cli]``（typer + rich）。未安装时整体跳过，
# 并给出安装提示，而不是让 5 条用例以 ModuleNotFoundError 伪失败。
pytest.importorskip(
    "typer",
    reason="CLI 依赖未安装：pip install -e \".[dev,cli]\"（离线可用 vendor/cli 目录）",
)

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "src"


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    # 继承当前解释器环境（Windows 需要 SystemRoot / USERPROFILE 等变量），
    # 仅把 PYTHONPATH 重新指向 src，保证导入的是工作副本而不是已安装包。
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    # 本机 config/agent.yaml 是被忽略的本地配置，可能指向专项诊断规则；
    # 入口回归使用不存在的配置路径，固定回落到内置默认，避免依赖本地配置。
    if "--config" not in args and any("demo" in arg for arg in args):
        args = [*args, "--config", str(ROOT / "no-such-agent-config.yaml")]
    return subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("args", "expected_exit"),
    [
        (["-m", "openkb_eval", "demo"], 2),
        (["-m", "openkb_eval", "demo", "--mock"], 0),
        (["-m", "openkb_eval", "demo", "--mock", "--llm-call-limit", "1"], 3),
        (["-m", "openkb_eval", "demo", "--mock", "--scenario", "/tmp/definitely-missing.yaml"], 2),
    ],
)
def test_package_entry_forwards_exit_code(args: list[str], expected_exit: int) -> None:
    result = _run(args)
    assert result.returncode == expected_exit, result.stderr


def test_package_entry_output_matches_evolve_demo() -> None:
    """两条入口产出的首行必须一致，证明 CLI 只是透传而非另写一套。"""
    via_package = _run(["-m", "openkb_eval", "demo", "--mock"]).stdout.splitlines()
    via_module = _run(["-m", "openkb_eval.evolve.demo", "--mock"]).stdout.splitlines()
    assert via_package[0] == via_module[0]
    assert "COMPLETED" in via_package[1]
    assert "terminal_state=COMPLETED" in via_module[1]


def test_cli_lists_demo_subcommand() -> None:
    result = _run(["-m", "openkb_eval", "--help"])
    assert result.returncode == 0
    assert "demo" in result.stdout
