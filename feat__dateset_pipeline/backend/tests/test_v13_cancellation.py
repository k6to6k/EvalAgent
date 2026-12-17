"""Cancelling a plan removes its tasks without discarding sealed work."""

from typing import Any

from helpers import login
from sqlalchemy import func, select
from test_v13_workflow import P, setup_v13, source_payload, submit

from openkb_s4.models_v13 import V13Submission
from openkb_s4.services.jobs import enqueue


async def plan(client: Any, headers: dict[str, str], source: str, users: dict[str, str], kind: str) -> str:
    people = {"assignee_ids": [users["v"]]} if kind == "verification" else {
        "annotator_a": users["a"], "annotator_b": users["b"],
    }
    result = await client.post(P + f"/{kind}-batches", headers=headers, json={
        "import_id": source, "dataset": "QA-D1", **people,
    })
    assert result.status_code == 201, result.text
    return result.json()["id"]


async def test_delete_verification_plan_withdraws_open_tasks_and_keeps_seals(historical_api: Any) -> None:
    api = historical_api
    app, client, users, lead, imported = await setup_v13(api, count=2)
    main = await plan(client, lead, imported, users, "verification")
    observation = await plan(client, lead, imported, users, "observation")
    path = P + f"/batches/{main}"

    worker = await login(client, "v")
    tasks = (await client.get(P + "/me/tasks")).json()["items"]
    sealed, opened = tasks
    payload = {"answer": "答案", "reason": "证据"}
    assert (await submit(client, worker, sealed, payload)).status_code == 200
    task_path = P + f"/assignments/{opened['id']}"
    assert (await client.get(task_path + "/availability")).status_code == 204
    assert (await client.delete(path, headers=worker)).status_code == 403

    lead = await login(client, "lead")
    assert (await client.delete(path, headers=lead)).status_code == 204
    assert (await client.delete(path, headers=lead)).status_code == 204
    assert (await client.get(P + "/verification-batches")).json()["total"] == 0
    assert (await client.get(P + f"/batches/{observation}")).status_code == 200
    assert (await client.get(P + f"/imports/{imported}")).status_code == 200

    worker = await login(client, "v")
    assert (await client.get(P + "/me/tasks")).json()["total"] == 0
    for endpoint in (task_path, task_path + "/availability", task_path + "/next"):
        assert (await client.get(endpoint)).json()["error_code"] == "PLAN_CANCELLED"
    draft = await client.patch(task_path + "/draft", headers=worker, json={
        "phase": "BLIND", "version": 0, "payload": payload,
    })
    assert draft.json()["error_code"] == "PLAN_CANCELLED"
    assert (await submit(client, worker, opened, payload)).json()["error_code"] == "PLAN_CANCELLED"
    async with app.state.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(V13Submission)) == 1

    lead = await login(client, "lead")
    fresh = await plan(client, lead, imported, users, "verification")
    assert fresh != main
    assert (await client.get(P + f"/batches/{fresh}")).json()["round"] == 2


async def test_delete_import_withdraws_both_observers_and_primary_tasks(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead, imported = await setup_v13(api, count=1)
    await plan(client, lead, imported, users, "verification")
    observation = await plan(client, lead, imported, users, "observation")
    assert (await client.delete(P + f"/batches/{observation}", headers=lead)).status_code == 204
    assert (await client.get(P + "/verification-batches")).json()["total"] == 1
    assert (await client.get(P + f"/imports/{imported}/report")).json()["sample_plans"] == []
    for person in ("a", "b"):
        await login(client, person)
        assert (await client.get(P + "/me/tasks")).json()["total"] == 0

    lead = await login(client, "lead")
    await plan(client, lead, imported, users, "observation")
    path = P + f"/imports/{imported}"
    assert (await client.delete(path, headers=lead)).status_code == 204
    assert (await client.get(P + "/imports")).json()["total"] == 0
    assert (await client.get(P + "/observation-batches")).json()["total"] == 0
    assert (await client.get(P + "/verification-batches")).json()["total"] == 0
    assert (await client.get(path)).status_code == 404
    replay = await client.post(P + "/imports", headers=lead, json=source_payload(1))
    assert replay.json()["error_code"] == "IMPORT_CANCELLED"
    for person in ("v", "a", "b"):
        await login(client, person)
        assert (await client.get(P + "/me/tasks")).json()["total"] == 0


async def test_handoff_in_progress_protects_source_and_plans(historical_api: Any) -> None:
    api = historical_api
    app, client, users, lead, imported = await setup_v13(api, count=1)
    observation = await plan(client, lead, imported, users, "observation")
    async with app.state.sessions() as db, db.begin():
        await enqueue(db, "EXPORT_V13", "test-pending-handoff", users["lead"], {"import_id": imported})
    for path in (f"/imports/{imported}", f"/batches/{observation}"):
        response = await client.delete(P + path, headers=lead)
        assert response.status_code == 409
        assert response.json()["error_code"] == "HANDOFF_LOCKED"
