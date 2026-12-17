#!/usr/bin/env python3
"""Generate a QR code PNG for any URL (default: the S4 preview entry).

Usage:
    python scripts/make_qr.py [URL] [输出.png]

Defaults encode the preview backend pane (full SPA + API on one port).
The script is dependency-light: requires only `segno` (pip install segno).
"""
from __future__ import annotations

import sys
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:30133/#/login"
DEFAULT_OUT = "S4预览入口二维码.png"


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(DEFAULT_OUT)

    import segno

    qr = segno.make(url, error="m")
    qr.save(out, scale=8, border=2, dark="#0b3d3a", light="white")
    print(f"QR written: {out.resolve()}")
    print(f"encodes: {url}")


if __name__ == "__main__":
    main()
