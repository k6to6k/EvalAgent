"""First-batch T5: production runtime contains no test crash switch or hold helper."""
from __future__ import annotations

import ast
from pathlib import Path


AGENT = Path(__file__).resolve().parents[3]


def _production_python_files():
    files = [AGENT / "formal_server.py"]
    files.extend((AGENT / "src" / "openkb_eval" / "evolve").rglob("*.py"))
    files.extend((AGENT / "release").glob("*.py"))
    return files


def test_production_has_no_test_fault_switch_or_forced_exit():
    hits = []
    for path in _production_python_files():
        source = path.read_text(encoding="utf-8")
        if "OPENKB_EVAL_FAULT_POINT" in source:
            hits.append((path.relative_to(AGENT).as_posix(), "fault-switch"))
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
                and node.func.attr == "_exit"
            ):
                hits.append((path.relative_to(AGENT).as_posix(), f"os._exit:{node.lineno}"))
    assert hits == []


def test_gate_exposes_only_runtime_ownership_not_test_occupancy_helper():
    import openkb_eval.evolve.runtime_gate as gate

    assert callable(gate.mutation_gate)
    assert not hasattr(gate, "hold_gate_until_released")
    assert "threading" not in gate.__dict__


def test_fault_harness_is_test_side_only_and_uses_real_methods():
    runner = AGENT / "tests" / "support" / "fault_formal_runner.py"
    source = runner.read_text(encoding="utf-8")
    assert "JudgeCalibrationExecutor.write_state" in source
    assert "ReportStoreRetestProvider._run_metrics_runner" in source
    packaged = (AGENT / "release" / "wrappers" / "install.ps1").read_text(encoding="utf-8")
    # Build-time inclusion is explicitly limited to production modules; this
    # source-only assertion is backed by extraction tests in the batch gate.
    assert "tests\\support" not in packaged.lower()
