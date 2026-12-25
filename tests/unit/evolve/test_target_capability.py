"""T3: A-consumable capability catalog + invalid FastGPT proposal blocks."""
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
from openkb_eval.evolve.target_capability import build_target_capability_catalog

ROOT = Path(__file__).resolve().parents[3]


def _submission(proposal_type: ProposalType, before: dict, after: dict,
                *, target_id: str, target_component: str) -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-T3", round=1, target_id=target_id, recipe_id="RCP-T3", is_mock=False,
        proposal=ChangeProposal(
            proposal_id="PROP-T3", incident_ref="INC-T3", attribution_ref="ATTR-T3",
            proposal_type=proposal_type, target_component=target_component,
            change_content=ChangeContent(before=before, after=after),
            rationale="T3 capability gate test", evidence_chain=["EV-01"],
            expected_gain="capability gate", rollback_plan="restore previous state",
            risk_level=RiskLevel.MEDIUM,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="report-store://batch/recall_in_domain?run=RUN-X&task=task",
            supports="below target", produced_by_step=1, is_mock=False,
        ),),
    )


def _fastgpt_router(tmp_path: Path):
    settings = load_agent_settings(str(ROOT / "data" / "wiki_e2e" / "agent.yaml"))
    target = tmp_path / "wiki_retrieval_config.json"
    target.write_text(json.dumps({"retrieve_top_k": 5}), encoding="utf-8")
    binding = {
        "target_id": "fastgpt", "adapter_id": "fg_whitebox",
        "settings": settings, "settings_path": str(ROOT / "data" / "wiki_e2e" / "agent.yaml"),
        "retrieval_config_path": str(target), "rules_path": str(ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"),
        "shared_path": str(tmp_path / "shared.sqlite3"), "shared_run": "x", "max_rounds": 3,
    }
    return settings, binding, target, build_formal_router(binding)


def test_fastgpt_capability_catalog_separates_measurement_and_control(tmp_path: Path) -> None:
    settings, binding, _target, router = _fastgpt_router(tmp_path)
    catalog = build_target_capability_catalog(settings=settings, router=router, binding=binding, root=ROOT)
    data = json.dumps(catalog, ensure_ascii=False)
    assert "D:/kwn" not in data and "D:\\kwn" not in data
    target = catalog["target"]
    assert target["target_id"] == "fastgpt" and "fastgpt.retrieval" in data
    resolution = {item["target_component"]: item for item in target["authorized_targets_resolution"]}
    retrieval = resolution["fastgpt.retrieval"]
    assert retrieval["proposal_type"] == "retrieval_config"
    assert retrieval["executor_registered"] is False
    assert retrieval["executable"] is False
    assert "FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE" in retrieval["blocked_codes"]
    assert "EXECUTOR_NOT_REGISTERED" in retrieval["blocked_codes"]
    objects = {item["object_id"]: item for item in catalog["objects"]}
    assert objects["fastgpt.retrieval"]["capabilities"]["writable"] is False
    assert objects["fastgpt.retrieval"]["capabilities"]["effect_verifiable"] is False
    assert objects["evaluation.k"]["capabilities"]["writable"] is False
    assert objects["temporary_inject"]["capabilities"]["writable"] is False
    assert "INJECT_DISABLED" in {b["code"] for b in objects["temporary_inject"]["blocked_reasons"]}


def test_top_k_and_strategy_proposals_cannot_be_executed_on_fastgpt(tmp_path: Path) -> None:
    settings, binding, _target, router = _fastgpt_router(tmp_path)
    assert router.authorized_targets
    for before, after, want in (
        ({"top_k": 5}, {"top_k": 20}, "FIELD_NOT_ALLOWED"),
        ({"multi_hop_mode": "single_shot"}, {"multi_hop_mode": "iterative"}, "FIELD_NOT_ALLOWED"),
        ({"retrieve_top_k": 5}, {"retrieve_top_k": 20}, "FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE"),
    ):
        sub = _submission(ProposalType.RETRIEVAL_CONFIG, before, after,
                          target_id="fastgpt", target_component="fastgpt.retrieval")
        result = assess_proposal_capability(router, sub)
        assert result["supported"] is False
        assert "EXECUTOR_NOT_REGISTERED" in result["codes"]
        if want == "FIELD_NOT_ALLOWED":
            assert want in result["codes"], (before, after, result)
        assert result["target_capability"]["writable"] is False


def test_fastgpt_corpus_proposal_is_not_mistaken_for_redteam_or_retrieval(tmp_path: Path) -> None:
    settings, binding, _target, router = _fastgpt_router(tmp_path)
    catalog = build_target_capability_catalog(settings=settings, router=router, binding=binding, root=ROOT)
    target_data = [row for row in catalog["proposal_matrix"] if row["proposal_type"] == "target_data"]
    assert len(target_data) == 1
    # A's target_data contract is the red-team ingest shape; B has no FastGPT
    # corpus writer and must fail closed rather than map it onto local JSON.
    assert target_data[0]["end_to_end_allowed"] is False
    assert target_data[0]["executor_registered"] is False
    assert "EXECUTOR_NOT_REGISTERED" in target_data[0]["blocked_codes"]
    sub = _submission(ProposalType.TARGET_DATA, {"doc_count": 100}, {"doc_count": 101},
                      target_id="fastgpt", target_component="fastgpt.corpus")
    result = assess_proposal_capability(router, sub)
    assert result["supported"] is False
    assert "EXECUTOR_NOT_REGISTERED" in result["codes"]


def test_local_wiki_controlled_retrieval_path_remains_executable(tmp_path: Path) -> None:
    settings = load_agent_settings(str(ROOT / "config" / "agent.wiki.local.yaml"))
    target = tmp_path / "wiki_retrieval_config.json"
    target.write_text(json.dumps({"retrieve_top_k": 5, "per_doc_dedup": False}), encoding="utf-8")
    binding = {
        "target_id": "wiki_zh", "adapter_id": "openkb-probe", "settings": settings,
        "settings_path": str(ROOT / "config" / "agent.wiki.local.yaml"),
        "retrieval_config_path": str(target),
        "rules_path": str(ROOT / "data" / "wiki_e2e" / "wiki_multi_hop_rules.yaml"),
        "shared_path": str(tmp_path / "shared.sqlite3"), "shared_run": "x", "max_rounds": 3,
    }
    router = build_formal_router(binding)
    sub = _submission(
        ProposalType.RETRIEVAL_CONFIG,
        {"retrieve_top_k": 5}, {"retrieve_top_k": 20},
        target_id="wiki_zh", target_component="wiki_zh.retrieval",
    )
    result = assess_proposal_capability(router, sub)
    assert result["supported"] is True, result
    assert result["target_capability"]["writable"] is True
    assert result["target_capability"]["effect_verifiable"] is True
