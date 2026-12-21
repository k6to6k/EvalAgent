"""Test-only process that occupies the production runtime gate."""
from __future__ import annotations

from pathlib import Path
import sys
import time


def main() -> None:
    sys.path.insert(0, sys.argv[1])
    from openkb_eval.evolve.runtime_gate import mutation_gate

    runtime = Path(sys.argv[2])
    marker = Path(sys.argv[3])
    hold = float(sys.argv[4])
    with mutation_gate(runtime, timeout=5):
        marker.write_text("held", encoding="utf-8")
        time.sleep(hold)


if __name__ == "__main__":
    main()
