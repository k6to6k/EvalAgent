"""AB Wave 3 joint alignment tests: A4.1 company config, G3 handoff wiring, 11-P01, 11-P03, 11-P04."""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.agent_core.models import ProposalType, TriggerLevel
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse

ROOT = Path(__file__).resolve().parents[3]


def test_company_fresh_yaml_honors_env_dual_model_switching(monkeypatch) -> None:
    cfg_path = ROOT / "config" / "agent.company_fresh.yaml"
    gateway = "https://model-api-v3.myaifast.com/maiya/v1"
    for model_name in ("deepseek-v4.1-flash", "GLM-5.3-Flash"):
        monkeypatch.setenv("OPENKB_EVALAGENT_LLM_BASE_URL", gateway)
        monkeypatch.setenv("OPENKB_EVALAGENT_LLM_MODEL", model_name)
        settings = load_agent_settings(str(cfg_path))
        assert settings.llm.base_url == gateway
        assert settings.llm.model == model_name
        assert settings.llm.timeout_s == 300
        assert settings.llm.max_retries == 2


class _AlwaysBadPlanClient:
    model_name = "bad-plan-test"

    def __init__(self, incident_ref: str) -> None:
        self.incident_ref = incident_ref

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        user_text = "\n".join(m.content for m in request.messages)
        if request.schema_name == "EvalRecipe" or "recipe_id" in user_text:
            return LLMResponse(raw={"invalid": "recipe"}, model=self.model_name, tokens_in=1, tokens_out=1)
        return LLMResponse(
            raw={
                "attribution": {
                    "attribution_id": "ATTR-P01-1",
                    "incident_ref": self.incident_ref,
                    "status": "INSUFFICIENT_EVIDENCE",
                    "root_cause_class": None,
                    "hypothesis": "仅默认只读审计，证据尚不足以生成写提案",
                    "evidence_chain": [],
                    "contradicting_evidence": [],
                    "missing_evidence": ["缺进一步检索样本"],
                    "confidence_note": "低",
                    "needs_further_probe": False,
                    "proposed_checks": [],
                    "source_run_ids": ["TEST-11P01-HANDOFF"],
                },
                "change_proposals": [],
            },
            model=self.model_name,
            tokens_in=1,
            tokens_out=1,
        )


def test_11p01_default_plan_fallback_persists_readonly_evidence_in_handoff(tmp_path: Path) -> None:
    scenario = load_scenario(DEFAULT_SCENARIO)
    run_id = "TEST-11P01-HANDOFF"
    db_path = tmp_path / "handoff_p01.sqlite"
    payload_dir = tmp_path / "payloads"
    payload_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        runtime = HandoffEvolutionRuntime(conn, payload_dir)
        result = runtime.run(
            scenario,
            run_id=run_id,
            rules_path=DEFAULT_RULES,
            max_rounds=1,
            llm_call_limit=4,
            trigger_level=TriggerLevel.T2,
            is_mock=True,
            llm_client=_AlwaysBadPlanClient(incident_ref=f"INC-{run_id}"),
        )
        recipes = conn.execute("SELECT recipe_code, validation_status FROM eval_recipe").fetchall()
        proposals = conn.execute("SELECT COUNT(*) FROM change_request").fetchone()[0]
        ev_count = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]

    assert int(result.context.round) == 1
    assert any(str(r[1]) == "PASSED" for r in recipes)
    assert int(proposals) == 0
    assert int(ev_count) >= 1


class _G3ProposalClient:
    """Returns a valid plan, then an attribution proposing a chosen ``before.retrieve_top_k``."""

    model_name = "g3-test-client"

    def __init__(self, incident_ref: str, proposed_before_top_k: int) -> None:
        self.incident_ref = incident_ref
        self.proposed_before_top_k = proposed_before_top_k

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        user_text = "\n".join(m.content for m in request.messages)
        if request.schema_name == "EvalRecipe" or "recipe_id" in user_text:
            return LLMResponse(
                raw={
                    "recipe_id": "RCP-G3-HANDOFF",
                    "incident_ref": self.incident_ref,
                    "intent": "检索取证",
                    "steps": [{
                        "step_id": 1,
                        "tool": "probe.retrieve",
                        "params": {"query": "招生简章", "k": 5},
                        "purpose": "检视召回片段",
                        "expected_evidence": "检索片段",
                        "stop_condition": "返回片段即停",
                    }],
                    "dataset_refs": [],
                    "sampling_intent": {"sample_size": None, "stratification": [], "rationale": ""},
                    "rationale": "最小取证",
                },
                model=self.model_name,
                tokens_in=10,
                tokens_out=10,
            )
        pairs = re.findall(r'"evidence_id"\s*:\s*"(EV-[^"]+)".*?"locator"\s*:\s*"([^"]+)"', user_text, re.S)
        eid, loc = pairs[0] if pairs else ("EV-01", "mock://probe.retrieve/step-1")
        return LLMResponse(
            raw={
                "attribution": {
                    "attribution_id": "ATTR-G3-1",
                    "incident_ref": self.incident_ref,
                    "status": "SUFFICIENT_EVIDENCE",
                    "root_cause_class": "RETRIEVAL",
                    "hypothesis": "需要调大 retrieve_top_k",
                    "evidence_chain": [{
                        "evidence_id": eid,
                        "source": "PROBE_RAW",
                        "locator": loc,
                        "supports": "片段召回偏低",
                    }],
                    "contradicting_evidence": [],
                    "missing_evidence": [],
                    "confidence_note": "明确",
                    "needs_further_probe": False,
                    "proposed_checks": [],
                    "source_run_ids": ["TEST-G3"],
                },
                "change_proposals": [{
                    "proposal_id": "PROP-G3-HANDOFF-1",
                    "incident_ref": self.incident_ref,
                    "attribution_ref": "ATTR-G3-1",
                    "proposal_type": "retrieval_config",
                    "target_component": "wiki_zh.retrieval",
                    "change_content": {
                        "before": {"retrieve_top_k": self.proposed_before_top_k},
                        "after": {"retrieve_top_k": 8},
                    },
                    "rationale": "提升召回率",
                    "evidence_chain": [eid],
                    "expected_gain": "recall_in_domain +0.05",
                    "verification_recipe": "复测 QA-D2 同口径观察两周期",
                    "rollback_plan": "恢复 retrieve_top_k 为原值",
                    "risk_level": "MEDIUM",
                    "approval_mode": "MANUAL",
                    "status": "PENDING",
                }],
            },
            model=self.model_name,
            tokens_in=10,
            tokens_out=10,
        )


def test_handoff_runtime_enforces_g3_before_state_and_blocks_wrong_before(tmp_path: Path) -> None:
    scenario = load_scenario(DEFAULT_SCENARIO)
    target_id = str(scenario.get("target_id") or "SYS-MOCK-001")
    auth_targets = [(target_id, ProposalType.RETRIEVAL_CONFIG, "wiki_zh.retrieval")]

    # Case 1: wrong before (10 != real target_state 5) must be blocked -> 0 proposals queued
    db_bad = tmp_path / "g3_bad.sqlite"
    with closing(sqlite3.connect(str(db_bad))) as conn:
        rt_bad = HandoffEvolutionRuntime(conn, tmp_path / "p_bad")
        rt_bad.run(
            scenario,
            run_id="TEST-G3-BAD",
            rules_path=DEFAULT_RULES,
            max_rounds=1,
            llm_call_limit=4,
            trigger_level=TriggerLevel.T2,
            is_mock=True,
            llm_client=_G3ProposalClient(incident_ref="INC-TEST-G3-BAD", proposed_before_top_k=10),
            authorized_targets=auth_targets,
            target_state={"retrieve_top_k": 5},
            evaluation_k={"recall_in_domain": 5},
        )
        bad_proposals = conn.execute("SELECT COUNT(*) FROM change_request").fetchone()[0]
    assert int(bad_proposals) == 0

    # Case 2: exact before (5 == real target_state 5) passes G3 validation and enters approval queue
    db_ok = tmp_path / "g3_ok.sqlite"
    with closing(sqlite3.connect(str(db_ok))) as conn:
        rt_ok = HandoffEvolutionRuntime(conn, tmp_path / "p_ok")
        rt_ok.run(
            scenario,
            run_id="TEST-G3-OK",
            rules_path=DEFAULT_RULES,
            max_rounds=1,
            llm_call_limit=4,
            trigger_level=TriggerLevel.T2,
            is_mock=True,
            llm_client=_G3ProposalClient(incident_ref="INC-TEST-G3-OK", proposed_before_top_k=5),
            authorized_targets=auth_targets,
            target_state={"retrieve_top_k": 5},
            evaluation_k={"recall_in_domain": 5},
        )
        ok_proposals = conn.execute("SELECT chg_code, status FROM change_request").fetchall()
    assert len(ok_proposals) == 1
    assert str(ok_proposals[0][1]) == "pending"


def test_11p03_and_11p04_verifier_scripts_offline_and_fail_closed(tmp_path: Path, capsys, monkeypatch) -> None:
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import verify_ab_11p03_multi_round as p03
    import verify_ab_11p04_dual_model as p04

    out_p03 = tmp_path / "p03.json"
    rc_p03 = p03.main(["--mode", "local_sandbox", "--out", str(out_p03)])
    assert rc_p03 == 0
    doc_p03 = json.loads(capsys.readouterr().out)
    assert doc_p03["ok"] is True
    assert doc_p03["rounds_executed"] == 2
    assert doc_p03["round2_saw_round1_proposed_checks"] is True

    out_p04 = tmp_path / "p04_off.json"
    rc_p04 = p04.main(["--mode", "contract_offline", "--out", str(out_p04)])
    assert rc_p04 == 0
    doc_p04 = json.loads(capsys.readouterr().out)
    assert doc_p04["ok"] is True
    assert len(doc_p04["config_switch_checks"]) == 4

    # Live mode without API key must fail-closed with exit code 2
    monkeypatch.delenv("OPENKB_EVALAGENT_LLM_API_KEY", raising=False)
    rc_live = p04.main(["--mode", "live"])
    assert rc_live == 2
    doc_live = json.loads(capsys.readouterr().out)
    assert doc_live["status"] == "NOT_CONFIGURED"
