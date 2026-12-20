"""跑 `/probe/v1` 一致性套件（规范 L1-01..L1-15 + 扩展 L2-01..L2-10）——`openkb_eval.probes.conformance` 的薄壳。

    python scripts/probe_conformance.py                 # 三对象：mock + openkb + blackbox
    python scripts/probe_conformance.py --targets mock  # 只跑 mock
    python scripts/probe_conformance.py --cases L1-01,L1-09

旧版本是进程内 33 条断言、覆盖 12 条用例；现在判定器、Mock 服务、故障注入与归档
都搬到了 `openkb_eval` 包里，脚本只负责转发，避免两处判据分叉。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb_eval.cli.main import main  # noqa: E402


def run(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return main(["conformance", "--targets", "all"])
    if args[0].startswith("-"):
        return main(["conformance", *args])
    return main(args)


if __name__ == "__main__":
    raise SystemExit(run())
