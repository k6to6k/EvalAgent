"""Local candidate proposal using only aggregate statistics and evidence aliases.

Legacy isolated candidate regression fixture migrated from B (2026-12-21).
It writes a dedicated local ``SqliteProposalStore`` and is *not* part of the
default serve/formal proposal path; keep it for historical reproduction only.
"""

from __future__ import annotations

import argparse
import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from openkb_eval.agent_core.config import load_evalagent_llm_config
from openkb_eval.agent_core.models import (
    OriginalReportBatch,
    ProposalType,
    RunSources,
    ToolLayer,
    ToolSpec,
    TriggerLevel,
)
from openkb_eval.agent_core.persistence import SqliteRunLogStore
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.candidate_run import TARGET, inspect_batch, load_candidate, require
from openkb_eval.evolve.demo import build_runner
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.llm.base import LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient
from openkb_eval.evolve.proposal_store import SqliteProposalStore

COMPONENT = "candidate_bm25_retrieval"
RECOUNT = "metric.recount"
COMPARE = "metric.compare_depth"


class BatchTool:
    def __init__(self, root, code, name, observations):
        self.spec = ToolSpec(
            name=name,
            layer=ToolLayer.METRIC,
            params_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        self.root, self.code, self.observations = root, code, observations

    def invoke(self, params):
        require(not params, "Read-only tools have no free parameters")
        m, hits, gold, evidence, _, _ = inspect_batch(self.root, self.code)
        if self.spec.name == RECOUNT:
            stats = dict(
                total=len(hits),
                hits_at_5=sum(hits.values()),
                target=0.9,
                ci_upper=m["confidence_interval"]["upper"],
            )
        else:
            deeper = {}
            for e in evidence.values():
                if e["probe"] != "retrieve" or e["k"] != 10:
                    continue
                q = e["case_id"]
                require(q in hits and q not in deeper, "Unexpected depth comparison")
                docs = [c["doc_id"] for c in e["metadata"]["response"]["chunks"]]
                deeper[q] = bool(set(docs[:5]) & gold[q])
            require(deeper.keys() == hits.keys(), "Missing paired queries")
            stats = dict(
                total=len(hits),
                hits_at_5_from_10=sum(deeper.values()),
                recovered=sum(deeper[q] and not hits[q] for q in hits),
                lost=sum(hits[q] and not deeper[q] for q in hits),
            )
        self.observations[self.spec.name] = stats
        return ToolOutput(
            ok=True,
            payload=stats,
            is_mock=False,
            evidence_locator=f"report://{self.code}/{self.spec.name}",
            summary="检索召回核对 " + json.dumps(stats),
        )


PLAN = """请为同域召回未达标规划两步只读取证。
第一步根据前5条真实检索结果复算命中，
第二步对比相同问题
扩大到10个候选、按文档去重保留前5条的命中变化。评价口径不变。
请结合风险选择核对重点与中止条件。
严格只返回一个 JSON 对象，不要代码块。
所有内容使用中文，按顺序输出两个步骤，无需工具名和参数。
{"intent":"诊断目的","steps":[{"purpose":"第一步目的","expected_evidence":"预期证据","stop_condition":"中止条件"},
{"purpose":"第二步目的","expected_evidence":"预期证据","stop_condition":"中止条件"}]}"""
ATTRIBUTE = """只返回 JSON。根据真实同域检索统计独立判断。
EV-01 是前5条检索结果复算，EV-02 是相同样本
扩大候选深度到10、按文档去重再取前5的配对观测。
目标值固定。评价K始终为5。
可选动作 1. 若有充分依据，建议仅在隔离环境验证候选深度5提高到10，须人工审批。
2. 若无改善或依据不足，不提案。
请特别检查样本数、净改善、剩余缺口和不确定性。不得把相关性说成唯一原因，不能声称已达标或已上线。
必须独立选择 decision 字符串，取值 TRIAL_DEPTH_10 或 NO_CHANGE。
返回以下单层 JSON 对象，用中文写实质分析。
{"decision":"选择一个动作","hypothesis":"检索假设","support_1":"EV-01的依据","support_2":"EV-02的依据",
"limitations":"证据限制","rationale":"为何作此选择","expected_gain":"预期和局限",
"verification_recipe":"复测步骤和延迟约束","rollback_plan":"回退条件和方法"}"""


class AggregateClient:
    """Send only numeric fields and fixed evidence aliases, never raw prompts."""

    def __init__(self, client, run_id, observations):
        self.client, self.run_id, self.observations = client, run_id, observations
        self.model_name = client.model_name

    def complete(self, request, budget):
        plan = request.task == "plan_recipe"
        if plan:
            data = {}
        else:
            require(
                request.task == "attribute_incident"
                and request.context_summary["evidence_ids"] == ["EV-01", "EV-02"],
                "Missing evidence",
            )
            data = {"EV-01": self.observations[RECOUNT], "EV-02": self.observations[COMPARE]}
            allowed = (
                {"total", "hits_at_5", "ci_upper", "target"},
                {"total", "hits_at_5_from_10", "recovered", "lost"},
            )
            require(
                all(set(d) <= fields for d, fields in zip(data.values(), allowed, strict=True)),
                "Unexpected field",
            )
            require(
                all(type(v) in (float, int) for d in data.values() for v in d.values()),
                "Non-numeric input",
            )
        safe = LLMRequest(
            task=request.task,
            schema_name=request.schema_name,
            messages=(
                LLMMessage("system", PLAN if plan else ATTRIBUTE),
                LLMMessage("user", json.dumps(data, allow_nan=False)),
            ),
        )
        try:
            response = self.client.complete(safe, budget)
        except Exception as exc:
            print("model error", type(exc).__name__, getattr(exc, "error_code", None))
            raise
        raw = response.raw
        incident = request.context_summary["incident_ref"]
        if plan:
            require(len(raw["steps"]) == 2, "Expected two read-only checks")
            steps = [
                dict(
                    step_id=i,
                    tool=tool,
                    params={},
                    purpose=step["purpose"],
                    expected_evidence=step["expected_evidence"],
                    stop_condition=step["stop_condition"],
                )
                for i, (tool, step) in enumerate(
                    zip((RECOUNT, COMPARE), raw["steps"], strict=True), 1
                )
            ]
            raw = dict(
                recipe_id=f"RCP-{self.run_id}",
                incident_ref=incident,
                intent=raw["intent"],
                steps=steps,
            )
        else:
            decision = raw["decision"]
            require(decision in {"TRIAL_DEPTH_10", "NO_CHANGE"}, "Unknown decision")
            trial = decision == "TRIAL_DEPTH_10"
            paired = data["EV-02"]
            if trial:
                require(paired["recovered"] > paired["lost"], "Trial lacks measured gain")
            links = [
                dict(
                    evidence_id=f"EV-{i:02d}",
                    source="METRIC_RESULT",
                    locator=f"report://{self.run_id[3:]}/{tool}",
                    supports=raw[f"support_{i}"],
                )
                for i, tool in enumerate((RECOUNT, COMPARE), 1)
            ]
            attribution = dict(
                status="SUFFICIENT_EVIDENCE" if trial else "INSUFFICIENT_EVIDENCE",
                root_cause_class="RETRIEVAL" if trial else None,
                hypothesis=raw["hypothesis"],
                evidence_chain=links,
                confidence_note=raw["limitations"],
                needs_further_probe=False,
            )
            proposals = []
            if trial:
                proposals.append(
                    dict(
                        proposal_id=f"PROP-{self.run_id}",
                        target_component=COMPONENT,
                        incident_ref=incident,
                        attribution_ref=f"ATTR-{self.run_id}",
                        proposal_type="retrieval_config",
                        risk_level="HIGH",
                        change_content={
                            "before": {"candidate_depth": 5},
                            "after": {"candidate_depth": 10},
                        },
                        evidence_chain=[link["evidence_id"] for link in links],
                        rationale=raw["rationale"],
                        expected_gain=raw["expected_gain"],
                        verification_recipe=raw["verification_recipe"],
                        rollback_plan=raw["rollback_plan"],
                    )
                )
            raw = dict(attribution=attribution, change_proposals=proposals)
        return replace(response, raw=raw)


def run(root, code, dest, env_path):
    root = root.resolve()
    rules, data = load_candidate(root, code)
    run_id = f"S4-{code}"
    registry = ToolRegistry()
    facts = {}
    for name in (RECOUNT, COMPARE):
        registry.register(BatchTool(root, code, name, facts))
    env = {}
    for line in env_path.read_text("utf-8-sig").splitlines():
        if line.startswith("OPENKB_EVALAGENT_LLM_") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip().strip("'\"")
    config = load_evalagent_llm_config(env=env)
    require(urlsplit(config.base_url).scheme == "https", "Model endpoint requires HTTPS")
    dest.mkdir(exist_ok=True, parents=True)
    with ExitStack() as stack:
        logs = stack.enter_context(SqliteRunLogStore(dest / "runs.sqlite3"))
        require(logs.get(run_id) is None, "Run already recorded")
        incidents = stack.enter_context(SqliteIncidentStore(dest / "incidents.sqlite3"))
        proposals = stack.enter_context(SqliteProposalStore(dest / "proposals.sqlite3"))
        client = stack.enter_context(OpenAICompatClient(config))
        runner, _ = build_runner(
            {},
            run_id=run_id,
            ruleset=rules,
            replay_input=data,
            perception_only=False,
            is_mock=False,
            metric_is_mock=False,
            registry=registry,
            max_rounds=1,
            llm_client=AggregateClient(client, run_id, facts),
            llm_call_limit=2,
            proposal_store=proposals,
            incident_store=incidents,
            run_log_store=logs,
            authorized_targets={(TARGET, ProposalType.RETRIEVAL_CONFIG, COMPONENT)},
            sources=RunSources(
                llm="online",
                perception_input="shared",
                metric="replay",
                probe="not_used",
                dataset="replay",
                persistence="local_sqlite",
            ),
        )
        result = runner.run(
            run_id=run_id,
            target_id=TARGET,
            trigger_level=TriggerLevel.T2,
            trigger_source="candidate-acceptance",
            original_batch=OriginalReportBatch(batch_id=code),
        )
        if result.error:
            print("stage error", result.error.get("error_code"), result.error.get("error_type"))
        print(
            [(s.stage.value, s.status) for s in result.log.stages], result.log.total_cost.llm_calls
        )
        (dest / "run.json").write_text(result.log.model_dump_json(indent=2), encoding="utf8")
        (dest / "statistics.json").write_text(json.dumps(facts, indent=2), encoding="utf8")
        if not result.context.proposal_refs:
            raise RuntimeError("No proposal queued. Check the saved stage statuses.")
        for ref in result.context.proposal_refs.values():
            print(ref, proposals.get(ref).status)
            (dest / "proposal.json").write_text(
                proposals.get(ref).proposal.model_dump_json(indent=2), encoding="utf8"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--online-env", type=Path, required=True)
    args = parser.parse_args()
    run(args.input, args.batch, args.out, args.online_env)


if __name__ == "__main__":
    main()
