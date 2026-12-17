"""Serve the built S4 interface and worker against an existing PostgreSQL database."""

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend" / "src"))


async def main() -> None:
    os.environ.setdefault("S4_STATIC_DIR", str(ROOT / "frontend" / "dist"))

    import uvicorn
    from openkb_s4.db import SCHEMA_REVISION
    from openkb_s4.main import create_app
    from openkb_s4.worker import serve as serve_worker
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    app = create_app(enable_preview_drafts=True)
    try:
        async with app.state.engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
    except (OSError, SQLAlchemyError) as exc:
        raise SystemExit(
            f"S4 cannot connect to a migrated PostgreSQL database ({type(exc).__name__}). "
            "Check S4_DATABASE_URL and apply Alembic migrations."
        ) from None
    finally:
        await app.state.engine.dispose()
    if revision != SCHEMA_REVISION:
        raise SystemExit(f"S4 requires database revision {SCHEMA_REVISION}; run alembic upgrade head.")

    port = int(os.environ.get("FLASK_PORT") or os.environ.get("PORT") or 8000)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port))
    async with asyncio.TaskGroup() as tasks:
        worker = tasks.create_task(serve_worker(once=False))
        try:
            await server.serve()
        finally:
            worker.cancel()


if __name__ == "__main__":
    asyncio.run(main())
