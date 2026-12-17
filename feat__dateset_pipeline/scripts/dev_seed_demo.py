"""Idempotent demo seed for the local dev environment started by dev-linux.sh.

Synthetic demo data only: never present these units, users or metrics as real
annotation evidence. Requires S4_* environment variables (set by dev-linux.sh)
and an already-migrated schema (alembic upgrade head).
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND / "src"))

import httpx  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from openkb_s4.config import Settings  # noqa: E402
from openkb_s4.db import SCHEMA_REVISION, make_sessions  # noqa: E402
from openkb_s4.main import create_app  # noqa: E402

PASSWORD = os.environ.get("S4_DEMO_PASSWORD", "s4demo-123456")


def demo_payload(count: int = 12) -> dict:
    return {
        "contract_version": "openkb.s3-s4.v1",
        "mode": "demo",
        "batch_id": "DEMO-DEV-LINUX-001",
        "source_revision": "r1",
        "units": [
            {
                "unit_id": f"QA-D1-{i:04}",
                "dataset": "QA-D1",
                "difficulty": ["简单", "中等", "困难"][i % 3],
                "question": f"第{i}条演示材料的审核结论是什么？",
                "gold": {
                    "answer_points": ["演示正确要点", "演示待修订要点"],
                    "gold_doc_ids": [f"doc-{i}"],
                    "answerable": "answerable",
                },
                "contexts": [
                    {
                        "doc_id": f"doc-{i}",
                        "text": "仅供本地演示的合成原文，包含足够审核范围。",
                        "title": "合成演示原文",
                    }
                ],
                "metadata": {"generation_model": "synthetic-demo"},
            }
            for i in range(count)
        ],
    }


async def main() -> None:
    settings = Settings()
    engine, _ = make_sessions(settings.database_url)
    async with engine.connect() as conn:
        revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != SCHEMA_REVISION:
            raise SystemExit(f"schema revision {revision!r} != {SCHEMA_REVISION!r}; run alembic upgrade head first")
    await engine.dispose()

    app = create_app(settings)

    from openkb_s4.domain.contracts import canonical_sha256
    from openkb_s4.domain.profiles import baseline_snapshot, list_profiles
    from openkb_s4.models import AnnotationBatch, Heartbeat, ProfileRevision, User
    from openkb_s4.security import hash_password

    async with app.state.sessions() as db, db.begin():
        if not await db.get(Heartbeat, "worker"):
            db.add(Heartbeat(name="worker"))
        if not await db.scalar(select(ProfileRevision).limit(1)):
            for profile in list_profiles():
                snapshot = baseline_snapshot(profile["dataset"])
                db.add(ProfileRevision(
                    dataset=profile["dataset"], version=snapshot["version"],
                    manual_version=snapshot["manual_version"], snapshot=snapshot,
                    canonical_hash=canonical_sha256(snapshot), state="APPROVED",
                    approval=snapshot["approval"]))
        for name, roles in {"admin": ["admin"], "lead": ["lead"],
                            "a": ["annotator"], "b": ["annotator"]}.items():
            if not await db.scalar(select(User).where(User.username == name)):
                db.add(User(username=name, display_name="演示" + name,
                            person_id=f"person-demo-{name}", roles=roles,
                            password_hash=hash_password(PASSWORD)))
        if await db.scalar(select(AnnotationBatch).limit(1)):
            print("SEED_SKIP: demo batch already exists")
            await app.state.engine.dispose()
            return

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/s4/v1/auth/login",
                                     json={"username": "lead", "password": PASSWORD})
        assert response.status_code == 200, response.text
        lead_headers = {"X-CSRF-Token": response.json()["csrf_token"]}
        response = await client.post("/api/s4/v1/imports", headers=lead_headers,
                                     json=demo_payload())
        assert response.status_code == 202, response.text

    from openkb_s4.worker import run_once
    await run_once(app.state.sessions, app.state.settings)

    async with app.state.sessions() as db:
        from openkb_s4.models import SourceImport, User
        imported = await db.scalar(select(SourceImport).order_by(SourceImport.created_at))
        assert imported is not None
        import_id = imported.id
        id_a = (await db.scalar(select(User).where(User.username == "a"))).id
        id_b = (await db.scalar(select(User).where(User.username == "b"))).id

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/s4/v1/auth/login",
                                     json={"username": "lead", "password": PASSWORD})
        lead_headers = {"X-CSRF-Token": response.json()["csrf_token"]}
        response = await client.post("/api/s4/v1/annotation-batches", headers=lead_headers,
                                     json={"import_id": import_id, "dataset": "QA-D1",
                                           "annotator_a": id_a, "annotator_b": id_b, "seed": 42})
        assert response.status_code == 201, response.text
        response = await client.post("/api/s4/v1/auth/login",
                                     json={"username": "a", "password": PASSWORD})
        headers_a = {"X-CSRF-Token": response.json()["csrf_token"]}
        tasks = (await client.get("/api/s4/v1/me/tasks", headers=headers_a)).json()["items"]
        print(f"SEED_OK: tasks_a={len(tasks)}")

    await app.state.engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
