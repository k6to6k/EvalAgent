"""Disjoint scopes, independent calibration, and isolated learning."""

import json
from typing import Any

from helpers import login, seed_user
from test_v13_workflow import P, review, source_payload, submit

from openkb_s4.worker import run_once


def grouped_source() -> dict[str, Any]:
    source = source_payload(2) | {"mode": "formal", "batch_id": "S4-SECOND"}
    for i, unit in enumerate(source["units"]):
        unit["source"] = "synthetic"
        unit["contexts"][0]["text"] += f"合成独立材料 {i}。"
    source["s3_report"] = {
        "checked": 2,
        "passed": 2,
        "failed": 0,
        "pass_rate": 1.0,
        "failed_ids": [],
        "unit_results": [{"unit_id": u["unit_id"], "status": "PASS"} for u in source["units"]],
        "model_versions": {"nli": "fixture"},
        "threshold_version": "t1",
        "calibration_version": "c1",
        "score_semantics": "calibrated_relevance",
        "nli_backend": "local",
        "no_llm_fallback": True,
    }
    return source


async def annotate(
    client: Any, username: str, batch: dict[str, Any], user_id: str, *, wrong: bool = False
) -> None:
    headers = await login(client, username)
    uid = next(row["id"] for row in batch["assignments"] if row["user_id"] == user_id)
    task = (await client.get(P + "/assignments/" + uid)).json()
    blinded = await submit(client, headers, task, {"answer": "依原文核对", "reason": "合成材料"})
    assert blinded.status_code == 200, blinded.text
    task = (await client.get(P + "/assignments/" + uid)).json()
    result = await submit(client, headers, task, review(task, wrong=wrong))
    assert result.status_code == 200, result.text


async def test_grouped_handoff_with_calibrated_replacement(api: Any) -> None:
    app, client = api
    users = {
        name: await seed_user(app, name, [role])
        for name, role in [
            ("lead", "lead"),
            ("arb", "arbitrator"),
            *((name, "annotator") for name in "abcdef"),
        ]
    }
    headers = await login(client, "lead")
    source = grouped_source()
    imported = await client.post(P + "/imports", headers=headers, json=source)
    assert imported.status_code == 201, imported.text
    identity = imported.json()["id"]
    options = {"import_id": identity, "dataset": "QA-D1"}
    left, right = [u["unit_id"] for u in source["units"]]

    async def create_pair(a: str, b: str, ids: list[str]) -> Any:
        return await client.post(
            P + "/observation-batches",
            headers=headers,
            json={
                **options,
                "annotator_a": users[a],
                "annotator_b": users[b],
                "unit_ids": ids,
                "group_name": a + b,
            },
        )

    group = await create_pair("a", "b", [left])
    assert group.status_code == 201, group.text
    group1 = group.json()
    assert group1["N"] == 1 and group1["selected_ids"] == [left]
    rejected = await create_pair("c", "d", [left])
    assert rejected.status_code == 409 and "GROUP_SCOPE_OVERLAP" in rejected.text
    duplicate = await create_pair("c", "d", [right, right])
    assert duplicate.status_code == 422
    await annotate(client, "a", group1, users["a"])
    await annotate(client, "b", group1, users["b"], wrong=True)
    headers = await login(client, "lead")
    observation = await client.post(
        P + "/observation-batches/" + group1["id"] + "/observe", headers=headers
    )
    assert (
        observation.status_code == 200 and observation.json()["action"] == "CONSTANT_RATER_REVIEW"
    ), observation.text
    partial = await client.post(P + "/handoffs", headers=headers, json={"import_id": identity})
    assert "FULL_DUAL_COVERAGE_INCOMPLETE" in partial.text

    group = await create_pair("c", "d", [right])
    assert group.status_code == 201, group.text
    group2 = group.json()
    for name in "cd":
        await annotate(client, name, group2, users[name])
    headers = await login(client, "lead")
    cleared = await client.post(
        P + "/observation-batches/" + group2["id"] + "/observe", headers=headers
    )
    assert cleared.status_code == 200 and cleared.json()["action"] == "PERFECT_SINGLE_CLASS", (
        cleared.text
    )
    old_base = P + "/batches/" + group1["id"]
    new_round = {
        "reason": "各自按校准口径复核",
        "annotator_a": users["e"],
        "annotator_b": users["f"],
    }
    blocked = await client.post(old_base + "/new-round", headers=headers, json=new_round)
    assert blocked.status_code == 409 and "RELABEL_CALIBRATION_REQUIRED" in blocked.text
    assert (await client.delete(old_base, headers=headers)).status_code == 409
    action_url = old_base + "/relabel-review"
    assigned = await client.post(
        action_url,
        headers=headers,
        json={"action": "ASSIGN", "expert_id": users["arb"], "reason": "单方恒定"},
    )
    assert assigned.status_code == 201, assigned.text
    expert = await login(client, "arb")
    queue = (await client.get(P + "/me/relabel-reviews")).json()["items"]
    assert len(queue) == 1 and "reviews" not in queue[0]["samples"][0]
    assert (
        await client.post(
            action_url,
            headers=expert,
            json={"action": "DECIDE", "reason": "核查完毕", "outcome": "RELABEL"},
        )
    ).status_code == 409
    initial = await client.post(
        action_url, headers=expert, json={"action": "INITIAL", "reason": "原文已给出适用条件"}
    )
    assert initial.status_code == 201, initial.text
    queue = (await client.get(P + "/me/relabel-reviews")).json()["items"]
    assert len(queue[0]["samples"][0]["reviews"]) == 2
    decision = await client.post(
        action_url,
        headers=expert,
        json={"action": "DECIDE", "reason": "固定标签偏差", "outcome": "RELABEL"},
    )
    assert decision.status_code == 201, decision.text
    headers = await login(client, "lead")
    wrong_manual = {
        "action": "CALIBRATE",
        "manual_version": "wrong-version",
        "changes": "区分不支持与缺条件",
        "reason": "依据裁决",
    }
    assert (await client.post(action_url, headers=headers, json=wrong_manual)).status_code == 201
    assert (
        "RELABEL_MANUAL_MISMATCH"
        in (await client.post(old_base + "/new-round", headers=headers, json=new_round)).text
    )
    calibration = await client.post(
        action_url, headers=headers, json={**wrong_manual, "manual_version": "manual-v1.3"}
    )
    assert calibration.status_code == 201, calibration.text
    replacement = await client.post(old_base + "/new-round", headers=headers, json=new_round)
    assert replacement.status_code == 201, replacement.text
    group3 = replacement.json()
    assert group3["selected_ids"] == [left] and group3["sample_ledger"]["group_name"] == "ab"
    assert (await client.get(P + "/batches/" + group2["id"])).json()["state"] == "OBSERVED"
    assert (await client.get(old_base)).json()["quality"]["action"] == "CONSTANT_RATER_REVIEW"
    for name in "ef":
        await annotate(client, name, group3, users[name])
    headers = await login(client, "lead")
    cleared = await client.post(
        P + "/observation-batches/" + group3["id"] + "/observe", headers=headers
    )
    assert cleared.status_code == 200, cleared.text
    report = (await client.get(P + "/imports/" + identity + "/report")).json()
    assert report["N"] == report["n"] == report["paired_completed"] == 2
    assert len(report["groups"]) == len(report["quality"]) == 2
    request = await client.post(P + "/handoffs", headers=headers, json={"import_id": identity})
    assert request.status_code == 202, request.text
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + request.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    handoff = P + "/handoffs/" + job["result"]["handoff_id"]
    assert (await client.get(handoff + "/archive.zip")).status_code == 200
    actions = (await client.get(handoff + "/files/quality_actions.jsonl")).text.splitlines()
    saved = [row for row in map(json.loads, actions) if row["kind"] == "NEW_ROUND"]
    assert saved[0]["calibration_id"] == calibration.json()["id"]

    exercise = {
        "dataset": "QA-D1",
        "manual_version": "manual-v1.3",
        "topic": "FACTS",
        "title": "核对时限",
        "prompt": "图书室何时关闭？",
        "material": "阅览室在十四点关闭。",
        "options": ["十四点", "十二点"],
        "correct_index": 0,
        "explanation": "核对原文时限",
        "synthetic": True,
    }
    collision = await client.post(
        P + "/learning/exercises",
        headers=headers,
        json={**exercise, "prompt": source["units"][0]["question"]},
    )
    assert collision.status_code == 409
    published = await client.post(P + "/learning/exercises", headers=headers, json=exercise)
    assert published.status_code == 201, published.text
    exercise_id = published.json()["id"]
    imported_practice = grouped_source()
    imported_practice["batch_id"] = "PRACTICE-REIMPORT"
    imported_practice["units"][0]["question"] = exercise["prompt"]
    invalid_import = await client.post(P + "/imports", headers=headers, json=imported_practice)
    assert invalid_import.status_code == 409 and "EXERCISE_PRODUCTION_COLLISION" in invalid_import.text
    posted = await client.post(
        P + "/learning/feedback",
        headers=headers,
        json={
            "assignment_id": next(
                a["id"] for a in group3["assignments"] if a["user_id"] == users["e"]
            ),
            "topic": "FACTS",
            "finding": "先核对时间",
            "next_step": "重读题目指定时限",
            "exercise_id": exercise_id,
        },
    )
    assert posted.status_code == 201, posted.text
    headers = await login(client, "e")
    desk = (await client.get(P + "/learning")).json()
    assert desk["exercises"][0]["attempt"] is None and "correct_index" not in desk["exercises"][0]
    assert desk["feedback"][0]["exercise_id"] == exercise_id
    attempted = await client.post(
        P + "/learning/exercises/" + exercise_id + "/attempt",
        headers=headers,
        json={"choice": 1, "reason": "误读时限"},
    )
    assert attempted.status_code == 200 and not attempted.json()["correct"]
    assert attempted.json()["correct_index"] == 0
    await login(client, "f")
    desk = (await client.get(P + "/learning")).json()
    assert not desk["feedback"] and desk["exercises"][0]["attempt"] is None
