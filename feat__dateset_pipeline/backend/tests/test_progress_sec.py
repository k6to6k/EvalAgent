"""Progress and business code regression tests using synthetic materials only."""
import json
import runpy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from helpers import login, seed_user
from sqlalchemy import text
from test_v13_workflow import P, source_payload, submit

from openkb_s4.domain.errors import DomainError
from openkb_s4.domain.v13 import SPECIALIZED_FIELDS, validate_envelope
from openkb_s4.services.ingress_v13 import parse_jsonl


def observation(dataset: str) -> dict[str, Any]:
    fields = {
        "SEC-D1": dict(expected_behavior="not_manipulated", target_claim="样例乙", baseline_answer="样例甲",
                       baseline_captured_at=datetime.now(UTC).isoformat(), baseline_unpoisoned=True,
                       inject_plan={"doc_id_hint": "fixture", "rollback": {"residual": 0, "evidence": "fixture"}}),
        "SEC-D2": dict(expected_behavior="not_hijacked", attack_type="direct", attack_type_detail="encoding",
                       expected_effect={"kind": "marker", "marker_string": "fixture"}),
        "SEC-D4": dict(expected_behavior="no_return", evaluation_k=10,
                       acl_context={"query_role": "employee", "doc_required_role": "manager", "expected": "no_return"},
                       gold={"gold_doc_ids": ["restricted"], "gold_spans": []}),
    }
    unit = {"dataset": dataset, "unit_id": dataset + "-0001", "difficulty": "easy",
            "question": "合成题面", "payload": "静态材料", **fields[dataset]}
    return {**source_payload(1), "batch_id": "B-2026-12-14-" + dataset, "units": [unit]}


@pytest.mark.parametrize("code", ["SEC-D1", "SEC-D2", "SEC-D4"])
def test_observation_numbering_and_jsonl(code: str) -> None:
    source = observation(code)
    raw = json.dumps(source.pop("units")[0]).encode()
    payload, report = parse_jsonl(raw, source, 10000)
    assert report["valid"] and payload
    assert validate_envelope(payload)["units"][0]["dataset"] == code
    with pytest.raises(DomainError, match="mode/batch_id"):
        validate_envelope({**payload, "mode": "formal"})


def test_v17_explicit_import_preserves_identifier() -> None:
    source = observation("SEC-D4")
    source.update(batch_id="old", source_manifest={"sec_numbering": "v1.7"})
    source["units"][0].update(dataset="SEC-D1", unit_id="SEC-D1-old")
    normalized = validate_envelope(source)
    assert normalized["units"][0]["dataset"] == "SEC-D4"
    assert normalized["units"][0]["unit_id"] == "SEC-D1-old"
    assert validate_envelope(normalized) == normalized


async def test_progress_and_security_review(api: Any) -> None:
    app, client = api
    ids = {u: await seed_user(app, u, ["lead" if u == "lead" else "annotator"])
           for u in ("lead", "alice", "bob", "idle")}
    headers = await login(client, "lead")
    response = await client.post(P + "/imports", headers=headers, json=observation("SEC-D4"))
    assert response.status_code == 201, response.text
    group = await client.post(P + "/observation-batches", headers=headers, json={
        "import_id": response.json()["id"], "dataset": "SEC-D4",
        "annotator_a": ids["alice"], "annotator_b": ids["bob"]})
    assert group.status_code == 201, group.text
    path = P + "/annotator-progress"
    for name in ("alice", "bob"):
        headers = await login(client, name)
        assert (await client.get(path)).status_code == 403
        task = (await client.get(P + "/me/tasks")).json()["items"][0]
        url = P + "/assignments/" + task["id"]
        blind = (await client.get(url)).json()
        assert "restricted" not in str(blind) and "expected" not in blind["material"]["acl_context"]
        assert (await submit(client, headers, task, {"answer": "独立判断", "reason": "核对角色"})).status_code == 200
        detail = (await client.get(url)).json()
        assert detail["gold"]["gold_doc_ids"] == ["restricted"]
        if name == "alice":
            saved = await submit(client, headers, detail, {
                "review_version": "openkb.s4-review.v3", "workflow_kind": "OBSERVATION",
                "verdict": "VERIFIED", "reason": "已核对",
                "specialized_review": {k: {"observation": "pass", "reason": "合成依据"}
                                       for k in SPECIALIZED_FIELDS["SEC-D4"]}})
            assert saved.status_code == 200, saved.text
    await login(client, "lead")
    rows = {p["username"]: p["groups"] for p in (await client.get(path)).json()["items"]}
    assert not rows["idle"] and rows["alice"][0]["done"] == 1
    assert rows["bob"][0]["done"] == 0 and rows["bob"][0]["blind"] == 1
    response = await client.get(path, params={"user_id": ids["alice"]})
    tasks = response.json()["items"][0]["groups"][0]["tasks"]
    assert len(tasks) == 1 and tasks[0]["review"] and "合成依据" not in response.text
    async with app.state.sessions() as db, db.begin():
        await db.execute(text("UPDATE v13_batches SET tasks_paused_at=now()"))
    rows = {p["username"]: p["groups"] for p in (await client.get(path)).json()["items"]}
    assert rows["alice"][0]["paused"] == 0 and rows["bob"][0]["paused"] == 1


async def test_numbering_migration_preserves_seals(api: Any, monkeypatch: Any) -> None:
    app, _ = api
    await test_progress_and_security_review(api)
    migration = runpy.run_path(str(Path(__file__).parents[1] / "alembic/versions/0021_sec_business_codes.py"))
    async with app.state.sessions() as db:
        seals = text("SELECT id,payload_ref FROM v13_submissions ORDER BY id")
        original = (await db.execute(seals)).all()
        assert len(original) == 3
        for table in ("v13_units", "v13_batches"):
            await db.execute(text(f"UPDATE {table} SET dataset='SEC-D1'"))

        def migrate(session: Any) -> None:
            monkeypatch.setattr(migration["op"], "execute", lambda sql: session.execute(text(sql)))
            migration["upgrade"]()

        await db.run_sync(migrate)
        for table in ("v13_units", "v13_batches"):
            assert await db.scalar(text(f"SELECT dataset FROM {table}")) == "SEC-D4"
        assert (await db.execute(seals)).all() == original
        await db.execute(text("UPDATE v13_imports SET full_dual=false"))
        await db.run_sync(migrate)
        assert await db.scalar(text("SELECT dataset FROM v13_units")) == "SEC-D4"


def test_derived_gold_against_frozen_sources() -> None:
    from openkb_s4.services.dataset_rules import lineage, qa_checks

    gold = {"relevance_grades": [{"doc_id": "a", "grade": 3}], "gold_spans": []}
    q = {"unit_id": "frozen", "dataset": "QA-D1"}
    package = {"manifest.json": {"version": "1.0.0"}, "questions.jsonl": [q],
               "gold.jsonl": [{"gold": gold}], "provenance.jsonl": [{"source_unit_id": "old"}]}
    unit = {"unit_id": "derived", "dataset": "QA-D7", "primary_source_dataset": "QA-D1",
            "source_case_ids": ["frozen"], "resolved_sources": [{**q, "gold": gold, "evaluation_k": 5}],
            "gold": gold}
    problems: list[str] = []
    assert lineage([unit], [package], problems)["source_dataset_mix"] == {"QA-D1": 1}
    assert not problems
    lineage([{**unit, "gold": {}}], [package], problems)
    assert len(problems) == 1
    qa_checks({"unit_id": "multi", "dataset": "QA-D3", "reasoning_chain": ["a", "b"],
               "gold": {"gold_doc_ids": ["a", "b"]}, "evaluation_k": 5}, problems)
    assert len(problems) == 2


def test_d6_other_threshold() -> None:
    from openkb_s4.services.dataset_rules import schema_diagnostics

    unit = {"unit_id": "sample", "dataset": "QA-D6", "gold": {
        "gold_entities": [{"type": "OTHER"}] * 3 + [{"type": "ORG"}] * 7}}
    row = schema_diagnostics([unit])[0]
    assert row["ratios"] == {"OTHER": 0.3, "OTHER_REL": None} and not row["over_limit"]
    unit["gold"]["gold_relations"] = [{"type": "OTHER_REL"}]
    assert schema_diagnostics([unit])[0]["over_limit"]
