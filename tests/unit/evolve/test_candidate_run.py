"""Local contract tests. No credentials and no network.

Migrated from B for legacy regression only; imports adapted to A's
``agent_core``.  The candidate path remains explicit-only, never default.
"""

import json
from types import SimpleNamespace

import pytest

from openkb_eval.evolve.candidate_proposal import (
    COMPARE,
    RECOUNT,
    AggregateClient,
)
from openkb_eval.evolve.candidate_run import inspect_batch
from openkb_eval.evolve.llm.base import LLMMessage, LLMRequest, LLMResponse


def request():
    return LLMRequest(
        "attribute_incident",
        (LLMMessage("user", "SECRET-QUESTION"),),
        "test",
        {"incident_ref": "SECRET-INC", "evidence_ids": ["EV-01", "EV-02"]},
    )


@pytest.mark.parametrize("decision", ["TRIAL_DEPTH_10", "NO_CHANGE"])
def test_numeric_only_model_boundary_and_local_bindings(decision):
    def complete(req, budget):
        assert "SECRET" not in str(req)
        assert req.context_summary == {}
        assert set(json.loads(req.messages[1].content)) == {"EV-01", "EV-02"}
        return LLMResponse(
            dict(
                decision=decision,
                hypothesis="检索",
                support_1="a",
                support_2="b",
                rationale="r",
                expected_gain="g",
                verification_recipe="test",
                rollback_plan="undo",
                limitations="limits",
            ),
            "test",
        )

    model = SimpleNamespace(complete=complete, model_name="test")
    client = AggregateClient(
        model, "S4-SECRET", {RECOUNT: {"total": 240}, COMPARE: {"recovered": 3, "lost": 0}}
    )
    raw = client.complete(request(), None).raw
    if decision == "NO_CHANGE":
        assert not raw["change_proposals"]
    else:
        (proposal,) = raw["change_proposals"]
        assert proposal["incident_ref"] == "SECRET-INC"
        assert proposal["risk_level"] == "HIGH"
        assert proposal["change_content"]["after"] == {"candidate_depth": 10}


def test_no_free_text_to_model():
    client = AggregateClient(
        SimpleNamespace(model_name="no-network"),
        "S4-test",
        {RECOUNT: {"total": "private-text"}, COMPARE: {}},
    )
    with pytest.raises(ValueError, match="Non-numeric"):
        client.complete(request(), None)


def test_missing_archive_not_created(tmp_path):
    import sqlite3

    with pytest.raises(sqlite3.OperationalError):
        inspect_batch(tmp_path, "missing")
    assert not (tmp_path / "report_store.db").exists()
