"""Production default: all units get exactly two independent reviews."""

import json
from typing import Any

import pytest
from helpers import login, seed_user
from test_v13_workflow import P, review, source_payload, submit

from openkb_s4.domain.v13 import observation_result
from openkb_s4.worker import run_once

C, W, PRT = "correct", "wrong", "partial"


@pytest.mark.parametrize(
    "a,b,score,action",
    [
        *[([x] * 100, [x] * 100, None, "PERFECT_SINGLE_CLASS") for x in [C, W, PRT]],
        ([C] * 100, [C] * 99 + [W], 0, "CONSTANT_RATER_REVIEW"),
        ([C, W], [C, C], 0, "CONSTANT_RATER_REVIEW"),
        ([C], [W], 0, "RETURN_TO_S2"),
        ([C, W], [W, C], -1, "RETURN_TO_S2"),
        ([C, W], [C, W], 1, "NORMAL"),
        ([C] * 20 + [W] * 20, [C] * 17 + [W] * 3 + [C] * 3 + [W] * 17, 0.7, "NORMAL"),
        ([C] * 5 + [W] * 5, [C] * 4 + [W, C] + [W] * 4, 0.6, "ARBITRATE_RELABEL"),
        ([], [], None, "NOT_APPLICABLE"),
        ([C], [], None, "UNDEFINED"),
    ],
)
def test_gate(a: list[str], b: list[str], score: float | None, action: str) -> None:
    result = observation_result(a, b, full_dual=True)
    assert (result["kappa"], result["action"]) == (score, action)


@pytest.mark.parametrize(
    "count,mode",
    [
        (12, "correct"),
        (1, "both_wrong"),
        (1, "disagree"),
        (1, "grade_pair"),
        (1, "grade_split"),
        (1, "grade_mixed"),
    ],
)
async def test_full_dual_api(api: Any, count: int, mode: str) -> None:
    app, client = api
    users = {
        name: await seed_user(app, name, [role])
        for name, role in (("lead", "lead"), ("a", "annotator"), ("b", "annotator"))
    }
    headers = await login(client, "lead")
    source = source_payload(count) | {"mode": "formal"}
    for unit in source["units"]:
        unit["source"] = "synthetic"
        if mode.startswith("grade"):
            unit["contexts"].append({"doc_id": "aux", "text": "配套条件。"})
            unit["gold"]["gold_doc_ids"].append("aux")
            unit["gold"]["relevance_grades"].append({"doc_id": "aux", "grade": 3})
    source["s3_report"] = {
        "checked": count,
        "passed": count,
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
    created = await client.post(P + "/imports", headers=headers, json=source)
    assert created.status_code == 201, created.text
    imported = created.json()["id"]
    params = {"import_id": imported, "dataset": "QA-D1"}
    old = await client.post(
        P + "/verification-batches", headers=headers, json={**params, "assignee_ids": [users["a"]]}
    )
    assert old.status_code == 409
    plan = await client.post(
        P + "/observation-batches",
        headers=headers,
        json={**params, "annotator_a": users["a"], "annotator_b": users["b"]},
    )
    assert plan.status_code == 201, plan.text
    batch = plan.json()
    assert len(batch["assignments"]) == count * 2 and batch["sample_ledger"]["shortfall"] == 0
    path = P + "/observation-batches/" + batch["id"]
    tasks = {}
    for name in ("a", "b"):
        headers = await login(client, name)
        tasks[name] = (await client.get(P + f"/me/tasks?import_id={imported}")).json()["items"]
        assert len(tasks[name]) == count
        for task in tasks[name]:
            if name == "b" and task is tasks[name][0]:
                unopened = (await client.get(P + "/assignments/" + task["id"])).json()
                assert "gold" not in unopened and "own_blind" not in unopened
            if name == "a" and task is tasks[name][0]:
                endpoint = P + "/assignments/" + task["id"]
                payload: dict[str, Any] = {"answer": "独立作答", "reason": "核对原文"}
                draft = {"phase": "BLIND", "version": 0, "payload": payload}
                assert (
                    await client.patch(endpoint + "/draft", headers=headers, json=draft)
                ).status_code == 200
                assert (
                    await client.patch(endpoint + "/draft", headers=headers, json=draft)
                ).status_code == 409
                assert (await submit(client, headers, task, payload)).status_code == 409
                body = {k: task[k] for k in ("phase", "content_revision", "profile_version")}
                response = await client.post(
                    endpoint + "/submit",
                    headers={**headers, "Idempotency-Key": "merge"},
                    json={**body, "draft_version": 1, "payload": payload},
                )
                assert response.status_code == 200, response.text
                continue
            response = await submit(
                client, headers, task, {"answer": "独立作答", "reason": "核对原文"}
            )
            assert response.status_code == 200, response.text
        # A reviews before B even opens a task. No release command is needed.
        if name == "b":
            assert all(task["phase"] == "BLIND" for task in tasks[name])
        for task in tasks[name]:
            detail = (await client.get(P + "/assignments/" + task["id"])).json()
            assert detail["phase"] == "REVIEW" and detail["status"] == "OPEN"
            wrong = mode == "both_wrong" or (mode == "disagree" and name == "b")
            if mode.startswith("grade"):
                detail["material"]["contexts"].sort(key=lambda d: d["doc_id"] != "doc-0")
            payload = review(detail, wrong=wrong)
            if mode.startswith("grade"):
                g = (
                    2
                    if name == "a" or mode == "grade_pair"
                    else (1 if mode == "grade_split" else 3)
                )
                payload["evidence_assessments"]["aux"] = {
                    "grade": g,
                    "intent": "KEEP_GOLD" if g >= 2 else "MOVE_TO_RANKING",
                    "reason": "核对配套条件",
                    "locators": [{"doc_id": "aux", "start": 0, "end": 4, "quote": "配套条件"}],
                }
                payload["verdict"] = "NEEDS_REVISION" if g != 3 else "VERIFIED"
            if mode == "both_wrong":
                payload["point_labels"]["P001"] = W
            response = await submit(client, headers, detail, payload)
            assert response.status_code == 200, response.text
        if name == "a":
            headers = await login(client, "lead")
            assert (await client.post(path + "/observe", headers=headers)).status_code == 409
    headers = await login(client, "lead")
    early = (await client.get(P + f"/imports/{imported}/report")).json()
    assert early["paired_completed"] == count
    if mode in {"grade_split", "grade_mixed", "disagree", "both_wrong"}:
        assert len(early["pair_queue"]) == 1 and early["pair_queue"][0]["issue_status"] == "OPEN"
        assert early["pair_queue"][0]["outcome"] == ("REPAIR" if mode == "both_wrong" else "EXPERT")
    if mode == "grade_pair":
        assert early["pair_queue"][0]["outcome"] == "CONSENSUS"
        assert not early["pair_queue"][0]["verified"]
    result = await client.post(path + "/observe", headers=headers)
    assert result.status_code == 200, result.text
    expected = "CONSTANT_RATER_REVIEW" if mode == "disagree" else "PERFECT_SINGLE_CLASS"
    assert result.json()["action"] == expected
    report = (await client.get(P + f"/imports/{imported}/report")).json()
    assert report["paired_completed"] == count
    if mode.startswith("grade"):
        assert set(result.json()["grade_decisions"].values()) == (
            {"CONSENSUS"} if mode == "grade_pair" else {"EXPERT"}
        )
        if mode != "grade_pair":
            assert report["verification_completed"] == 0
            issue = (await client.get(P + "/issues")).json()["items"][0]
            url = P + "/issues/" + issue["id"] + "/expert"
            expert = await seed_user(app, "expert", ["arbitrator"])
            assigned = await client.post(
                url,
                headers=headers,
                json={"action": "ASSIGN", "expert_id": expert, "reason": "分歧"},
            )
            assert assigned.status_code == 200, assigned.text
            headers = await login(client, "expert")
            assert "grade_choices" not in (await client.get(P + "/expert-inbox")).json()["items"][0]
            initial = await client.post(
                url, headers=headers, json={"action": "INITIAL", "reason": "核对配套条件"}
            )
            assert initial.status_code == 200, initial.text
            choices = (await client.get(P + "/expert-inbox")).json()["items"][0]["grade_choices"]
            assert choices["original"]["aux"] == 3
            if mode == "grade_split":
                partial = await client.post(
                    url,
                    headers=headers,
                    json={
                        "action": "REVISE",
                        "reason": "缺一篇",
                        "citation": "aux",
                        "final_grades": {"aux": 1},
                    },
                )
                assert partial.status_code == 422 and "GRADE_SCOPE_INVALID" in partial.text
            decision = await client.post(
                url,
                headers=headers,
                json={
                    "action": "KEEP" if mode == "grade_mixed" else "REVISE",
                    "reason": "复核",
                    "citation": "aux",
                    "final_grades": {"doc-0": 3, "aux": 1},
                },
            )
            assert decision.status_code == 200, decision.text
            headers = await login(client, "lead")
            report = (await client.get(P + f"/imports/{imported}/report")).json()
        assert report["verification_completed"] == 1, result.text
        if mode != "grade_mixed":
            row = report["revision_queue"][0]
            assert row["grade_method"] == ("EXPERT" if mode == "grade_split" else "DUAL_CONSENSUS")
            assert row["requires_s3"] is False
            assert (
                await client.get(P + f"/imports/{imported}/revised-units.jsonl")
            ).status_code == 409
    else:
        assert report["verification_completed"] == (count if mode == "correct" else 0)
    if mode == "correct":
        expert = await seed_user(app, "expert", ["arbitrator"])
        res = await client.post(
            P + f"/imports/{imported}/audit-sample", headers=headers, json={"expert_id": expert}
        )
        assert res.status_code == 200, res.text
        headers = await login(client, "expert")
        item = (await client.get(P + "/expert-inbox")).json()["items"][0]
        check = {"better": "SAME", "reason": "一致", "error_a": False, "error_b": False}
        url = P + "/units/" + item["id"] + "/audit-result"
        assert (await client.post(url, headers=headers, json=check)).status_code == 200
        assert (await client.post(url, headers=headers, json=check)).status_code == 409
        headers = await login(client, "lead")
        feedback = (await client.get(P + f"/imports/{imported}/feedback")).json()
        assert sum(g["residual"]["denominator"] for g in feedback["groups"]) == 1
    params.pop("dataset")
    queued = await client.post(P + "/handoffs", headers=headers, json=params)
    if mode == "both_wrong":
        verifier1 = await seed_user(app, "first", ["verifier"])
        verifier2 = await seed_user(app, "second", ["verifier"])
        uid = batch["assignments"][0]["unit_index_id"]
        candidate = (await client.get(P + "/units/" + uid)).json()["candidate"]
        candidate["gold"]["answer_points"] = ["五日内办理"]
        proposal = {
            "unit_index_id": uid,
            "candidate": candidate,
            "reason": "修正事实",
            "verifier_id": verifier1,
        }
        missing = await client.post(P + "/revisions", headers=headers, json=proposal)
        assert missing.status_code == 422
        proposal["second_verifier_id"] = verifier2
        revision = await client.post(P + "/revisions", headers=headers, json=proposal)
        assert revision.status_code == 201, revision.text
        url = P + "/revisions/" + revision.json()["id"] + "/verify"
        failed = await client.post(
            url,
            headers=await login(client, "first"),
            json={"outcome": "FAIL", "reason": "适用条件仍遗漏", "evidence": {"reference": "e1"}},
        )
        assert failed.status_code == 200 and failed.json()["status"] == "FAIL", failed.text
        headers = await login(client, "lead")
        incomplete = await client.post(P + "/revisions", headers=headers, json=proposal)
        assert incomplete.status_code == 422 and "REVISION_RETRY_UNCHANGED" in incomplete.text
        candidate["gold"]["answer_points"] = ["完整材料提交后五日内办理"]
        retry = await client.post(P + "/revisions", headers=headers, json=proposal)
        assert retry.status_code == 201, retry.text
        listed = (await client.get(P + "/revisions")).json()["items"]
        replacement = next(row for row in listed if row["id"] == retry.json()["id"])
        assert replacement["proposal"]["replaces_failed_revision_id"] == revision.json()["id"]
        assert any(row.get("failure", {}).get("reason") == "适用条件仍遗漏" for row in listed)
        url = P + "/revisions/" + retry.json()["id"] + "/verify"
        for name, status in (("first", "PENDING"), ("second", "PASS")):
            signed = await client.post(
                url,
                headers=await login(client, name),
                json={"outcome": "PASS", "reason": "已核实", "evidence": {"reference": "e1"}},
            )
            assert signed.status_code == 200, signed.text
            assert signed.json()["status"] == status
        headers = await login(client, "lead")
        blocked = await client.post(P + "/handoffs", headers=headers, json={"import_id": imported})
        assert blocked.status_code == 409 and "S3_FINAL" in blocked.text, blocked.text
        assert (await client.get(P + f"/imports/{imported}/revised-units.jsonl")).status_code == 200
        assert (await client.get(P + f"/imports/{imported}/report")).json()[
            "verification_completed"
        ] == 1
    if mode in {"both_wrong", "disagree"}:
        assert queued.status_code == 409
        return
    assert queued.status_code == 202, queued.text
    assert await run_once(app.state.sessions, app.state.settings)
    job = (await client.get(P + "/jobs/" + queued.json()["job_id"])).json()
    assert job["state"] == "DONE", job
    files = P + "/handoffs/" + job["result"]["handoff_id"] + "/files/"
    if mode == "correct":
        await exercise_native_release(app, client, job["result"]["handoff_id"])
        headers = await login(client, "lead")
    import io
    import zipfile

    archive = await client.get(files.removesuffix("files/") + "archive.zip")
    assert archive.status_code == 200, archive.text
    with zipfile.ZipFile(io.BytesIO(archive.content)) as package:
        assert len(package.namelist()) == 7 and package.testzip() is None
        assert "s4_handoff_manifest.json" in package.namelist()
        if mode.startswith("grade"):
            original = json.loads(package.read("observation_units.jsonl"))
            final = json.loads(package.read("units_for_s5.jsonl"))
            assert {"doc_id": "aux", "grade": 3} in original["gold"]["relevance_grades"]
            if mode == "grade_mixed":
                assert final["gold"] == original["gold"]
            else:
                field = "ranking_annotations" if mode == "grade_split" else "relevance_grades"
                assert {"doc_id": "aux", "grade": 1 if mode == "grade_split" else 2} in final[
                    "gold"
                ][field]
                from openkb_s4.domain.contracts import canonical_sha256
                from openkb_s4.services.gold_decisions import validate_grade_change

                record = json.loads(package.read("verified_annotations.jsonl"))
                evidence = record["s3_evidence"]
                assert not json.loads(package.read("s4_report.json"))["s3_revalidation_import_ids"]
                # Even matching new digests cannot turn a question edit into a grade-only change.
                edited = {
                    k: v
                    for k, v in final.items()
                    if k not in {"content_revision", "source_content_revision"}
                }
                edited["question"] = "修改过的题面"
                digest = canonical_sha256(edited)
                with pytest.raises(ValueError, match="grade-only"):
                    validate_grade_change(
                        {k: v for k, v in original.items() if k != "content_revision"},
                        edited,
                        {**record, "content_revision": digest},
                        {**evidence["s4_grade_decision"], "final_revision": digest},
                    )
                assert (
                    evidence["content_revision"]
                    == original["content_revision"]
                    != final["content_revision"]
                )
                assert evidence["s4_grade_decision"]["final_revision"] == final["content_revision"]
            iaa = json.loads(package.read("iaa_records.jsonl"))
            assert iaa["grades_a"]["evidence_assessments"]["aux"]["grade"] == 2
            assert iaa["grades_b"]["evidence_assessments"]["aux"]["grade"] == g
    data = (await client.get(files + "verified_annotations.jsonl")).text.splitlines()
    assert len(data) == count and all(len(json.loads(x)["dual_signatures"]) == 2 for x in data)
    from openkb_s4.services.handoffs_v13 import verify_full_dual

    exported = (await client.get(files + "s4_report.json")).json()
    raw = (await client.get(files + "observation_units.jsonl")).text.splitlines()
    pairs = [
        json.loads(x) for x in (await client.get(files + "iaa_records.jsonl")).text.splitlines()
    ]
    pairs[0]["labels_a"][0] = W
    with pytest.raises(ValueError, match="Original labels differ"):
        verify_full_dual(
            exported, [json.loads(x) for x in data], [json.loads(x) for x in raw], pairs
        )


async def exercise_native_release(app: Any, client: Any, identity: str) -> None:
    import io
    import zipfile
    from hashlib import sha256

    base = P + "/s5/native"
    path = base + "/" + identity
    signer = await seed_user(app, "signer", ["s5"])
    await seed_user(app, "administrator", ["admin"])
    await seed_user(app, "other5", ["s5"])
    headers = await login(client, "signer")
    inbox = (await client.get(P + "/s5/handoffs")).json()
    assert inbox["native"] and inbox["items"][0]["id"] == identity
    snapshot = inbox["items"][0]["snapshot_hash"]
    review = await client.post(path + "/review", headers=headers)
    assert review.status_code == 200, review.text
    assert review.json()["package"]["validation_report.json"]["problems"]
    stale = {"digest": review.json()["digest"], "snapshot_hash": snapshot}
    spec = {"title": "test corpus", "signer_id": signer, "hashes": [sha256(b"unrelated").hexdigest()]}
    assert (await client.post(base + "/policy", headers=headers, json=spec)).status_code == 403
    admin = await login(client, "administrator")
    first = review.json()["package"]["questions.jsonl"][0]["question"]
    collision = {**spec, "hashes": [sha256(first.encode()).hexdigest()]}
    assert (await client.post(base + "/policy", headers=admin, json=collision)).status_code == 200
    headers = await login(client, "signer")
    blocked = (await client.post(path + "/review", headers=headers)).json()
    assert any("命中" in p for p in blocked["package"]["validation_report.json"]["problems"])
    rejected = await client.post(path + "/publish", headers=headers, json={**stale, "digest": blocked["digest"]})
    assert rejected.status_code == 409
    admin = await login(client, "administrator")
    assert (await client.post(base + "/policy", headers=admin, json=spec)).status_code == 200
    headers = await login(client, "other5")
    assert (await client.post(path + "/publish", headers=headers, json=stale)).status_code == 403
    headers = await login(client, "signer")
    assert (await client.post(path + "/publish", headers=headers, json=stale)).status_code == 409
    result = (await client.post(path + "/review", headers=headers)).json()
    assert not result["package"]["validation_report.json"]["problems"], result["package"]["validation_report.json"]
    approval = {**stale, "digest": result["digest"]}
    from unittest.mock import patch

    from openkb_s4.api.receipts_v13 import record_receipt
    from openkb_s4.security import ApiError

    async def fail_final(*args: Any, **kwargs: Any) -> Any:
        if args[3].status == "S5_ACCEPTED":
            raise ApiError(409, "TEST_FAILURE", "模拟正式回执失败")
        return await record_receipt(*args, **kwargs)

    with patch("openkb_s4.api.native_s5.record_receipt", fail_final):
        failure = await client.post(path + "/publish", headers=headers, json=approval)
        assert failure.status_code == 409 and "TEST_FAILURE" in failure.text
    assert (await client.get(path + "/archive.zip")).status_code == 404
    response = await client.post(path + "/publish", headers=headers, json=approval)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "S5_ACCEPTED"
    assert (await client.post(path + "/publish", headers=headers, json=approval)).status_code == 409
    for key in (app.state.settings.data_dir / "s5-keys").iterdir():
        key.rename(key.with_suffix(".offline"))
    with zipfile.ZipFile(io.BytesIO((await client.get(path + "/archive.zip")).content)) as package:
        assert len(package.namelist()) == 6
        assert len(package.read("gold.jsonl").splitlines()) == 12
        for name, digest in json.loads(package.read("manifest.json"))["files"].items():
            assert sha256(package.read(name)).hexdigest() == digest
    await login(client, "administrator")
    assert (await client.get(base + "/overview")).json()["items"][0]["released"] == 12


def test_v17_and_evidence() -> None:
    from test_v13_domain import qa_unit

    from openkb_s4.domain import v13
    from openkb_s4.domain.errors import DomainError

    assert [v13.QUOTAS[f"SEC-D{i}"] for i in range(1, 6)] == [50, 150, 200, 100, 100]
    unit = qa_unit(0)
    with pytest.raises(DomainError, match="LOCATOR_SPAN_NOT_FOUND|locator.span"):
        v13.validate_locator(unit, {"doc_id": "doc-0", "span": "不存在的引用"})
    v13.validate_locator(unit, {"doc_id": "doc-0", "span": "合成😀材料"})
    facts = {
        "facts": [
            {"id": "f1", "text": "合成", "evidence": [{"doc_id": "doc-0", "start": 0, "end": 2}]}
        ]
    }
    v13.validate_blind_facts(unit, facts)
    with pytest.raises(DomainError):
        v13.validate_fact_decisions(
            unit, facts, {"verdict": "VERIFIED", "fact_decisions": {"f1": "ADD"}}
        )
    v13.validate_fact_decisions(
        unit, facts, {"verdict": "VERIFIED", "fact_decisions": {"f1": "P001"}}
    )


def test_grade_zero_scope() -> None:
    from openkb_s4.domain import v13
    from openkb_s4.domain.errors import DomainError

    unit = source_payload(1)["units"][0]
    payload = review({"material": unit, "workflow_kind": "OBSERVATION"})
    unit["contexts"].append({"doc_id": "long", "text": "无关文档"})
    unit["gold"]["ranking_annotations"] = [{"doc_id": "long", "grade": 0}]
    payload["evidence_assessments"]["long"] = {
        "grade": 0,
        "reason": "无关",
        "intent": "KEEP_RANKING",
    }
    with pytest.raises(DomainError):
        v13.validate_review(unit, payload, full_dual=True)
    payload["checked_scopes"] = {"long": "全文"}
    v13.validate_review(unit, payload, full_dual=True)


def test_background_support_and_alignment() -> None:
    from openkb_s4.domain import v13
    from openkb_s4.domain.errors import DomainError

    unit = source_payload(1)["units"][0]
    payload = review({"material": unit, "workflow_kind": "OBSERVATION"})
    unit["contexts"].append({"doc_id": "bg", "text": "办理背景"})
    unit["gold"]["ranking_annotations"] = [{"doc_id": "bg", "grade": 1}]
    payload["evidence_assessments"]["bg"] = {
        "grade": 1,
        "reason": "解释办理背景，不直接支持日期",
        "intent": "KEEP_RANKING",
    }
    v13.validate_review(unit, payload, full_dual=True)
    with pytest.raises(DomainError):
        v13.validate_review(unit, payload, full_dual=False)
    blind = {"facts": [{"id": "F1"}]}
    note = {
        "action": "MERGE",
        "text": "五日内按指定渠道办理",
        "extra": ["P002"],
        "reason": "相同办理条件",
    }
    data = {"fact_decisions": {"F1": "P001"}, "fact_changes": {"F1": note}}
    v13.validate_fact_decisions(unit, blind, {**data, "verdict": "NEEDS_REVISION"})
    with pytest.raises(DomainError):
        v13.validate_fact_decisions(unit, blind, {**data, "verdict": "VERIFIED"})
    with pytest.raises(DomainError):
        v13.validate_fact_decisions(
            unit, blind, {**data, "fact_changes": {"F1": {**note, "extra": ["P999"]}}}
        )
