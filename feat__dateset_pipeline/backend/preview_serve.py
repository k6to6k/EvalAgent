"""Preview entry shim: the platform runs start commands from backend/."""
from pathlib import Path
import runpy

runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "preview_serve.py"), run_name="__main__")
