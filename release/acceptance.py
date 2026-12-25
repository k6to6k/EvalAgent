"""Retired W5 clean-release acceptance driver (explicit fail-closed stub).

The old driver packaged a standalone B release tree and started a bundled
probe + formal server to prove the W5 fixture flow.  The A unified layout has
no such standalone package or bundled service/dependency copies, and no S4
candidate fixture; reproducing that flow here would require inventing data
or mocking capabilities.  This command therefore refuses explicitly instead of
silently passing or degrading.

What remains supported as the optional release operations layer:

* ``release/control.py init`` creates an **empty** formal runtime (no fixture);
* ``release/control.py start --dry-run`` prints the real A ``formal_server.py``
  command without starting a process;
* ``backup`` / ``restore`` / ``stop`` / ``health`` / ``doctor`` operate on that
  runtime;
* A's own regression suite (``pytest``) and the A entry points
  (``serve_agent.py``, ``formal_server.py``, ``scripts/start_agent.ps1``,
  ``scripts/start_services.ps1``) remain the supported acceptance routes.

This stub never starts a service, binds a port, contacts the network, creates
credentials, writes evidence, or claims a W5/G7 pass.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import sys

ROOT_DEFAULT = Path(__file__).resolve().parents[1]

_MESSAGE = (
    "W5_RELEASE_ACCEPTANCE_RETIRED: 原 B 独立发布包的 W5 干净环境验收驱动已退役。"
    "A 统一布局不包含旧包目录、随包探针服务或隔离候选夹具，因此本命令不会启动服务、"
    "不会 seed 夹具，也不会伪造 PASS/evidence。请使用 A 根 pytest 回归，或使用 "
    "release/control.py doctor / init / start --dry-run / backup / restore 做离线运维自检；"
    "真实 formal live 能力仍由 formal_server.py --profile formal fail-closed 校验。"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="release/acceptance.py",
        description=(
            "旧 W5 干净发布包验收驱动（已退役，明确拒绝）。"
            "本命令不启动服务、不访问网络、不创建凭据、不生成通过证据。"
        ),
    )
    parser.add_argument("--root", type=Path, default=ROOT_DEFAULT,
                        help="A 统一仓库根（仅参数兼容；本命令不会运行验收）")
    parser.add_argument("--output", type=Path, default=None,
                        help="旧证据输出目录（已退役；不写入任何文件）")
    parser.add_argument("--release-zip", type=Path, default=None,
                        help="旧发布 zip（已退役；传入即明确拒绝）")
    parser.add_argument("--acceptance-mode", default=None,
                        help="旧隔离验收模式（已退役；无论取何值都不执行）")
    args = parser.parse_args(argv)
    print(json.dumps({
        "status": "UNSUPPORTED",
        "error": _MESSAGE,
        "started_services": False,
        "network_accessed": False,
        "evidence_written": False,
        "provided": {
            "root": str(args.root) if args.root else None,
            "output": str(args.output) if args.output else None,
            "release_zip": str(args.release_zip) if args.release_zip else None,
            "acceptance_mode": args.acceptance_mode,
        },
        "supported_alternatives": [
            "python -B -m pytest tests/unit/evolve/test_release_unified_layout.py -q",
            "python -B release/control.py doctor --root <A-root>",
            "python -B release/control.py init --runtime <dir> (empty formal runtime)",
            "python -B release/control.py start --runtime <dir> --dry-run",
            "python -B release/control.py backup|restore|stop|health --runtime <dir>",
        ],
    }, ensure_ascii=False, indent=2), file=sys.stdout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
