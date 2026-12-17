"""Real PostgreSQL regression cases for full verification vs sampled observation."""

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import httpx
import pytest
from helpers import login, seed_user

P = "/api/s4/v2"


def source_payload(count: int = 12) -> dict[str, Any]:
    return {
        "contract_version": "openkb.s3-s4.v2", "mode": "demo",
        "batch_id": "V13-TEST", "source_revision": "r1",
        "units": [{
            "unit_id": f"QA-D1-v13-{i}", "dataset": "QA-D1",
            "difficulty": ["easy", "medium", "hard"][i % 3],
            "question": f"合成服务{i}的期限是什么？",
            "contexts": [{"doc_id": f"doc-{i}", "text": "服务须五日办理。渠道须指定表单。"}],
            "gold": {"answer_points": ["五日办理", "指定表单"],
                     "gold_doc_ids": [f"doc-{i}"], "relevance_grades": [{"doc_id": f"doc-{i}", "grade": 3}],
                     "ranking_annotations": [], "expected_refusal": False, "absence_reason": None},
            "metadata": {"generation_model": "synthetic-demo"},
        } for i in range(count)],
    }


async def setup_v13(api: Any, count: int = 12) -> tuple[Any, Any, dict[str, str], dict[str, str], str]:
    app, client = api
    users = {name: await seed_user(app, name, roles) for name, roles in {
        "lead": ["lead"], "v": ["annotator"], "a": ["annotator"],
        "b": ["annotator"], "other": ["annotator"], "verifier": ["verifier"],
    }.items()}
    headers = await login(client, "lead")
    response = await client.post(P + "/imports", headers=headers, json=source_payload(count))
    assert response.status_code == 201, response.text
    return app, client, users, headers, response.json()["id"]


def review(detail: dict[str, Any], wrong: bool = False) -> dict[str, Any]:
    from hashlib import sha256
    doc = detail["material"]["contexts"][0]
    locator = {"doc_id": doc["doc_id"], "context_sha256": sha256(doc["text"].encode()).hexdigest(),
               "start": 0, "end": 7, "quote": doc["text"][:7]}
    return {
        "review_version": "openkb.s4-review.v3", "workflow_kind": detail["workflow_kind"],
        "verdict": "NEEDS_REVISION" if wrong else "VERIFIED", "point_labels": {"P001": "correct", "P002": "wrong" if wrong else "correct"},
        "point_reasons": {"P001": "已核原文", "P002": "核对渠道"},
        "point_evidence": {"P001": [locator], "P002": [] if wrong else [locator]},
        "point_search_scope": {"P002": [doc["doc_id"]]} if wrong else {},
        "evidence_assessments": {doc["doc_id"]: {"grade": 3, "reason": "直接支持", "locators": [locator], "intent": "KEEP_GOLD"}},
        "expected_refusal": False, "absence_reason": None,
        "expected_refusal_reason": "材料可答", "reason": "独立核实完成",
        "specialized_review": {},
    }


async def submit(client: Any, headers: dict[str, str], task: dict[str, Any], payload: dict[str, Any],
                 *, key: str | None = None, base: str | None = None) -> Any:
    body = {"phase": task["phase"], "content_revision": task["content_revision"],
            "profile_version": task["profile_version"], "payload": payload}
    if base is not None:
        body["base_submission_id"] = base
    return await client.post(P + f"/assignments/{task['id']}/submit",
                             headers={**headers, "Idempotency-Key": key or task["id"] + task["phase"]}, json=body)


@pytest.mark.asyncio
async def test_owner_can_amend_a_sealed_review_without_overwriting_history(historical_api: Any) -> None:
    api = historical_api
    from sqlalchemy import select

    from openkb_s4.models_v13 import V13Submission

    app, client, users, headers, imported = await setup_v13(api, count=1)
    batch = await client.post(P + "/verification-batches", headers=headers, json={
        "import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]],
    })
    assert batch.status_code == 201, batch.text
    headers = await login(client, "v")
    task = (await client.get(P + "/me/tasks")).json()["items"][0]
    independent = {"answer": "独立答案", "reason": "查阅原文"}
    blind = await submit(client, headers, task, independent)
    assert blind.status_code == 200
    assert (await submit(client, headers, task, independent, key="edit-blind", base=blind.json()["id"])).status_code != 200
    url = P + f"/assignments/{task['id']}"
    task = (await client.get(url)).json()
    original = await submit(client, headers, task, review(task))
    assert original.status_code == 200
    base = original.json()["id"]
    task = (await client.get(url)).json()
    assert task["own_submission_id"] == base and task["review_edit_block"] is None

    foreign = await login(client, "b")
    payload = review(task, wrong=True)
    assert (await submit(client, foreign, task, payload, key="foreign", base=base)).status_code == 404
    headers = await login(client, "v")
    amended = await submit(client, headers, task, payload, key="owner-amend", base=base)
    assert amended.status_code == 200, amended.text
    assert amended.json()["id"] != base
    assert (await submit(client, headers, task, payload, key="owner-amend", base=base)).json() == amended.json()
    mismatched_replay = await submit(client, headers, task, payload, key="owner-amend", base=amended.json()["id"])
    assert mismatched_replay.status_code == 409 and mismatched_replay.json()["error_code"] == "REVIEW_VERSION_CONFLICT"
    stale = await submit(client, headers, task, review(task), key="other-tab", base=base)
    assert stale.status_code == 409 and stale.json()["error_code"] == "REVIEW_VERSION_CONFLICT"
    updated = (await client.get(url)).json()
    assert updated["own_submission"] == payload and updated["own_blind"] == independent

    await login(client, "lead")
    report = (await client.get(P + f"/imports/{imported}/report")).json()
    assert report["verification_completed"] == 0
    batch_detail = (await client.get(P + f"/batches/{batch.json()['id']}")).json()
    assert batch_detail["review_submitted"] == 1
    async with app.state.sessions() as db:
        refs = list((await db.scalars(select(V13Submission).where(
            V13Submission.assignment_id == task["id"], V13Submission.phase == "REVIEW",
        ))).all())
    assert {row.id for row in refs} == {base, amended.json()["id"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_fill", [True, False])
async def test_verification_plan_assigns_exact_units_to_reviewer(historical_api: Any, auto_fill: bool) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api, count=3)
    url = P + "/verification-batches"
    base = {"import_id": imported, "dataset": "QA-D1", "assignee_ids": []}
    response = await client.post(url, headers=headers, json={
        **base, "unit_assignees": {"QA-D1-outside": users["a"]},
    })
    assert response.status_code == 422 and response.json()["error_code"] == "ASSIGNMENT_UNIT_OUT_OF_SCOPE"
    response = await client.post(url, headers=headers, json={
        **base, "unit_assignees": {"QA-D1-v13-0": users["a"]},
    })
    assert response.status_code == 422 and response.json()["error_code"] == "UNASSIGNED_VERIFICATION_UNITS"

    requested = {"QA-D1-v13-0": users["a"], "QA-D1-v13-2": users["b"]}
    if not auto_fill:
        requested["QA-D1-v13-1"] = users["v"]
    response = await client.post(url, headers=headers, json={
        **base, "unit_assignees": requested, "assignee_ids": [users["v"]] if auto_fill else [],
    })
    assert response.status_code == 201, response.text
    assert response.json()["N"] == 3
    assert {row["unit_id"]: row["user_id"] for row in response.json()["assignments"]} == {
        "QA-D1-v13-0": users["a"], "QA-D1-v13-1": users["v"], "QA-D1-v13-2": users["b"],
    }
    for name, index in (("a", 0), ("v", 1), ("b", 2)):
        await login(client, name)
        items = (await client.get(P + "/me/tasks")).json()["items"]
        assert [item["unit_id"] for item in items] == [f"QA-D1-v13-{index}"]


@pytest.mark.asyncio
async def test_next_assignment_skips_paused_sealed_and_other_users(historical_api: Any) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api, count=5)
    created = await client.post(P + "/verification-batches", headers=headers, json={
        "import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]],
        "unit_assignees": {"QA-D1-v13-4": users["a"]},
    })
    assert created.status_code == 201, created.text
    headers = await login(client, "v")
    current, paused, completed, following = (await client.get(P + "/me/tasks")).json()["items"]
    assert (await client.get(P + f"/assignments/{following['id']}/next")).json() == {"assignment_id": current["id"]}
    issue = await client.post(P + "/issues", headers=headers, json={
        "unit_index_id": paused["unit_index_id"], "reason": "材料缺页",
    })
    assert issue.status_code == 201, issue.text

    for task in (current, completed):
        assert (await submit(client, headers, task, {"answer": "独立答案", "reason": "查阅原文"})).status_code == 200
        detail = (await client.get(P + f"/assignments/{task['id']}")).json()
        assert (await submit(client, headers, detail, review(detail))).status_code == 200

    next_url = P + f"/assignments/{current['id']}/next"
    response = await client.get(next_url)
    assert response.status_code == 200, response.text
    assert response.json() == {"assignment_id": following["id"]}
    assert (await client.get(P + f"/assignments/{following['id']}/next")).json() == {"assignment_id": None}
    await login(client, "a")
    assert (await client.get(next_url)).status_code == 404


@pytest.mark.asyncio
async def test_next_assignment_skips_review_blocked_by_related_blind_work(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead_headers, imported = await setup_v13(api, count=3)
    batch = {"import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]]}
    assert (await client.post(P + "/verification-batches", headers=lead_headers, json=batch)).status_code == 201
    headers = await login(client, "v")
    current, blocked, following = (await client.get(P + "/me/tasks")).json()["items"]
    independent = {"answer": "独立答案", "reason": "查阅原文"}
    assert (await submit(client, headers, blocked, independent)).status_code == 200

    lead_headers = await login(client, "lead")
    related_source = source_payload(3)
    related_source["batch_id"] = "V13-RELATED"
    related_unit = next(unit for unit in related_source["units"] if unit["unit_id"] == blocked["unit_id"])
    related_source["units"] = [{**related_unit, "question": "同族单位的新独立任务"}]
    imported_related = await client.post(P + "/imports", headers=lead_headers, json=related_source)
    assert imported_related.status_code == 201, imported_related.text
    related_batch = await client.post(P + "/verification-batches", headers=lead_headers,
                                      json={**batch, "import_id": imported_related.json()["id"]})
    assert related_batch.status_code == 201, related_batch.text

    headers = await login(client, "v")
    denied = await client.get(P + f"/assignments/{blocked['id']}")
    assert denied.status_code == 409 and denied.json()["error_code"] == "FAMILY_BLIND_INCOMPLETE"
    url = P + f"/assignments/{current['id']}/next"
    assert (await client.get(url)).json() == {"assignment_id": following["id"]}

    related_id = related_batch.json()["id"]
    related_task = next(task for task in (await client.get(P + "/me/tasks")).json()["items"]
                        if task["batch_id"] == related_id)
    assert (await submit(client, headers, related_task, independent)).status_code == 200
    assert (await client.get(url)).json() == {"assignment_id": blocked["id"]}


@pytest.mark.asyncio
async def test_two_annotators_can_open_save_and_seal_at_the_same_time(historical_api: Any) -> None:
    api = historical_api
    app, lead, users, headers, imported = await setup_v13(api, count=2)
    batch = await lead.post(P + "/verification-batches", headers=headers, json={
        "import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"], users["a"]],
    })
    assert batch.status_code == 201, batch.text

    async with AsyncExitStack() as stack:
        clients = [
            await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
            )
            for _ in range(2)
        ]
        csrf = await asyncio.gather(*(login(client, name) for client, name in zip(clients, ("v", "a"), strict=True)))
        listings = await asyncio.gather(*(client.get(P + "/me/tasks") for client in clients))
        assert [reply.status_code for reply in listings] == [200, 200]
        assert [len(reply.json()["items"]) for reply in listings] == [1, 1]
        paths = [P + "/assignments/" + reply.json()["items"][0]["id"] for reply in listings]
        opened = await asyncio.gather(*(client.get(path) for client, path in zip(clients, paths, strict=True)))
        assert [reply.status_code for reply in opened] == [200, 200]
        assert len({reply.json()["unit_id"] for reply in opened}) == 2

        payload = {"answer": "独立回答", "reason": "查阅授权原文"}
        drafts = await asyncio.gather(*(
            client.patch(path + "/draft", headers=token, json={"version": 0, "phase": "BLIND", "payload": payload})
            for client, path, token in zip(clients, paths, csrf, strict=True)
        ))
        assert [reply.status_code for reply in drafts] == [200, 200]
        assert [reply.json()["version"] for reply in drafts] == [1, 1]
        sealed = await asyncio.gather(*(
            submit(client, token, task.json(), payload)
            for client, token, task in zip(clients, csrf, opened, strict=True)
        ))
        assert [reply.status_code for reply in sealed] == [200, 200]
        assert len({reply.json()["id"] for reply in sealed}) == 2
        review_tasks = await asyncio.gather(*(client.get(path) for client, path in zip(clients, paths, strict=True)))
        assert [reply.status_code for reply in review_tasks] == [200, 200]
        assert [reply.json()["phase"] for reply in review_tasks] == ["REVIEW", "REVIEW"]


@pytest.mark.asyncio
async def test_v13_all_units_have_main_tasks_and_partial_completion_never_ready(historical_api: Any) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api)
    response = await client.post(P + "/verification-batches", headers=headers,
                                 json={"import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]]})
    assert response.status_code == 201, response.text
    headers = await login(client, "v")
    tasks = (await client.get(P + "/me/tasks?workflow_kind=VERIFICATION")).json()["items"]
    assert len(tasks) == 12
    blind = (await client.get(P + f"/assignments/{tasks[0]['id']}")).json()
    assert "gold" not in blind and "answer_points" not in str(blind)
    assert (await submit(client, headers, tasks[0], {"answer": "独立答案", "reason": "查阅原文"})).status_code == 200
    detail = (await client.get(P + f"/assignments/{tasks[0]['id']}")).json()
    assert detail["phase"] == "REVIEW"
    assert (await submit(client, headers, detail, review(detail))).status_code == 200
    await login(client, "lead")
    report = (await client.get(P + f"/imports/{imported}/report")).json()
    assert report["N"] == 12 and report["verification_completed"] == 1
    assert report["readiness"] != "S4_READY"
    assert "VERIFICATION_INCOMPLETE:11" in report["blockers"]


@pytest.mark.asyncio
async def test_v13_observation_barrier_and_foreign_task_are_server_enforced(historical_api: Any) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api)
    response = await client.post(P + "/observation-batches", headers=headers,
                                 json={"import_id": imported, "dataset": "QA-D1", "annotator_a": users["a"], "annotator_b": users["b"], "seed": 17})
    assert response.status_code == 201, response.text
    batch = response.json()
    assert batch["sample_count"] == 8 and batch["N"] == 12
    foreign = ""
    for name in ("a", "b"):
        headers = await login(client, name)
        tasks = (await client.get(P + "/me/tasks")).json()["items"]
        if name == "a":
            foreign = tasks[0]["id"]
        else:
            assert (await client.get(P + f"/assignments/{foreign}")).status_code == 404
        for task in tasks[:8 if name == "a" else 7]:
            assert (await submit(client, headers, task, {"answer": "本人独立结论", "reason": "查原文"})).status_code == 200
    headers = await login(client, "lead")
    assert (await client.post(P + f"/observation-batches/{batch['id']}/release-review", headers=headers)).status_code == 409
    headers = await login(client, "b")
    task = (await client.get(P + "/me/tasks")).json()["items"][-1]
    assert (await submit(client, headers, task, {"answer": "本人独立结论", "reason": "查原文"})).status_code == 200
    headers = await login(client, "lead")
    assert (await client.post(P + f"/observation-batches/{batch['id']}/release-review", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_v13_source_and_submissions_are_only_content_references_in_database(historical_api: Any) -> None:
    api = historical_api
    from sqlalchemy import select

    from openkb_s4.models_v13 import V13Import, V13Unit
    app, _, _, _, imported = await setup_v13(api)
    async with app.state.sessions() as db:
        source = await db.get(V13Import, imported)
        assert source is not None and set(source.source_ref) == {"object_key", "sha256"}
        unit = await db.scalar(select(V13Unit).where(V13Unit.import_id == imported))
        assert unit is not None
        assert set(unit.material_ref) == {"object_key", "sha256"}
        assert "五日办理" not in str(source.__dict__) + str(unit.__dict__)


@pytest.mark.asyncio
async def test_v13_draft_revision_and_submission_idempotence(historical_api: Any) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api)
    assert (await client.post(P + "/verification-batches", headers=headers, json={"import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]]})).status_code == 201
    headers = await login(client, "v")
    task = (await client.get(P + "/me/tasks")).json()["items"][0]
    url = P + f"/assignments/{task['id']}/draft"
    body = {"phase": "BLIND", "version": 0, "payload": {"answer": "草稿"}}
    assert (await client.patch(url, headers=headers, json=body)).status_code == 200
    assert (await client.patch(url, headers=headers, json=body)).status_code == 409
    payload = {"answer": "独立答案", "reason": "原文"}
    first = await submit(client, headers, task, payload)
    second = await submit(client, headers, task, payload)
    assert first.status_code == second.status_code == 200 and first.json()["id"] == second.json()["id"]
    assert (await submit(client, headers, task, {"answer": "改写", "reason": "原文"})).status_code == 409


@pytest.mark.asyncio
async def test_v13_uploaded_drafts_disqualify_observer_and_small_sample_records_shortfall(historical_api: Any) -> None:
    api = historical_api
    _, client, users, headers, imported = await setup_v13(api, 2)
    forbidden = await client.post(P + "/observation-batches", headers=headers, json={"import_id": imported, "dataset": "QA-D1", "annotator_a": users["lead"], "annotator_b": users["b"]})
    assert forbidden.status_code in {403, 422}
    response = await client.post(P + "/observation-batches", headers=headers, json={"import_id": imported, "dataset": "QA-D1", "annotator_a": users["a"], "annotator_b": users["b"]})
    assert response.status_code == 201, response.text
    assert response.json()["sample_ledger"]["shortfall"] == 6


