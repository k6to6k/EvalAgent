"""CLI 入口回归：``python -m openkb_eval`` 与 ``openkb-eval demo`` 只做转发，不改变业务行为。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "src"


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"}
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
        (["-m", "openkb_eval", "demo"], 0),
        (["-m", "openkb_eval", "demo", "--llm-call-limit", "1"], 3),
        (["-m", "openkb_eval", "demo", "--scenario", "/tmp/definitely-missing.yaml"], 2),
    ],
)
def test_package_entry_forwards_exit_code(args: list[str], expected_exit: int) -> None:
    result = _run(args)
    assert result.returncode == expected_exit, result.stderr


def test_package_entry_output_matches_evolve_demo() -> None:
    """两条入口产出的首行必须一致，证明 CLI 只是透传而非另写一套。"""
    via_package = _run(["-m", "openkb_eval", "demo"]).stdout.splitlines()
    via_module = _run(["-m", "openkb_eval.evolve.demo"]).stdout.splitlines()
    assert via_package[0] == via_module[0]
    assert "COMPLETED" in via_package[1]
    assert "terminal_state=COMPLETED" in via_module[1]


def test_cli_lists_demo_subcommand() -> None:
    result = _run(["-m", "openkb_eval", "--help"])
    assert result.returncode == 0
    assert "demo" in result.stdout
