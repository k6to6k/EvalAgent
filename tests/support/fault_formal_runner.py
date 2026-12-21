"""Test-only subprocess wrapper: real target write/runner, then hard process exit.

This module intentionally lives under tests/ and is never packaged or imported
by the formal server.  Production code contains no fault environment switch.
The wrapper invokes the genuine production methods and terminates only after
the real side effect has completed, preserving the original crash windows.
"""
from __future__ import annotations

import os
from pathlib import Path
import runpy
import sys


def main() -> None:
    agent = Path(sys.argv[1]).resolve()
    point = sys.argv[2]
    sys.argv = [str(agent / "formal_server.py"), *sys.argv[3:]]
    sys.path.insert(0, str(agent / "src"))
    os.chdir(agent)
    if point == "after_target_write":
        from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor

        real_write = JudgeCalibrationExecutor.write_state

        def interrupted_write(self, state):
            real_write(self, state)
            # Apply writes the desired v2 state.  Rollback writes v1 and must
            # not be mistaken for the apply interruption window.
            if state.get("judge_version") == "v2":
                os._exit(91)

        JudgeCalibrationExecutor.write_state = interrupted_write
    elif point == "after_retest_runner_before_ledger":
        from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider

        real_runner = ReportStoreRetestProvider._run_metrics_runner

        def interrupted_runner(self, out_dir):
            real_runner(self, out_dir)
            # The real metrics subprocess has already produced its completed
            # store and RUN document; die before provider status=completed.
            os._exit(93)

        ReportStoreRetestProvider._run_metrics_runner = interrupted_runner
    else:
        raise SystemExit(f"unknown test fault point: {point}")
    runpy.run_path(str(agent / "formal_server.py"), run_name="__main__")


if __name__ == "__main__":
    main()
