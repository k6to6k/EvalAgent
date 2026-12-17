"""Reports describe dispatched seats and current completion from PostgreSQL."""

from typing import Any

from helpers import login, seed_user
from test_v13_workflow import P, review, setup_v13, submit


async def tasks_for(client: Any, name: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    headers = await login(client, name)
    tasks = (await client.get(P + "/me/tasks")).json()["items"]
    return headers, tasks


async def seal_blind(client: Any, headers: dict[str, str], task: dict[str, Any]) -> None:
    response = await submit(client, headers, task, {"answer": "独立答案", "reason": "已查原文"})
    assert response.status_code == 200, response.text


async def seal_review(client: Any, headers: dict[str, str], task: dict[str, Any]) -> None:
    detail = (await client.get(P + f"/assignments/{task['id']}")).json()
    response = await submit(client, headers, detail, review(detail))
    assert response.status_code == 200, response.text


async def test_assignment_report_lists_people_and_live_verification_progress(historical_api: Any) -> None:
    api = historical_api
    app, client, users, lead, imported = await setup_v13(api, count=3)
    created = await client.post(P + "/verification-batches", headers=lead, json={
        "import_id": imported, "dataset": "QA-D1", "assignee_ids": [users["v"]],
        "unit_assignees": {"QA-D1-v13-1": users["a"], "QA-D1-v13-2": users["a"]},
    })
    assert created.status_code == 201, created.text
    batch = created.json()["id"]
    path = P + f"/batches/{batch}/assignment-report"
    initial = await client.get(path)
    assert initial.status_code == 200, initial.text
    assert initial.headers["content-type"].startswith("text/markdown")
    assert initial.headers["content-disposition"] == f'attachment; filename="s4-assignments-{batch}.md"'
    assert "复核已封存题目 0/3" in initial.text

    headers, tasks = await tasks_for(client, "v")
    assert (await client.get(path)).status_code == 403
    await seal_blind(client, headers, tasks[0])
    await seal_review(client, headers, tasks[0])
    headers, tasks = await tasks_for(client, "a")
    await seal_blind(client, headers, tasks[0])
    paused = await client.post(P + "/issues", headers=headers, json={
        "unit_index_id": tasks[1]["unit_index_id"], "reason": "待补原文",
    })
    assert paused.status_code == 201, paused.text

    await seed_user(app, "audit-report", ["auditor"])
    await login(client, "audit-report")
    output = await client.get(path)
    assert output.status_code == 200, output.text
    assert "- 来源批次：V13-TEST" in output.text
    assert "- 来源版本：r1" in output.text
    assert "- 分派发布时间：" in output.text and "UTC+08:00" in output.text
    assert "复核已封存题目 1/3" in output.text and "全量核实通过 1/3" in output.text
    assert "| QA-D1-v13-0 | 主核实 | v | v |" in output.text
    assert "| QA-D1-v13-1 | 主核实 | a | a |" in output.text
    assert "待复核" in output.text and "材料工单暂停" in output.text


async def test_observation_counts_a_question_only_when_both_seats_seal(historical_api: Any) -> None:
    api = historical_api
    _, client, users, lead, imported = await setup_v13(api, count=1)
    created = await client.post(P + "/observation-batches", headers=lead, json={
        "import_id": imported, "dataset": "QA-D1", "annotator_a": users["a"], "annotator_b": users["b"],
    })
    assert created.status_code == 201, created.text
    batch = created.json()["id"]
    for name in ("a", "b"):
        headers, tasks = await tasks_for(client, name)
        await seal_blind(client, headers, tasks[0])
    lead = await login(client, "lead")
    released = await client.post(P + f"/observation-batches/{batch}/release-review", headers=lead)
    assert released.status_code == 200, released.text
    path = P + f"/batches/{batch}/assignment-report"
    headers, tasks = await tasks_for(client, "a")
    await seal_review(client, headers, tasks[0])
    await login(client, "lead")
    first = (await client.get(path)).text
    assert "| QA-D1-v13-0 | A | a | a |" in first
    assert "| QA-D1-v13-0 | B | b | b |" in first
    assert "复核已封存题目 0/1" in first and "复核已封存席位 1/2" in first
    headers, tasks = await tasks_for(client, "b")
    await seal_review(client, headers, tasks[0])
    await login(client, "lead")
    second = (await client.get(path)).text
    assert "复核已封存题目 1/1" in second and "复核已封存席位 2/2" in second
