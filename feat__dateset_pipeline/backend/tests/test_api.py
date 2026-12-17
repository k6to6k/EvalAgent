"""Real API contracts; the initial empty app proves the first red behavior."""
import asyncio
from typing import Any

import httpx
import pytest
from helpers import login, seed_user
from sqlalchemy import func, select

from openkb_s4.main import create_app
from openkb_s4.models import AuditEvent, Job, Session, User, now
from openkb_s4.models_v13 import V13Exposure


async def test_liveness_endpoint_is_registered() -> None:
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/api/s4/v1/health/live")
    await app.state.engine.dispose()
    assert response.status_code == 200
    assert response.json()["status"] == "alive"


async def test_login_logout_csrf_and_role_boundaries(api: tuple[Any, httpx.AsyncClient]) -> None:
    app, client = api
    await seed_user(app, "admin", ["admin"])
    await seed_user(app, "lead", ["lead"])
    assert (await client.get("/api/s4/v1/users")).status_code == 401
    admin_headers = await login(client, "admin")
    response = await client.post("/api/s4/v1/users", json={"username": "new", "password": "test-password-strong", "display_name": "新人", "person_id": "p-new", "roles": ["annotator"]})
    assert response.status_code == 403
    response = await client.post("/api/s4/v1/users", headers=admin_headers, json={"username": "new", "password": "test-password-strong", "display_name": "新人", "person_id": "p-new", "roles": ["annotator"]})
    assert response.status_code == 201
    assert "password_hash" not in response.json()
    assert (await client.get("/api/s4/v1/imports")).status_code == 403
    assert (await client.post("/api/s4/v1/auth/logout", headers=admin_headers)).status_code == 200
    assert (await client.get("/api/s4/v1/auth/me")).status_code == 401
    lead_headers = await login(client, "lead")
    assert (await client.get("/api/s4/v1/users")).status_code == 200
    assert (await client.post("/api/s4/v1/users", headers=lead_headers, json={"username": "bad", "password": "test-password-strong", "display_name": "bad", "person_id": "bad", "roles": ["admin"]})).status_code == 403


async def test_admin_can_assign_s5_without_other_business_permissions(
    api: tuple[Any, httpx.AsyncClient],
) -> None:
    app, client = api
    await seed_user(app, "admin", ["admin"])
    headers = await login(client, "admin")
    created = await client.post("/api/s4/v1/users", headers=headers, json={
        "username": "recipient", "password": "test-password-strong",
        "display_name": "S5 专员", "person_id": "s5-person", "roles": ["s5"],
    })
    assert created.status_code == 201, created.text
    user = created.json()
    assert user["roles"] == ["s5"]
    edited = await client.patch("/api/s4/v1/users/" + user["id"], headers=headers, json={"roles": ["s5"]})
    assert edited.status_code == 200, edited.text
    access = await login(client, "recipient")
    assert (await client.get("/api/s4/v1/auth/me")).json()["user"]["roles"] == ["s5"]
    for path in ("/users", "/audit"):
        assert (await client.get("/api/s4/v1" + path)).status_code == 403
    for path in ("/imports", "/observation-batches", "/me/tasks", "/handoffs"):
        assert (await client.get("/api/s4/v2" + path)).status_code == 403
    assert (await client.post("/api/s4/v2/handoffs", headers=access, json={
        "import_id": "unused",
    })).status_code == 403


async def test_failed_login_is_rate_limited_and_user_deactivation_revokes_session(api: tuple[Any, httpx.AsyncClient]) -> None:
    app, client = api
    user_id = await seed_user(app, "alice", ["annotator"])
    await seed_user(app, "admin", ["admin"])
    for _ in range(3):
        assert (await client.post("/api/s4/v1/auth/login", json={"username": "nobody", "password": "wrong"})).status_code == 401
    assert (await client.post("/api/s4/v1/auth/login", json={"username": "nobody", "password": "wrong"})).status_code == 429
    await login(client, "alice")
    cookie = client.cookies.get("s4_session")
    headers = await login(client, "admin")
    assert (await client.patch(f"/api/s4/v1/users/{user_id}", headers=headers, json={"active": False})).status_code == 200
    client.cookies.set("s4_session", cookie or "", domain="testserver.local", path="/")
    assert (await client.get("/api/s4/v1/auth/me")).status_code == 401


async def test_account_deletion_releases_identity_and_preserves_audit(api: tuple[Any, httpx.AsyncClient]) -> None:
    app, client = api
    app.state.settings.legacy_writes_enabled = False
    admin_id = await seed_user(app, "admin", ["admin"])
    await seed_user(app, "lead", ["lead"])
    target_id = await seed_user(app, "retiring", ["annotator"])
    target_path = f"/api/s4/v1/users/{target_id}"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as retiring:
        await login(retiring, "retiring")
        lead_headers = await login(client, "lead")
        assert (await client.delete(target_path, headers=lead_headers)).status_code == 403
        headers = await login(client, "admin")
        assert (await client.delete(f"/api/s4/v1/users/{admin_id}", headers=headers)).status_code == 409
        for _ in range(2):
            response = await client.delete(target_path, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json() == {"deleted": True}
        assert (await retiring.get("/api/s4/v1/auth/me")).status_code == 401
        assert (await retiring.post("/api/s4/v1/auth/login", json={
            "username": "retiring", "password": "test-password-strong",
        })).status_code == 401

    listing = (await client.get("/api/s4/v1/users")).json()
    assert listing["total"] == 2
    assert {row["username"] for row in listing["items"]} == {"admin", "lead"}
    assert (await client.patch(target_path, headers=headers, json={"active": True})).status_code == 404
    async with app.state.sessions() as db:
        assert await db.get(User, target_id) is None
        assert await db.scalar(select(Session.id).where(Session.user_id == target_id)) is None
        events = await db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.actor_id == admin_id, AuditEvent.object_id == target_id,
            AuditEvent.action == "USER_DELETED",
        ))
        assert events == 1
    recreated = await client.post("/api/s4/v1/users", headers=headers, json={
        "username": "retiring", "person_id": "person-retiring", "display_name": "Recreated",
        "password": "replacement-test-password", "roles": ["annotator"],
    })
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] != target_id


@pytest.mark.parametrize("history", ["job", "exposure"])
async def test_account_with_business_records_cannot_be_deleted(api: tuple[Any, httpx.AsyncClient], history: str) -> None:
    app, client = api
    await seed_user(app, "admin", ["admin"])
    person_id = await seed_user(app, "existing", ["annotator"])
    async with app.state.sessions() as db, db.begin():
        if history == "job":
            db.add(Job(kind="RECONCILE", business_key="account-deletion-test", payload={}, creator_id=person_id))
        else:
            db.add(V13Exposure(person_id="person-existing", family_key="fixture", reason="REVIEW_READ"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as existing:
        await login(existing, "existing")
        headers = await login(client, "admin")
        refused = await client.delete(f"/api/s4/v1/users/{person_id}", headers=headers)
        assert refused.status_code == 409, refused.text
        assert refused.json()["error_code"] == "ACCOUNT_HAS_BUSINESS_RECORDS"
        assert (await existing.get("/api/s4/v1/auth/me")).status_code == 200


async def test_two_admins_cannot_delete_each_other(api: tuple[Any, httpx.AsyncClient]) -> None:
    app, first_client = api
    first_id = await seed_user(app, "first-admin", ["admin"])
    second_id = await seed_user(app, "second-admin", ["admin"])
    first_headers = await login(first_client, "first-admin")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as second_client:
        second_headers = await login(second_client, "second-admin")
        results = await asyncio.gather(
            first_client.delete(f"/api/s4/v1/users/{second_id}", headers=first_headers),
            second_client.delete(f"/api/s4/v1/users/{first_id}", headers=second_headers),
        )
    assert sorted(response.status_code for response in results) == [200, 401]


@pytest.mark.parametrize("display_name", [None, " 核实员甲 "])
async def test_admin_can_restore_deleted_account_with_a_new_password(
    api: tuple[Any, httpx.AsyncClient], display_name: str | None,
) -> None:
    app, client = api
    await seed_user(app, "admin", ["admin"])
    await seed_user(app, "lead", ["lead"])
    target_id = await seed_user(app, "returning", ["annotator"])
    path = f"/api/s4/v1/users/{target_id}"
    new_password = "replacement-test-password"
    admin = await login(client, "admin")
    async with app.state.sessions() as db, db.begin():
        archived_user = await db.get(User, target_id)
        assert archived_user is not None
        archived_user.active = False
        archived_user.deleted_at = now()
    recreate = await client.post("/api/s4/v1/users", headers=admin, json={
        "username": "returning", "person_id": "person-returning", "display_name": "Returning",
        "password": new_password, "roles": ["annotator"],
    })
    assert recreate.status_code == 409
    assert recreate.json()["error_code"] == "DELETED_ACCOUNT_EXISTS"
    archived = (await client.get("/api/s4/v1/users?deleted=true")).json()
    assert archived["total"] == 1 and archived["items"][0]["id"] == target_id
    lead = await login(client, "lead")
    assert (await client.get("/api/s4/v1/users?deleted=true")).status_code == 403
    assert (await client.post(path + "/restore", headers=lead, json={"password": new_password})).status_code == 403
    admin = await login(client, "admin")
    body = {"password": new_password}
    if display_name is not None:
        body["display_name"] = display_name
    restored = await client.post(path + "/restore", headers=admin, json=body)
    assert restored.status_code == 200, restored.text
    assert restored.json()["id"] == target_id
    assert restored.json()["person_id"] == "person-returning"
    expected_name = display_name.strip() if display_name else "returning"
    assert restored.json()["display_name"] == expected_name
    assert restored.json()["roles"] == ["annotator"]
    assert restored.json()["active"] is True
    assert (await client.get("/api/s4/v1/users?deleted=true")).json()["total"] == 0
    login_result = await client.post("/api/s4/v1/auth/login", json={
        "username": "returning", "password": new_password,
    })
    assert login_result.status_code == 200
    assert login_result.json()["user"]["id"] == target_id
    assert login_result.json()["user"]["display_name"] == expected_name


async def test_admin_can_permanently_delete_a_previously_archived_account(api: tuple[Any, httpx.AsyncClient]) -> None:
    app, client = api
    await seed_user(app, "admin", ["admin"])
    target_id = await seed_user(app, "archived", ["annotator"])
    async with app.state.sessions() as db, db.begin():
        archived_user = await db.get(User, target_id)
        assert archived_user is not None
        archived_user.active = False
        archived_user.deleted_at = now()
    headers = await login(client, "admin")
    response = await client.delete(f"/api/s4/v1/users/{target_id}", headers=headers)
    assert response.status_code == 200, response.text
    assert (await client.get("/api/s4/v1/users?deleted=true")).json()["total"] == 0
    async with app.state.sessions() as db:
        assert await db.get(User, target_id) is None


async def test_unexpected_failure_returns_safe_json_without_secret_logs(api: tuple[Any, httpx.AsyncClient], caplog: pytest.LogCaptureFixture) -> None:
    from openkb_s4.db import database
    app, client = api
    async def unavailable() -> None:
        raise RuntimeError("SECRET_RAW_MATERIAL")
    app.dependency_overrides[database] = unavailable
    response = await client.get("/api/s4/v1/users")
    assert response.status_code == 500
    assert response.json()["error_code"] == "INTERNAL_ERROR"
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert "SECRET_RAW_MATERIAL" not in response.text
    assert "SECRET_RAW_MATERIAL" not in caplog.text
