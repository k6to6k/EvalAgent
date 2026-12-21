"""Provision B's ignored wiki_zh/embedding assets into the unified A layout.

Reads the audited B asset manifest, verifies every source byte, and copies
only the explicit KB/model asset entries.  It never copies B ``adapters`` as a
whole (which would include caches) and dereferences files/directories so a
Windows Junction cannot become a machine-specific link.  Target kb/ and
models/ are Git-ignored runtime assets.

QA-D3 replay fixture is tracked in A at
``data/replay/adapter-20261208/eval/datasets/QA-D3/cases.jsonl`` and is not
overwritten by this script.

Usage (from integration root):
    python -B scripts/integration/install_b_assets.py --source D:/.../EvalAgent/adapters --apply
    python -B scripts/integration/install_b_assets.py --source ... --check-only
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parents[2]
MANIFEST = Path(__file__).with_name("b_assets_manifest.json")
REQUIRED_TARGETS = {
    "kb/wiki_zh/chunks.jsonl", "kb/wiki_zh/vectors.npy",
    "models/bge-base-zh-v1.5/config.json", "models/bge-base-zh-v1.5/pytorch_model.bin",
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, type=Path, help="B adapters directory")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--apply", action="store_true", help="verify and copy; otherwise dry-run")
    ap.add_argument("--manifest", type=Path, default=MANIFEST)
    args = ap.parse_args()
    source = args.source.resolve()
    entries = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        raise SystemExit("asset manifest must be a non-empty list")
    selected = [e for e in entries if e["source"].startswith(("kb/", "models/"))]
    missing_targets = REQUIRED_TARGETS - {e["target"] for e in selected}
    if missing_targets:
        raise SystemExit(f"manifest misses required assets: {sorted(missing_targets)}")
    errors: list[str] = []
    total = 0
    for entry in selected:
        src = source / entry["source"]
        if not src.is_file():
            errors.append(f"missing source: {entry['source']}")
            continue
        if src.stat().st_size != entry["size"]:
            errors.append(f"size mismatch: {entry['source']}")
            continue
        digest = sha256(src)
        if digest != entry["sha256"]:
            errors.append(f"sha256 mismatch: {entry['source']}")
            continue
        total += entry["size"]
        if args.apply and not args.check_only:
            dst = HERE / entry["target"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src.resolve(), dst)
            if sha256(dst) != entry["sha256"]:
                errors.append(f"copied digest mismatch: {entry['target']}")
    print(json.dumps({
        "source": str(source), "assets": len(selected), "bytes": total,
        "mode": "check-only" if args.check_only else ("apply" if args.apply else "dry-run"),
        "errors": errors,
    }, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
