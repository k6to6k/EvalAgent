"""Standalone PostgreSQL launcher, with the historical default port 8084."""

import os
import runpy
from pathlib import Path

if __name__ == "__main__":
    os.environ["FLASK_PORT"] = os.environ.get("PORT") or os.environ.get("FLASK_PORT") or "8084"
    runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts" / "preview_serve.py"),
        run_name="__main__",
    )
