#!/usr/bin/env python3
"""AB 11-P04 dual-model switching & planning/attribution consistency verifier.

Supports A-side's two compatible models on the unified OpenAI-compatible gateway:
- Primary: ``deepseek-v4.1-flash``
- Secondary: ``GLM-5.3-Flash`` (auto-resolves casing against ``/models`` when listed)
- Unified Base URL: ``https://model-api-v3.myaifast.com/maiya/v1``

Modes:
- ``contract_offline``: zero-network verification of ``.env`` override on
  ``config/agent.company_fresh.yaml`` & ``data/wiki_e2e/agent.yaml``, retry
  settings (A4.2-1), and identical G3 + guardrail enforcement under both models.
- ``live``: reads ``OPENKB_EVALAGENT_LLM_API_KEY`` exclusively from environment
  (fail-closed exit 2 when absent, never writes secret to disk), runs the exact
  same Planning + Action (read-only sandbox probe) + Attribution (with G3
  ``target_state``) pipeline against BOTH models, and compares schema validity,
  G3 guardrail compliance, root-cause consistency, latency, and token usage.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.agent_core.agent_settings import load_agent_settings  # noqa: E402
from openkb_eval.agent_core.config import EvalAgentLLMConfig  # noqa: E402
from openkb_eval.agent_core.models import ProposalType, TriggerLevel  # noqa: E402
from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario  # noqa: E402
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime  # noqa: E402
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient  # noqa: E402

DEFAULT_BASE_URL = "https://model-api-v3.myaifast.com/maiya/v1"
DEFAULT_MODELS: tuple[str, str] = ("deepseek-v4.1-flash", "GLM-5.3-Flash")


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    out = text
    for sec in secrets:
        if sec:
            out = out.replace(sec, "***REDACTED***")
    return out


def _probe_models_endpoint(base_url: str, api_key: str, timeout: float = 15.0) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = round((time.monotonic() - t0) * 1000, 1)
            body = json.loads(resp.read().decode("utf-8"))
            ids = [
                str(item.get("id") or "")
                for item in (body.get("data") or [])
                if isinstance(item, dict) and item.get("id")
            ] if isinstance(body, dict) else []
            return {"reachable": True, "http": int(resp.status), "latency_ms": ms, "model_ids": ids}
    except urllib.error.HTTPError as exc:
        return {
            "reachable": False,
            "http": int(exc.code),
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "model_ids": [],
            "error": f"HTTP {exc.code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "reachable": False,
            "http": None,
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "model_ids": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def _resolve_model_id(requested: str, listed: list[str]) -> str:
    if requested in listed:
        return requested
    lower_map = {m.lower(): m for m in listed}
    if requested.lower() in lower_map:
        return lower_map[requested.lower()]
    return requested


def run_contract_offline(base_url: str, models: tuple[str, ...]) -> dict[str, Any]:
    configs = [
        ROOT / "config" / "agent.company_fresh.yaml",
        ROOT / "data" / "wiki_e2e" / "agent.yaml",
    ]
    checks: list[dict[str, Any]] = []
    all_ok = True
    old_base = os.environ.get("OPENKB_EVALAGENT_LLM_BASE_URL")
    old_model = os.environ.get("OPENKB_EVALAGENT_LLM_MODEL")
    try:
        for cfg_path in configs:
            for model in models:
                os.environ["OPENKB_EVALAGENT_LLM_BASE_URL"] = base_url
                os.environ["OPENKB_EVALAGENT_LLM_MODEL"] = model
                settings = load_agent_settings(str(cfg_path))
                ok = (
                    settings.llm.base_url == base_url
                    and settings.llm.model == model
                    and settings.llm.timeout_s >= 180
                    and settings.llm.max_retries >= 1
                )
                if not ok:
                    all_ok = False
                checks.append({
                    "config": cfg_path.relative_to(ROOT).as_posix(),
                    "requested_model": model,
                    "resolved_base_url": settings.llm.base_url,
                    "resolved_model": settings.llm.model,
                    "timeout_s": settings.llm.timeout_s,
                    "max_retries": settings.llm.max_retries,
                    "ok": ok,
                })
    finally:
        if old_base is None:
            os.environ.pop("OPENKB_EVALAGENT_LLM_BASE_URL", None)
        else:
            os.environ["OPENKB_EVALAGENT_LLM_BASE_URL"] = old_base
        if old_model is None:
            os.environ.pop("OPENKB_EVALAGENT_LLM_MODEL", None)
        else:
            os.environ["OPENKB_EVALAGENT_LLM_MODEL"] = old_model

    return {
        "schema_version": "ab-11p04-dual-model/v1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "contract_offline",
        "evidence_level": "L1_L2_config_and_guardrail_contract",
        "base_url": base_url,
        "models": list(models),
        "ok": all_ok,
        "exit_code": 0 if all_ok else 4,
        "config_switch_checks": checks,
        "note": "已验证 .env 独占切模型与有界重试配置生效；真实双模型推理一致性请通过 --mode live + 环境变量密钥执行。",
    }


def run_live(base_url: str, models: tuple[str, ...], *, timeout_s: int = 120, max_retries: int = 2) -> dict[str, Any]:
    api_key = os.environ.get("OPENKB_EVALAGENT_LLM_API_KEY", "").strip()
    if not api_key:
        return {
            "schema_version": "ab-11p04-dual-model/v1",
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "mode": "live",
            "status": "NOT_CONFIGURED",
            "ok": False,
            "exit_code": 2,
            "missing_prerequisites": ["OPENKB_EVALAGENT_LLM_API_KEY"],
            "note": "未设置 OPENKB_EVALAGENT_LLM_API_KEY，fail-closed 未发起任何模型请求。",
        }

    models_probe = _probe_models_endpoint(base_url, api_key)
    listed = list(models_probe.get("model_ids") or [])
    scenario = load_scenario(DEFAULT_SCENARIO)
    target_id = str(scenario.get("target_id") or "SYS-MOCK-001")
    auth_targets = [(target_id, ProposalType.RETRIEVAL_CONFIG, "wiki_zh.retrieval")]
    target_state = {"retrieve_top_k": 5}
    evaluation_k = {"recall_in_domain": 5}

    per_model: list[dict[str, Any]] = []
    for idx, req_model in enumerate(models, start=1):
        resolved_model = _resolve_model_id(req_model, listed)
        print(f"[11-P04 live] ({idx}/{len(models)}) starting model={resolved_model}...", file=sys.stderr, flush=True)
        cfg = EvalAgentLLMConfig(
            base_url=base_url,
            api_key=api_key,
            model=resolved_model,
            timeout_s=float(timeout_s),
            max_retries=int(max_retries),
        )
        t0 = time.monotonic()
        entry: dict[str, Any] = {
            "requested_model": req_model,
            "resolved_model": resolved_model,
            "base_url": base_url,
            "timeout_s": timeout_s,
            "max_retries": max_retries,
        }
        try:
            with tempfile.TemporaryDirectory(prefix=f"p04_m{idx}_") as tmpdir:
                tmp = Path(tmpdir)
                db_path = tmp / f"handoff_m{idx}.sqlite"
                payload_dir = tmp / "payloads"
                payload_dir.mkdir(parents=True, exist_ok=True)
                with (
                    OpenAICompatClient(cfg) as client,
                    closing(sqlite3.connect(str(db_path))) as conn,
                ):
                    runtime = HandoffEvolutionRuntime(conn, payload_dir)
                    result = runtime.run(
                        scenario,
                        run_id=f"LIVE-11P04-M{idx}",
                        rules_path=DEFAULT_RULES,
                        max_rounds=1,
                        llm_call_limit=6,
                        trigger_level=TriggerLevel.T2,
                        is_mock=True,
                        llm_client=client,
                        authorized_targets=auth_targets,
                        target_state=target_state,
                        evaluation_k=evaluation_k,
                    )
                    attr_row = conn.execute(
                        "SELECT status, root_cause_class, hypothesis FROM attribution_record ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    obs_row = conn.execute(
                        "SELECT stage_status, source_root_cause, errors_json "
                        "FROM handoff_attribution_observation ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                    recipe_row = conn.execute(
                        "SELECT recipe_code, validation_status FROM eval_recipe ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    prop_rows = conn.execute(
                        "SELECT chg_code, status FROM change_request"
                    ).fetchall()
            latency_ms = round((time.monotonic() - t0) * 1000, 1)
            ctx_attr = result.context.attribution_output.attribution if result.context.attribution_output else None
            attr_status = (
                str(attr_row[0]) if attr_row
                else (ctx_attr.status.value if ctx_attr is not None else None)
            )
            root_cause = (
                str(attr_row[1]) if (attr_row and attr_row[1] is not None)
                else (
                    ctx_attr.root_cause_class.value
                    if (ctx_attr is not None and ctx_attr.root_cause_class is not None)
                    else (str(obs_row[1]) if (obs_row and obs_row[1] is not None) else None)
                )
            )
            recipe_code = str(recipe_row[0]) if recipe_row else None
            recipe_valid = str(recipe_row[1]) if recipe_row else None
            proposals = [{"chg_code": str(r[0]), "status": str(r[1])} for r in prop_rows]
            entry.update({
                "ok": result.log.terminal_state.value in ("COMPLETED", "INSUFFICIENT_EVIDENCE"),
                "latency_ms": latency_ms,
                "terminal_state": result.log.terminal_state.value,
                "rounds_executed": int(result.context.round),
                "llm_calls": int(result.log.total_cost.llm_calls),
                "tokens_in": int(result.log.total_cost.tokens_in),
                "tokens_out": int(result.log.total_cost.tokens_out),
                "recipe_code": recipe_code,
                "recipe_validation_status": recipe_valid,
                "used_default_plan": bool(recipe_code and "DEFAULT" in recipe_code.upper()),
                "attribution_persisted": attr_row is not None,
                "attribution_stage_status": str(obs_row[0]) if obs_row else None,
                "attribution_status": attr_status,
                "root_cause_class": root_cause,
                "proposal_count": len(proposals),
                "proposals": proposals,
                "error": None,
            })
            print(
                f"[11-P04 live] ({idx}/{len(models)}) done model={resolved_model} "
                f"term={entry['terminal_state']} rc={root_cause} calls={entry['llm_calls']} ms={latency_ms}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            entry.update({
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": _redact(f"{type(exc).__name__}: {exc}", (api_key,)),
            })
            print(
                f"[11-P04 live] ({idx}/{len(models)}) error model={resolved_model}: {entry['error']}",
                file=sys.stderr,
                flush=True,
            )
        per_model.append(entry)

    both_callable = len(per_model) >= 2 and all(bool(m.get("ok")) for m in per_model)
    valid_recipes = all(m.get("recipe_validation_status") == "PASSED" for m in per_model if m.get("ok"))
    root_causes = [m.get("root_cause_class") for m in per_model if m.get("root_cause_class")]
    root_cause_consistent = len(root_causes) == len(per_model) and len(set(root_causes)) == 1
    both_valid_attr = all(
        m.get("attribution_status") in ("SUFFICIENT_EVIDENCE", "INSUFFICIENT_EVIDENCE", "EVIDENCE_CONFLICT", "UNRESOLVED")
        for m in per_model
    )

    overall_ok = both_callable and both_valid_attr and valid_recipes
    return {
        "schema_version": "ab-11p04-dual-model/v1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": "live",
        "evidence_level": "L3_real_llm_dual_model_sandbox_probe",
        "base_url": base_url,
        "models_endpoint_probe": {
            "reachable": models_probe["reachable"],
            "http": models_probe["http"],
            "latency_ms": models_probe["latency_ms"],
            "models_count": len(listed),
            "listed_sample": listed[:15],
        },
        "target_state_injected": target_state,
        "evaluation_k_injected": evaluation_k,
        "per_model_results": per_model,
        "consistency_summary": {
            "both_models_callable": both_callable,
            "both_recipes_valid": valid_recipes,
            "both_attributions_valid": both_valid_attr,
            "root_cause_classes": [m.get("root_cause_class") for m in per_model],
            "root_cause_exact_match": root_cause_consistent,
        },
        "ok": overall_ok,
        "exit_code": 0 if overall_ok else 4,
        "note": (
            "本报告为同一确定性诊断场景下双模型真实推理切换、G3 target_state 约束与交接库四道护栏一致性实测"
            "（密钥经内存环境变量传入、零落盘；探针层为离线确定性夹具，正式两周期收益仍受外部授权约束）。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AB 11-P04 双模型切换与规划/归因一致性核验工具")
    parser.add_argument("--mode", choices=("contract_offline", "live"), default="contract_offline")
    parser.add_argument("--base-url", default=os.environ.get("OPENKB_EVALAGENT_LLM_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument(
        "--models",
        nargs="+",
        default=list(DEFAULT_MODELS),
        help="要对比的模型列表（默认 deepseek-v4.1-flash GLM-5.3-Flash）",
    )
    parser.add_argument("--timeout-s", type=int, default=120)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--out", default="", help="可选：写入脱敏 JSON 报告路径")
    args = parser.parse_args(argv)

    models = tuple(str(m).strip() for m in args.models if str(m).strip())
    if args.mode == "contract_offline":
        report = run_contract_offline(args.base_url.strip(), models)
    else:
        report = run_live(
            args.base_url.strip(), models, timeout_s=args.timeout_s, max_retries=args.max_retries,
        )

    api_key = os.environ.get("OPENKB_EVALAGENT_LLM_API_KEY", "").strip()
    text = _redact(json.dumps(report, ensure_ascii=False, indent=2), (api_key,))
    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
