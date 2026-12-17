"""A genuine historical primary review supplies one seat without reusing a sample."""

import json
from typing import Any

from helpers import login, seed_user
from test_groups_relabel_learning import annotate, grouped_source
from test_v13_workflow import P, review, submit

from openkb_s4.api import v13
from openkb_s4.worker import run_once


async def test_old_primary_carryover(historical_api: Any, monkeypatch: Any) -> None:
    app, client = historical_api
    users = {
        name: await seed_user(app, name, ["lead" if name == "lead" else "annotator"])
        for name in ("lead", "old-a", "old-sample-a", "old-sample-b", "new-b", "new-c", "new-d")
    }
    headers = await login(client, "lead")
    source = grouped_source()
    created = await client.post(P + "/imports", headers=headers, json=source)
    assert created.status_code == 201, created.text
    identity = created.json()["id"]
    assert not created.json()["full_dual"]
    params = {"import_id": identity, "dataset": "QA-D1"}
    primary = await client.post(
        P + "/verification-batches",
        headers=headers,
        json={**params, "assignee_ids": [users["old-a"]]},
    )
    assert primary.status_code == 201, primary.text
    sample = await client.post(
        P + "/observation-batches",
        headers=headers,
        json={
            **params,
            "annotator_a": users["old-sample-a"],
            "annotator_b": users["old-sample-b"],
        },
    )
    assert sample.status_code == 201, sample.text
    headers = await login(client, "old-a")
    tasks = (await client.get(P + "/me/tasks")).json()["items"]
    own = next(row for row in tasks if row["unit_id"] == source["units"][0]["unit_id"])
    assert (
        await submit(client, headers, own, {"answer": "按原文作答", "reason": "读取原文"})
    ).status_code == 200
    task = (await client.get(P + "/assignments/" + own["id"])).json()
    sealed = await submit(client, headers, task, review(task))
    assert sealed.status_code == 200, sealed.text

    # Seal the original sample so the new report must actively exclude real observations.
    sample_id = sample.json()["id"]
    for name in ("old-sample-a", "old-sample-b"):
        headers = await login(client, name)
        tasks = (await client.get(P + "/me/tasks")).json()["items"]
        for row in tasks:
            assert (
                await submit(client, headers, row, {"answer": "原抽样作答", "reason": "原流程"})
            ).status_code == 200
    headers = await login(client, "lead")
    assert (
        await client.post(
            P + "/observation-batches/" + sample_id + "/release-review", headers=headers
        )
    ).status_code == 200
    for name in ("old-sample-a", "old-sample-b"):
        headers = await login(client, name)
        tasks = (await client.get(P + "/me/tasks")).json()["items"]
        for row in tasks:
            detail = (await client.get(P + "/assignments/" + row["id"])).json()
            assert (
                await submit(client, headers, detail, review(detail, wrong=name == "old-sample-b"))
            ).status_code == 200
    headers = await login(client, "lead")
    original = await client.post(
        P + "/observation-batches/" + sample_id + "/observe", headers=headers
    )
    assert original.status_code == 200 and original.json()["action"] == "RETURN_TO_S2", (
        original.text
    )

    monkeypatch.setattr(v13, "NEW_IMPORT_FULL_DUAL", True)
    headers = await login(client, "lead")
    promoted = await client.post(
        P + "/imports/" + identity + "/upgrade-full-dual", headers=headers, json={}
    )
    assert promoted.status_code == 200 and promoted.json()["retained"] == 1, promoted.text
    data = (await client.get(P + "/imports/" + identity)).json()
    assert data["full_dual"] and [r["unit_id"] for r in data["retained_primary"]] == [
        own["unit_id"]
    ]
    migrated = await client.post(
        P + "/observation-batches",
        headers=headers,
        json={
            **params,
            "annotator_a": users["old-a"],
            "annotator_b": users["new-b"],
            "carry_primary": True,
            "unit_ids": [own["unit_id"]],
        },
    )
    assert migrated.status_code == 201, migrated.text
    batch = migrated.json()
    a, b = sorted(batch["assignments"], key=lambda row: row["seat"])
    assert (a["phase"], a["status"], b["phase"], b["status"]) == (
        "REVIEW",
        "SEALED",
        "BLIND",
        "OPEN",
    )
    assert (
        batch["sample_ledger"]["retained_primary"][own["unit_id"]]["review_id"]
        == sealed.json()["id"]
    )
    report = (await client.get(P + "/imports/" + identity + "/report")).json()
    assert (
        report["n"] == 1
        and report["paired_completed"] == 0
        and report["observation_completed"] == 0
    )
    plans = (await client.get(P + "/observation-batches")).json()["items"]
    assert {x["id"] for x in plans} == {batch["id"]}
    headers = await login(client, "new-b")
    task = (await client.get(P + "/assignments/" + b["id"])).json()
    assert "gold" not in task
    assert (
        await submit(client, headers, task, {"answer": "按本人观察作答", "reason": "已查原文"})
    ).status_code == 200
    task = (await client.get(P + "/assignments/" + b["id"])).json()
    checked = await submit(client, headers, task, review(task))
    assert checked.status_code == 200, checked.text
    headers = await login(client, "lead")
    outcome = await client.post(
        P + "/observation-batches/" + batch["id"] + "/observe", headers=headers
    )
    assert outcome.status_code == 200 and outcome.json()["pair_count"] == 1, outcome.text
    report = (await client.get(P + "/imports/" + identity + "/report")).json()
    assert (
        report["verification_completed"] == 1
        and "FULL_DUAL_COVERAGE_INCOMPLETE" in report["content_blockers"]
    )

    remaining = next(u["unit_id"] for u in source["units"] if u["unit_id"] != own["unit_id"])
    added = await client.post(
        P + "/observation-batches",
        headers=headers,
        json={
            **params,
            "annotator_a": users["new-c"],
            "annotator_b": users["new-d"],
            "unit_ids": [remaining],
        },
    )
    assert added.status_code == 201, added.text
    for name in ("new-c", "new-d"):
        await annotate(client, name, added.json(), users[name])
    headers = await login(client, "lead")
    result = await client.post(
        P + "/observation-batches/" + added.json()["id"] + "/observe", headers=headers
    )
    assert result.status_code == 200, result.text
    requested = await client.post(P + "/handoffs", headers=headers, json={"import_id": identity})
    assert requested.status_code == 202, requested.text
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + requested.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    archive = P + "/handoffs/" + job["result"]["handoff_id"]
    assert (await client.get(archive + "/archive.zip")).status_code == 200
    rows = (await client.get(archive + "/files/iaa_records.jsonl")).text.splitlines()
    exported = [json.loads(row) for row in rows]
    assert {row["observation_batch_id"] for row in exported} == {batch["id"], added.json()["id"]}
    old = next(row["original_primary"] for row in exported if row["unit_id"] == own["unit_id"])
    assert old["review_id"] == sealed.json()["id"]


async def test_original_owners_are_cross_assigned_and_draft_preserved(
    historical_api: Any, monkeypatch: Any
) -> None:
    app, client = historical_api
    users = {
        name: await seed_user(app, name, ["lead" if name == "lead" else "annotator"])
        for name in ("lead", "a", "b")
    }
    headers = await login(client, "lead")
    source = grouped_source()
    imported = await client.post(P + "/imports", headers=headers, json=source)
    identity = imported.json()["id"]
    ids = [u["unit_id"] for u in source["units"]]
    primary = await client.post(
        P + "/verification-batches",
        headers=headers,
        json={
            "import_id": identity,
            "dataset": "QA-D1",
            "unit_assignees": {ids[0]: users["a"], ids[1]: users["b"]},
        },
    )
    assert primary.status_code == 201, primary.text
    rows = primary.json()["assignments"]
    old_a = next(x for x in rows if x["user_id"] == users["a"])
    old_b = next(x for x in rows if x["user_id"] == users["b"])
    headers = await login(client, "a")
    task = (await client.get(P + "/assignments/" + old_a["id"])).json()
    blind = await submit(client, headers, task, {"answer": "原独立答案", "reason": "原始理由"})
    assert blind.status_code == 200, blind.text
    task = (await client.get(P + "/assignments/" + old_a["id"])).json()
    sealed = await submit(client, headers, task, review(task))
    assert sealed.status_code == 200, sealed.text
    headers = await login(client, "b")
    draft = await client.patch(
        P + "/assignments/" + old_b["id"] + "/draft",
        headers=headers,
        json={
            "phase": "BLIND",
            "version": 0,
            "payload": {"answer": "保留的草稿", "reason": "未完成的理由"},
        },
    )
    assert draft.status_code == 200, draft.text
    monkeypatch.setattr(v13, "NEW_IMPORT_FULL_DUAL", True)
    headers = await login(client, "lead")
    resumed = await client.post(
        P + "/imports/" + identity + "/resume-original-pairs", headers=headers, json={}
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["original_count"] == 2 and resumed.json()["retained_count"] == 1
    repeated = await client.post(
        P + "/imports/" + identity + "/resume-original-pairs", headers=headers, json={}
    )
    assert repeated.status_code == 200 and repeated.json()["groups"] == []
    plans = (await client.get(P + "/observation-batches")).json()["items"]
    pairs = {item["selected_ids"][0]: item for item in plans}
    left = {x["seat"]: x for x in pairs[ids[0]]["assignments"]}
    right = {x["seat"]: x for x in pairs[ids[1]]["assignments"]}
    assert (left["A"]["user_id"], left["B"]["user_id"], left["A"]["status"]) == (
        users["a"],
        users["b"],
        "SEALED",
    )
    assert (right["A"]["user_id"], right["B"]["user_id"], right["A"]["status"]) == (
        users["b"],
        users["a"],
        "OPEN",
    )
    headers = await login(client, "b")
    own = (await client.get(P + "/assignments/" + right["A"]["id"])).json()
    assert own["draft"]["payload"]["answer"] == "保留的草稿"
    other = (await client.get(P + "/assignments/" + left["B"]["id"])).json()
    assert "gold" not in other and "original_primary" not in other
    response = await submit(client, headers, other, {"answer": "独立核对", "reason": "原文"})
    assert response.status_code == 200, response.text
    other = (await client.get(P + "/assignments/" + left["B"]["id"])).json()
    checked = await submit(client, headers, other, review(other))
    assert checked.status_code == 200, checked.text
    headers = await login(client, "lead")
    observed = await client.post(
        P + "/observation-batches/" + pairs[ids[0]]["id"] + "/observe", headers=headers
    )
    assert observed.status_code == 200, observed.text
    report = (await client.get(P + "/imports/" + identity + "/report")).json()
    assert report["paired_completed"] == 1 and report["verification_completed"] == 1
