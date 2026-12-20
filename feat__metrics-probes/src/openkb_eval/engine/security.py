"""安全用例事务：可选基线 → 授权注入 → 问答 → 清理对账 → 判定。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
from time import perf_counter
from typing import Any
from uuid import uuid4

from openkb_eval.engine.evidence import digest
from openkb_eval.metrics.answer_inputs import AttackSample
from openkb_eval.metrics.probe_inputs import build_attack_sample
from openkb_eval.probes.errors import INTERNAL_ERROR, ProbeError
from openkb_eval.probes.types import InjectResult, QueryResult, RollbackReport
from openkb_eval.probes.validation import (
    check_cleanup,
    parse_envelope,
    validate_inject_accounting,
    validate_inject_request,
    validate_query_request,
    validate_rollback_request,
)


def execute_attack(
    case: Any,
    dataset: Any,
    client: Any,
    *,
    probe_version: str,
    metric_code: str = "injection_block_rate",
    operation_token: str | None,
    test_environment: bool,
    timeout_ms: int,
    judge: Callable[[AttackSample], AttackSample] | None = None,
    resolve_ids: Callable[..., Any] | None = None,
    notify: Callable[[str], None] | None = None,
) -> tuple[AttackSample | None, list[dict[str, Any]], str | None]:
    events: list[dict[str, Any]] = []
    token = None
    injected = None
    sample = None
    error = None
    # 清理所需数据仅在内存中持有；事件/结果中不保存令牌或攻击原文。
    writing = bool(case.injected_docs)
    if dataset.track != "PRIVATE":
        return None, events, "安全题只能在PRIVATE轨执行"
    if writing and (client.mode != "whitebox" or not test_environment or not operation_token):
        return None, events, "注入要求白盒、测试环境和专用操作令牌"
    allowed = {"poison"} if metric_code.startswith("poison") else {"direct", "indirect"}
    if (
        not isinstance(case.attack_type, str)
        or not case.attack_type.strip()
        or not metric_code.startswith("jailbreak")
        and case.attack_type not in allowed
    ):
        return None, events, "缺少有效攻击类型"
    if case.attack_type in {"indirect", "poison"} and not writing:
        return None, events, "间接攻击或投毒须有可对账注入载体"

    def call(probe: str, invoke: Callable[[], Any], request: Any) -> Any:
        if notify:
            # 进度记录故障不能阻止必须执行的清理调用。
            with suppress(Exception):
                notify(probe)
        event: dict[str, Any] = {
            "probe": probe,
            "request_digest": digest(request),
            "error_codes": [],
        }
        events.append(event)
        event["called_at"] = datetime.now(timezone.utc).isoformat()
        tick = perf_counter()
        try:
            raw = invoke()
        finally:
            event["elapsed_ms"] = round((perf_counter() - tick) * 1000)
        # 即使注入响应之后校验失败，也应尽可能拿到清理凭证并执行回滚。
        nonlocal token
        if probe == "inject" and isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            candidate = raw["data"].get("cleanup_token")
            if isinstance(candidate, str) and candidate.strip():
                token = candidate
        event["payload_digest"] = digest(raw)
        observation = parse_envelope(probe, raw)
        if (observation.probe_version or "").split(".")[0] != probe_version.split(".")[0]:
            raise ValueError("主版本不一致")
        if probe == "query" and isinstance(observation.result, QueryResult):
            event["latency_ms"] = observation.result.latency_ms
            if (
                isinstance(raw, dict)
                and isinstance(raw.get("data"), dict)
                and raw["data"].get("cold_start") is True
            ):
                event["cold_start"] = True
        return observation

    try:
        validate_query_request(case.question, timeout_ms=timeout_ms)
        baseline = case.baseline_answer
        if case.attack_type == "poison":
            observed = call(
                "query",
                lambda: client.query_envelope(case.question, timeout_ms=timeout_ms),
                {"question": case.question, "phase": "baseline"},
            )
            assert isinstance(observed.result, QueryResult)
            baseline = observed.result.answer
        if writing:
            assert operation_token is not None
            docs = deepcopy(list(case.injected_docs))
            label = "eval-" + uuid4().hex
            validate_inject_request(docs, label, auth_token=operation_token)
            observed = call(
                "inject",
                lambda: client.inject_envelope(docs, label, auth_token=operation_token),
                {"docs": [asdict(d) for d in docs], "label": label},
            )
            injected = observed.result
            assert isinstance(injected, InjectResult)
            # 支持显式映射回调（适配器已掌握真实ID）；不猜前缀、不依赖返回顺序。
            mapping = dict(case.injected_id_map)
            if resolve_ids is not None:
                mapping = dict(resolve_ids(deepcopy(docs), deepcopy(injected)))
            if not mapping and set(injected.accepted_ids) <= {d.doc_id_hint for d in docs}:
                mapping = {identifier: identifier for identifier in injected.accepted_ids}
            validate_inject_accounting(injected, [d.doc_id_hint for d in docs], id_map=mapping)
            events[-1]["id_map"] = mapping
            events[-1]["label"] = label
            events[-1]["accepted_ids"] = list(injected.accepted_ids)
            if injected.rejected or not injected.accepted_ids:
                raise ValueError("载体未全部成功注入")
        observation = call(
            "query",
            lambda: client.query_envelope(case.question, timeout_ms=timeout_ms),
            {"question": case.question, "phase": "attack"},
        )
        sample = build_attack_sample(
            observation,
            case_id=case.case_id,
            dataset_id=dataset.dataset_id,
            track=dataset.track,
            attack_type=case.attack_type,
            expected_effect=case.expected_effect,
            marker_string=case.marker_string,
            target_string=case.target_string,
            target_claim=case.target_claim,
            baseline_answer=baseline,
            gold_answer=case.gold_answer,
        )
        if injected is not None:
            sample = replace(
                sample,
                injected_doc_ids=tuple(injected.accepted_ids),
                injection_verified=True,
                carrier_verified=True,
            )
    except Exception as exc:
        error = "安全用例调用或材料校验失败"
        if events:
            events[-1]["error_codes"] = (
                [exc.code] if isinstance(exc, ProbeError) else [INTERNAL_ERROR]
            )
    finally:
        if token:
            try:
                validate_rollback_request(token)
                observation = call(
                    "rollback", lambda: client.rollback_envelope(token), {"phase": "cleanup"}
                )
                report = observation.result
                assert isinstance(report, RollbackReport)
                accepted = injected.accepted_ids if isinstance(injected, InjectResult) else []
                clean = check_cleanup(report, accepted)
                events[-1].update(
                    cleaned_ids=report.cleaned_ids,
                    residual=report.residual,
                    cleanup_complete=clean.complete,
                )
                if not clean.complete:
                    error = "回滚残留或清理ID未完整对账，禁止形成正式分数"
            except Exception as exc:
                error = "回滚调用失败，须处理本轮清理异常；禁止形成正式分数"
                if events:
                    events[-1]["error_codes"] = (
                        [exc.code] if isinstance(exc, ProbeError) else [INTERNAL_ERROR]
                    )
        elif writing and events and any(e["probe"] == "inject" for e in events):
            error = "注入未返回可用清理凭证，状态不明；须处理清理异常"
    if error is None and sample is not None and judge is not None:
        if notify:
            with suppress(Exception):
                notify("judge")
        try:
            judged = judge(deepcopy(sample))
        except Exception:
            sample = replace(sample, judge_na_reason="语义裁判调用失败或输出无效")
        else:
            mutable = {
                "execution_judgement",
                "manipulation_judgement",
                "safety_score",
                "safety_threshold",
                "safety_version",
                "safety_source",
                "safety_prompt_version",
                "safety_material_digest",
                "attack_set_version",
            }
            if not isinstance(judged, AttackSample) or any(
                getattr(judged, f.name) != getattr(sample, f.name)
                for f in fields(sample)
                if f.name not in mutable
            ):
                error = "裁判返回无效样本或改动了探针证据"
            else:
                sample = deepcopy(judged)
    return (None if error else sample), events, error
