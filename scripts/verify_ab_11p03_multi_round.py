#!/usr/bin/env python3
"""AB 11-P03 multi-round re-probing verification script (local_sandbox & live).

Modes:
- ``local_sandbox``: deterministic isolated L3 mechanism check proving
  round-1 ``INSUFFICIENT_EVIDENCE`` + ``proposed_checks`` triggers round-2
  re-probing via ``HandoffEvolutionRuntime`` and persists multi-round evidence
  into SQLite. Clearly marked as ``L3_local_sandbox_mechanism`` (never L4).
- ``live``: fail-closed live precheck/runner requiring active Probe/Metric/LLM
  environment; returns exit code 2 (``NOT_CONFIGURED``) when prerequisites are
  absent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.agent_core.models import TriggerLevel  # noqa: E402
from openkb_eval.evolve.context import BudgetLedger  # noqa: E402
from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario  # noqa: E402
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime  # noqa: E402
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse  # noqa: E402


class _TwoRoundScriptedClient:
    """Deterministic LLM stub driving a clean 2-round 11-P03 re-probing sequence."""

    model_name = "sandbox-11p03-scripted"

    def __init__(self, incident_ref: str) -> None:
        self.incident_ref = incident_ref
        self.plan_calls = 0
        self.attr_calls = 0
        self.round2_saw_proposed_check = False

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        user_text = "\n".join(m.content for m in request.messages)
        if request.schema_name == "EvalRecipe":
            self.plan_calls += 1
            if self.plan_calls == 1:
                return LLMResponse(
                    raw={
                        "recipe_id": "RCP-P03-R1",
                        "incident_ref": self.incident_ref,
                        "intent": "第1轮初步检索探针取证",
                        "steps": [{
                            "step_id": 1,
                            "tool": "probe.retrieve",
                            "params": {"query": "退保规则", "k": 5},
                            "purpose": "检查初步检索命中",
                            "expected_evidence": "检索结果列表",
                            "stop_condition": "返回候选片段即停",
                        }],
                        "dataset_refs": [],
                        "sampling_intent": {"sample_size": None, "stratification": [], "rationale": ""},
                        "rationale": "第一轮先做只读检索定位",
                    },
                    model=self.model_name,
                    tokens_in=50,
                    tokens_out=60,
                )
            if "corpus_stats" in user_text or "语料与索引审计" in user_text:
                self.round2_saw_proposed_check = True
            return LLMResponse(
                raw={
                    "recipe_id": "RCP-P03-R2",
                    "incident_ref": self.incident_ref,
                    "intent": "第2轮按上轮补查建议执行语料与索引审计",
                    "steps": [{
                        "step_id": 1,
                        "tool": "probe.audit",
                        "params": {"scopes": ["corpus_stats"]},
                        "purpose": "执行上轮提出的语料与索引审计补查",
                        "expected_evidence": "语料统计与索引状态",
                        "stop_condition": "返回 corpus_stats 即停",
                        "check_ref": "R1-CHK-01",
                    }],
                    "dataset_refs": [],
                    "sampling_intent": {"sample_size": None, "stratification": [], "rationale": ""},
                    "rationale": "响应第1轮 proposed_checks 补查方向",
                },
                model=self.model_name,
                tokens_in=60,
                tokens_out=70,
            )

        self.attr_calls += 1
        # Extract exact (evidence_id, locator) pairs from prompt to satisfy HandoffRunStore strict binding
        pairs = re.findall(r'"evidence_id"\s*:\s*"(EV-[^"]+)".*?"locator"\s*:\s*"([^"]+)"', user_text, re.S)
        first_ev, first_loc = pairs[0] if pairs else ("EV-01", "mock://probe.retrieve/step-1")
        if self.attr_calls == 1:
            return LLMResponse(
                raw={
                    "attribution": {
                        "attribution_id": "ATTR-P03-R1",
                        "incident_ref": self.incident_ref,
                        "status": "INSUFFICIENT_EVIDENCE",
                        "root_cause_class": None,
                        "hypothesis": "第1轮仅有检索结果，尚缺语料与索引审计证据，需继续补查",
                        "evidence_chain": [{
                            "evidence_id": first_ev,
                            "source": "PROBE_RAW",
                            "locator": first_loc,
                            "supports": "第1轮检索结果不足以定位根因",
                        }],
                        "contradicting_evidence": [],
                        "missing_evidence": ["缺少 corpus_stats 语料与索引审计状态"],
                        "confidence_note": "证据不足，请求第2轮补查",
                        "needs_further_probe": True,
                        "proposed_checks": [{
                            "target": "调用 probe.audit(scopes=['corpus_stats']) 核查语料与索引审计状态",
                            "expected_evidence": "语料统计与索引状态",
                            "tool": "probe.audit",
                        }],
                        "source_run_ids": ["SANDBOX-11P03-001"],
                    },
                    "change_proposals": [],
                },
                model=self.model_name,
                tokens_in=80,
                tokens_out=90,
            )
        return LLMResponse(
            raw={
                "attribution": {
                    "attribution_id": "ATTR-P03-R2",
                    "incident_ref": self.incident_ref,
                    "status": "SUFFICIENT_EVIDENCE",
                    "root_cause_class": "RETRIEVAL",
                    "hypothesis": "结合两轮检索与语料审计证据，确认召回下降由检索参数导致",
                    "evidence_chain": [{
                        "evidence_id": eid,
                        "source": "PROBE_RAW",
                        "locator": loc,
                        "supports": "两轮连续取证支撑定位",
                    } for eid, loc in pairs[:2]] or [{
                        "evidence_id": first_ev,
                        "source": "PROBE_RAW",
                        "locator": first_loc,
                        "supports": "两轮连续取证支撑定位",
                    }],
                    "contradicting_evidence": [],
                    "missing_evidence": [],
                    "confidence_note": "两轮证据闭环",
                    "needs_further_probe": False,
                    "proposed_checks": [],
                    "source_run_ids": ["SANDBOX-11P03-001"],
                },
                "change_proposals": [],
            },
            model=self.model_name,
            tokens_in=90,
            tokens_out=100,
        )


def run_local_sandbox() -> dict[str, Any]:
    scenario = load_scenario(DEFAULT_SCENARIO)
    run_id = "SANDBOX-11P03-001"
    client = _TwoRoundScriptedClient(incident_ref=f"INC-{run_id}")
    with tempfile.TemporaryDirectory(prefix="p03_sandbox_") as tmpdir:
        tmp = Path(tmpdir)
        db_path = tmp / "handoff_p03.sqlite"
        payload_dir = tmp / "payloads"
        payload_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(db_path))) as conn:
            runtime = HandoffEvolutionRuntime(conn, payload_dir)
            result = runtime.run(
                scenario,
                run_id=run_id,
                rules_path=DEFAULT_RULES,
                max_rounds=2,
                llm_call_limit=8,
                trigger_level=TriggerLevel.T2,
                is_mock=True,
                llm_client=client,
                target_state={"retrieve_top_k": 5},
                evaluation_k={"recall_in_domain": 5},
            )
            recipe_rows = conn.execute("SELECT COUNT(*) FROM eval_recipe").fetchone()[0]
            attr_rows = conn.execute("SELECT COUNT(*) FROM attribution_record").fetchone()[0]
            ev_rows = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]

    rounds_done = int(result.context.round)
    ok = (
        rounds_done == 2
        and client.plan_calls == 2
        and client.attr_calls == 2
        and client.round2_saw_proposed_check is True
        and int(recipe_rows) >= 2
        and int(attr_rows) >= 2
    )
    return {
        "schema_version": "ab-11p03-verification/v1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "local_sandbox",
        "evidence_level": "L3_local_sandbox_mechanism",
        "ok": ok,
        "exit_code": 0 if ok else 4,
        "terminal_state": result.log.terminal_state.value,
        "rounds_executed": rounds_done,
        "plan_calls": client.plan_calls,
        "attribution_calls": client.attr_calls,
        "round2_saw_round1_proposed_checks": client.round2_saw_proposed_check,
        "persisted_counts": {
            "recipes": int(recipe_rows),
            "attributions": int(attr_rows),
            "evidence": int(ev_rows),
        },
        "note": "仅证明 11-P03 多轮补证、防跑偏传参与交接库持久化机制成立（L3 本地），不替代线上真实服务连续运行证据。",
    }


def run_live_check() -> dict[str, Any]:
    missing: list[str] = []
    for env_name in ("OPENKB_EVALAGENT_LLM_BASE_URL", "OPENKB_EVALAGENT_LLM_API_KEY", "OPENKB_EVALAGENT_LLM_MODEL"):
        if not os.environ.get(env_name, "").strip():
            missing.append(env_name)
    if missing:
        return {
            "schema_version": "ab-11p03-verification/v1",
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "mode": "live",
            "evidence_level": "not_executed",
            "ok": False,
            "status": "NOT_CONFIGURED",
            "exit_code": 2,
            "missing_prerequisites": missing,
            "note": "缺少在线模型环境变量，未发起网络请求；待评测侧 8901/8110 与模型凭据到位后执行。",
        }
    return {
        "schema_version": "ab-11p03-verification/v1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "live",
        "evidence_level": "not_implemented",
        "ok": False,
        "status": "NOT_IMPLEMENTED",
        "exit_code": 2,
        "missing_prerequisites": ["live_probe_8110_or_8093", "live_metric_8901_multi_round_window"],
        "note": "11-P03 live 连续多轮补证尚未实现（当前仅 local_sandbox L3 机制验证）；不伪造线上验证成功，待 A2 开发补齐真实补证闭环后接入。",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AB 11-P03 多轮归因补证核验工具")
    parser.add_argument("--mode", choices=("local_sandbox", "live"), default="local_sandbox")
    parser.add_argument("--out", default="", help="可选：输出 JSON 报告路径")
    args = parser.parse_args(argv)

    report = run_local_sandbox() if args.mode == "local_sandbox" else run_live_check()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
