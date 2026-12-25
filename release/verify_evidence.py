"""Retired W5 release-zip evidence verifier (explicit fail-closed stub).

The old verifier re-derived a standalone B release package from a signed zip,
``BUILD_MANIFEST.json``/``SHA256SUMS`` and W5 smoke states.  The A unified
layout is a normal working tree rather than a self-contained release zip and
does not carry that build manifest or fixture evidence.  Accepting or
fabricating such evidence here would be misleading, so this command refuses
explicitly and writes nothing.

A's evidence-bearing acceptance remains the repository's pytest suite and the
real A entry points.  The optional release operations layer keeps its own
runtime safety checks (``backup`` validates evidence digests; ``restore``
re-validates the inventory and controlled payloads before enabling a target).
"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import sys

ROOT_DEFAULT = Path(__file__).resolve().parents[1]

_MESSAGE = (
    "W5_RELEASE_EVIDENCE_RETIRED: 原 B 独立发布包的 W5 release-zip 证据核验已退役。"
    "A 统一布局没有旧发布 zip、BUILD_MANIFEST/SHA256SUMS 或随包夹具证据；"
    "本命令不会把缺失/旧格式证据判为 PASS，也不会生成替代证据。"
    "请用 A 根 pytest 回归与真实入口验收；runtime 备份/恢复的一致性校验见 "
    "release/control.py backup|restore 与 docs/BACKUP_RESTORE.md。"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="release/verify_evidence.py",
        description=(
            "旧 W5 release-zip 证据派生核验器（已退役，明确拒绝）。"
            "本命令不启动服务、不访问网络、不读取或改写旧证据目录。"
        ),
    )
    parser.add_argument("--root", type=Path, default=ROOT_DEFAULT,
                        help="A 统一仓库根（仅参数兼容；本命令不会核验）")
    parser.add_argument("--release-zip", type=Path, default=None,
                        help="旧发布 zip（已退役；传入即明确拒绝）")
    parser.add_argument("--evidence", type=Path, default=None,
                        help="旧 evidence.json（已退役；不读取；传不存在的路径也不会伪造 PASS）")
    args = parser.parse_args(argv)
    print(json.dumps({
        "status": "UNSUPPORTED",
        "error": _MESSAGE,
        "release_zip": str(args.release_zip) if args.release_zip else None,
        "evidence": str(args.evidence) if args.evidence else None,
        "read_evidence": False,
        "wrote_files": False,
        "supported_alternatives": [
            "python -B -m pytest tests/unit/evolve/test_release_unified_layout.py -q",
            "python -B release/control.py doctor --root <A-root>",
            "python -B release/control.py backup --runtime <dir> --output <zip>",
            "python -B release/control.py restore --backup <zip> --target <dir>",
        ],
    }, ensure_ascii=False, indent=2), file=sys.stdout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
