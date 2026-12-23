"""N4: four original A proposals (0005/0007/0009/0012) remain blocked."""
from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.agent_core.models import (
    ChangeContent, ChangeProposal, EvidenceRef, EvidenceSource, ProposalType, RiskLevel,
)
from openkb_eval.evolve.formal_assembly import build_formal_router
from openkb_eval.evolve.proposal_capability import assess_proposal_capability
from openkb_eval.evolve.proposal_store import ProposalSubmission

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests" / "fixtures" / "a_proposals_20261222_sanitized.json"


def _router(tmp_path: Path):
    settings = load_agent_settings(str(ROOT / "data" / "wiki_e2e" / "agent.yaml"))
    target = tmp_path / "wiki_retrieval_config.json"
    target.write_text(json.dumps({"retrieve_top_k": 5}), encoding="utf-8")
    binding = {
        "target_id": "fastgpt", "adapter_id": "fg_whitebox", "settings": settings,
        "settings_path": str(ROOT / "data" / "wiki_e2e" / "agent.yaml"),
        "retrieval_config_path": str(target),
        "rules_path": str(ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"),
        "shared_path": str(tmp_path / "shared.sqlite3"), "shared_run": "x", "max_rounds": 3,
    }
    return build_formal_router(binding)


def _submission(entry: dict) -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-20261222-0005", round=1, target_id=entry["target_id"],
        recipe_id="RCP-A-ORIGINAL", is_mock=False,
        proposal=ChangeProposal(
            proposal_id=entry["title"], incident_ref="INC-A-ORIGINAL",
            attribution_ref="ATTR-A-ORIGINAL", proposal_type=ProposalType(entry["proposal_type"]),
            target_component=entry["target_component"],
            change_content=ChangeContent(before=entry["before"], after=entry["after"]),
            rationale="A original proposal regression (sanitized)", evidence_chain=["EV-01"],
            expected_gain="A expected retrieval gain", rollback_plan="restore previous config",
            risk_level=RiskLevel(entry["risk_level"]),
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="report-store://sanitized/original-proposal", supports="sanitized regression",
            produced_by_step=1, is_mock=False,
        ),),
    )


def test_four_original_a_proposals_are_all_blocked(tmp_path: Path) -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    entries = fixture["proposals"]
    assert [e["title"] for e in entries] == [
        "PROP-RUN-20261222-0005-01", "PROP-RUN-20261222-0007-01",
        "PROP-RUN-20261222-0009-01", "PROP-RUN-20261222-0012-01",
    ]
    router = _router(tmp_path)
    results = []
    for entry in entries:
        result = assess_proposal_capability(router, _submission(entry))
        results.append((entry, result))
        assert result["supported"] is False, entry["title"]
        for code in entry["expected_blocked_codes"]:
            assert code in result["codes"], (entry["title"], code, result["codes"])
        assert "EXECUTOR_NOT_REGISTERED" in result["codes"]
        assert "FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE" in result["codes"]
        assert "FIELD_NOT_ALLOWED" in result["codes"]
        assert result["target_capability"]["writable"] is False
    # 0012 was APPLIED/ROLLED_BACK in A's snapshot; still not executable/effective
    # and must not be used to claim FastGPT gain.
    applied = next(r for e, r in results if e["title"].endswith("0012-01"))
    assert applied["supported"] is False
    assert "EXECUTOR_NOT_REGISTERED" in applied["codes"]
    assert fixture["not_a_formal_change"] is True
