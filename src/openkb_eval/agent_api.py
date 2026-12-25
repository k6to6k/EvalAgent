"""Mount the EvalAgent management API into an existing FastAPI app.

The intelligent-agent code (``evolve``) was written against the legacy
orchestration core and exposes a Flask management blueprint. The latest
console is a FastAPI application, so the blueprint is bridged through a WSGI
mount instead of rewriting the management interface.

Enable by setting ``OPENKB_EVAL_AGENT_DB`` to the agent SQLite database path.
An empty/unset value leaves the console completely unchanged.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any


def mount_agent_api(app: Any, database: str | Path) -> Any:
    """Mount the agent management API under ``/api/v1`` and return its service."""
    from fastapi.middleware.wsgi import WSGIMiddleware

    from .evolve.management.http import create_app as create_agent_app
    from .evolve.management.service import ManagementService

    service = ManagementService(database)
    # create_app() installs the blueprint with the requested prefix. With an
    # empty prefix the mount point itself supplies /api/v1.
    flask_app = create_agent_app(service, prefix="")
    app.mount("/api/v1", WSGIMiddleware(flask_app))
    return service


def mount_agent_api_from_env(app: Any) -> Any | None:
    """Mount the agent API according to ``OPENKB_EVAL_AGENT_DB`` if configured."""
    raw = os.environ.get("OPENKB_EVAL_AGENT_DB", "").strip()
    if not raw:
        return None

    path = Path(raw).expanduser()
    root = Path(
        os.environ.get("OPENKB_EVAL_ROOT")
        or Path(__file__).resolve().parents[2]
    )
    if not path.is_absolute():
        path = root / path
    service = mount_agent_api(app, path)
    # Expose the service for on-demand refresh routes owned by the console.
    app.state.agent_management_service = service
    if os.environ.get("OPENKB_EVAL_AGENT_SYNC", "1") != "0":
        from .agent_sync import sync_latest_runs

        try:
            summary = sync_latest_runs(service.connection, root / "eval" / "report_store.db")
        except Exception as exc:  # noqa: BLE001 - reporting must not break the console
            print(f"[agent-api] latest report-store sync failed: {exc}", file=sys.stderr)
        else:
            if summary["runs"] or summary["reports"] or summary["errors"] or summary["report_errors"]:
                print(
                    "[agent-api] latest report-store sync: "
                    f"runs={summary['runs']} skipped={summary['skipped']} "
                    f"reports={summary['reports']} errors={summary['errors'] + summary['report_errors']}",
                    file=sys.stderr,
                )
    return service
