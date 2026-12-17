from typing import Any

import pytest
from helpers import login, seed_user
from test_v13_workflow import P, source_payload

from openkb_s4.domain.pilot import Attachment, Run, evaluate


def test_paths() -> None:
    fact = {
        "fact_id": "F1",
        "canonical_text": "五天",
        "acceptable_variants": ["五日"],
        "required": True,
        "scoring_rule_version": "1",
        "source_point_keys": ["P001"],
        "evidence_any_of": [{"all_of": ["a"]}, {"all_of": ["b", "c"]}],
    }
    record = Attachment.model_validate(
        {
            "version": 0,
            "revision": "v",
            "reason": "test",
            "facts": [fact],
            "grades": {"a": 3, "b": 1, "c": 2},
        }
    )
    with pytest.raises(ValueError):
        record.check(source_payload(1)["units"][0])
    for docs in [["a"], ["b", "c"]]:
        result = evaluate(record, Run(ranking=docs, answers={"F1": "五日"}), 2)
        assert result["facts"]["F1"] == {"answer": "MATCH", "evidence": True}
    result = evaluate(record, Run(ranking=["b", "d"], answers={"F1": "五年"}), 2)
    assert result["facts"]["F1"] == {"answer": "REVIEW", "evidence": False}
    assert result["unjudged"] == ["d"]
    assert result["recall_at_k"]["value"] == 1 / 3


async def test_case_and_pilot(api: Any) -> None:
    app, client = api
    for name in ("lead", "ops"):
        await seed_user(app, name, ["lead"])
    eid = await seed_user(app, "expert", ["arbitrator"])
    headers = await login(client, "lead")
    res = await client.post(P + "/imports", headers=headers, json=source_payload(1))
    assert res.status_code == 201, res.text
    path = P + "/imports/" + res.json()["id"]
    unit = (await client.get(path)).json()["units"][0]
    uid = unit["unit_index_id"]
    case = await client.post(
        P + "/issues",
        headers=headers,
        json={"unit_index_id": uid, "category": "FACT", "checked_scope": "全文", "reason": "疑问"},
    )
    url = P + "/issues/" + case.json()["id"]
    headers = await login(client, "ops")
    res = await client.post(
        url + "/expert",
        headers=headers,
        json={"action": "ASSIGN", "expert_id": eid, "reason": "转交"},
    )
    assert res.status_code == 200, res.text
    resolve = {"reason": "核对", "evidence": {"doc": "doc-0"}}
    assert (await client.post(url + "/resolve", headers=headers, json=resolve)).status_code == 409
    headers = await login(client, "expert")
    item = (await client.get(P + "/expert-inbox")).json()["items"][0]
    assert "gold" not in item and "question" not in item and "gold" not in item["material"]
    decision = {"action": "KEEP", "reason": "一致", "citation": "doc-0"}
    assert (await client.post(url + "/expert", headers=headers, json=decision)).status_code == 409
    res = await client.post(
        url + "/expert", headers=headers, json={"action": "INITIAL", "reason": "五日"}
    )
    assert res.status_code == 200, res.text
    assert (await client.get(P + "/expert-inbox")).json()["items"][0]["gold"]
    assert (await client.post(url + "/expert", headers=headers, json=decision)).status_code == 200
    headers = await login(client, "ops")
    assert (await client.post(url + "/resolve", headers=headers, json=resolve)).status_code == 200
    base = P + "/units/" + uid
    data = {
        "version": 0,
        "revision": unit["content_revision"],
        "reason": "证据评级",
        "grades": {"doc-0": 3},
        "minutes": 7,
        "defects": [{"defect_id": "1", "kind": "ERROR", "impact": "事实", "fix": "修正"}],
    }
    res = await client.post(base + "/pilot", headers=headers, json=data)
    assert res.status_code == 200, res.text
    assert (await client.post(base + "/pilot", headers=headers, json=data)).status_code == 409
    run = {"k": 1, "systems": {"S": {"ranking": ["doc-0"]}}}
    result = await client.post(base + "/compare", headers=headers, json=run)
    assert result.json()["versions"][0]["systems"]["S"]["ndcg_at_k"] == 1
    group = (await client.get(path + "/feedback")).json()["groups"][0]
    assert group["minutes_per_defect"]["value"] == 7 and group["residual"]["value"] is None
    second = await seed_user(app, "second", ["arbitrator"])
    amend = {**data, "version": 1, "grades": {}}
    assert (await client.post(base + "/pilot", headers=headers, json=amend)).status_code == 200
    selection = {
        "expert_id": second,
        "version": 2,
        "comparison": {
            "k": 1,
            "systems": {"hidden1": {"ranking": ["doc-0"]}, "hidden2": {"ranking": ["doc-0"]}},
        },
    }
    result = await client.post(base + "/pool", headers=headers, json=selection)
    assert result.json() == {"pending": 1}
    headers = await login(client, "second")
    inbox = await client.get(P + "/expert-inbox")
    assert "hidden1" not in inbox.text and "doc-0" not in inbox.text
    assert len(inbox.json()["items"][0]["documents"]) == 1
    grade = {"grades": {"0": 3}, "reason": "直接依据"}
    assert (
        await client.post(base + "/pool-result", headers=headers, json=grade)
    ).status_code == 200
    assert (
        await client.post(base + "/pool-result", headers=headers, json=grade)
    ).status_code == 409
    await login(client, "ops")
    scores = (await client.get(base + "/pilot")).json()["supplement"]["result"]["scores"]
    assert len(scores[1]) == 2 and scores[1]["hidden1"]["recall_at_k"]["value"] == 1
    headers = await login(client, "ops")
    second_import = await client.post(
        P + "/imports", headers=headers, json={**source_payload(1), "batch_id": "COMPARE"}
    )
    assert second_import.status_code == 201, second_import.text
    other = second_import.json()["id"]
    comparison = await client.get(path + "/feedback-change/" + other)
    assert comparison.status_code == 200, comparison.text
    assert comparison.json()["matched_groups"][0]["defect_rate_change"]["ERROR"] is None
