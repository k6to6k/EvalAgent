"""Annotators see their own source folders and only currently visible tasks."""

from typing import Any

import pytest
from helpers import login
from test_v13_cancellation import plan
from test_v13_workflow import P, setup_v13, source_payload, submit

from openkb_s4.services.jobs import enqueue


async def test_task_folders_sort_by_dispatch_and_scope_the_task_list(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead, first = await setup_v13(api, count=2)
    second = (await client.post(P + "/imports", headers=lead, json={
        **source_payload(1), "batch_id": "FOLLOWUP",
    })).json()["id"]
    await plan(client, lead, second, users, "verification")
    await plan(client, lead, first, users, "verification")
    await plan(client, lead, first, users, "observation")

    await login(client, "v")
    folders = (await client.get(P + "/me/task-batches")).json()
    assert folders["total"] == 2
    assert [row["import_id"] for row in folders["items"]] == [second, first]
    assert [row["source_batch_id"] for row in folders["items"]] == ["FOLLOWUP", "V13-TEST"]
    assert [row["open_tasks"] for row in folders["items"]] == [1, 2]
    page = (await client.get(P + "/me/task-batches?limit=1&offset=1")).json()
    assert [row["import_id"] for row in page["items"]] == [first] and page["total"] == 2
    tasks = (await client.get(P + f"/me/tasks?import_id={first}")).json()
    assert tasks["total"] == 2
    assert all(row["import_id"] == first and row["source_batch_id"] == "V13-TEST" for row in tasks["items"])

    await login(client, "a")
    assert (await client.get(P + "/me/task-batches?workflow_kind=VERIFICATION")).json()["total"] == 0
    assert (await client.get(P + f"/me/tasks?import_id={second}")).json()["items"] == []


async def test_pause_and_resume_keep_drafts_and_do_not_clear_a_nested_pause(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead, imported = await setup_v13(api, count=1)
    primary = await plan(client, lead, imported, users, "verification")
    await plan(client, lead, imported, users, "observation")
    source_pause = P + f"/imports/{imported}/task-pause"
    plan_pause = P + f"/batches/{primary}/task-pause"
    annotator = await login(client, "v")
    task = (await client.get(P + "/me/tasks")).json()["items"][0]
    task_path = P + f"/assignments/{task['id']}"
    draft = {"phase": "BLIND", "version": 0, "payload": {"answer": "草稿", "reason": "原文"}}
    assert (await client.patch(task_path + "/draft", headers=annotator, json=draft)).status_code == 200
    assert (await client.put(plan_pause, headers=annotator, json={"paused": True})).status_code == 403

    lead = await login(client, "lead")
    paused = await client.put(plan_pause, headers=lead, json={"paused": True})
    assert paused.status_code == 200, paused.text
    assert paused.json()["tasks_paused_at"]
    assert (await client.put(source_pause, headers=lead, json={"paused": True})).status_code == 200
    for person in ("a", "b", "v"):
        await login(client, person)
        assert (await client.get(P + "/me/task-batches")).json()["items"] == []
        assert (await client.get(P + "/me/tasks")).json()["items"] == []
    annotator = await login(client, "v")
    for path in (task_path, task_path + "/availability", task_path + "/next"):
        assert (await client.get(path)).json()["error_code"] == "TASK_PAUSED"
    assert (await client.patch(task_path + "/draft", headers=annotator, json=draft)).json()["error_code"] == "TASK_PAUSED"
    assert (await submit(client, annotator, task, draft["payload"])).json()["error_code"] == "TASK_PAUSED"

    lead = await login(client, "lead")
    assert (await client.put(source_pause, headers=lead, json={"paused": False})).status_code == 200
    await login(client, "a")
    assert (await client.get(P + "/me/tasks")).json()["total"] == 1
    await login(client, "v")
    assert (await client.get(P + "/me/tasks")).json()["total"] == 0
    lead = await login(client, "lead")
    assert (await client.put(plan_pause, headers=lead, json={"paused": False})).status_code == 200
    await login(client, "v")
    detail = (await client.get(task_path)).json()
    assert detail["draft"]["payload"] == draft["payload"] and detail["status"] == "OPEN"


@pytest.mark.parametrize("protection", ["RETURNED_TO_S2", "HANDOFF_LOCKED"])
async def test_protected_sources_can_pause_work_without_changing_their_workflow(historical_api: Any, protection: str) -> None:
    api = historical_api
    app, client, users, lead, imported = await setup_v13(api, count=1)
    primary = await plan(client, lead, imported, users, "verification")
    if protection == "RETURNED_TO_S2":
        returned = await client.post(P + "/quality-actions", headers=lead, json={
            "batch_id": primary, "kind": "RETURN_TO_S2", "reason": "保留原退回记录",
        })
        assert returned.status_code == 201, returned.text
    else:
        async with app.state.sessions() as db, db.begin():
            await enqueue(db, "EXPORT_V13", "test-pause-handoff", users["lead"], {"import_id": imported})
    path = P + f"/imports/{imported}"
    assert (await client.delete(path, headers=lead)).json()["error_code"] == protection
    state_before = (await client.get(path)).json()["status"]
    assert (await client.put(path + "/task-pause", headers=lead, json={"paused": True})).status_code == 200
    assert (await client.get(path)).json()["status"] == state_before
    await login(client, "v")
    assert (await client.get(P + "/me/tasks")).json()["items"] == []
