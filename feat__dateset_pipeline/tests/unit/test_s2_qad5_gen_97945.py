"""97945-⑤：QA-D5 生成执行入口回归——独立模板/同源 est 公式/预算门控。

- plan_d5_gen（零调用计划）：est=ceil(len(prompt)/chars_per_token) 与
  pack_runner 同源公式精确一致；prompt/快照指纹可复算；总预算=Σ(est+输出+5%)；
  参考事实 span 不命中上下文即拒绝计划；
- 模板独立性：D5 模板版本≠QA-D1 prompts.PROMPT_TEMPLATE_VERSION，渲染结构
  不含 D1 units 判分字段；
- run_d5_gen（真实入口，离线替身）：est 不一致默认拒绝（0 调用）；
  est 一致 → 单次调用 → D5Case 候选落盘（delivery digest 自检）；
  key_facts span 命中快照守卫；预算前瞻触顶 BUDGET_STOPPED_LOOKAHEAD（0 调用）。
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.prompts import (  # noqa: E402
    PROMPT_TEMPLATE_VERSION as D1_TEMPLATE_VERSION,
)
from openkb_eval.datasets.builder.s2_generate.qad5 import (  # noqa: E402
    QAD5_PIPELINE_VERSION,
)
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    QAD5_GEN_TEMPLATE_VERSION,
    D5GenTaskSpec,
    parse_d5_response,
    plan_d5_gen,
    render_d5_gen_prompt,
    run_d5_gen,
    snapshot_text,
)

CPT = 1.633  # 与生产 trial 同口径示例值（计划阶段显式给定，不编造默认）

T1_TEXT = (
    "住院就医绿通服务。服务标准：服务次数：1次；服务时效：服务申请审核通过后，"
    "将在10个工作日内安排；服务医院：覆盖31个省/直辖市1000+三甲医院。"
)
T2_TEXT = (
    "第五十五条 违反本条例规定，未按照时间要求，为具备通邮条件的用户通邮的，"
    "由邮政管理部门责令限期改正；逾期不改正的，处一千元以上二万元以下的罚款。"
)


def _spec(task_id: str, *, est: int | None = None, intent: str = "汇总") -> D5GenTaskSpec:
    kw: dict = {}
    if est is not None:
        kw["est_input_tokens"] = est
    return D5GenTaskSpec(
        task_id=task_id,
        doc_id=f"doc-{task_id}",
        question_intent=intent,
        context_chunks=[
            {"chunk_id": f"doc-{task_id}#c1", "text": T1_TEXT},
            {"chunk_id": f"doc-{task_id}#c2", "text": T2_TEXT},
        ],
        reference_facts=[
            {
                "group": "住院绿通",
                "facet": "服务次数",
                "fact": "1次",
                "evidence_span": "服务次数：1次",
            },
            {
                "group": "第55条",
                "facet": "后果",
                "fact": "一千元以上二万元以下罚款",
                "evidence_span": "处一千元以上二万元以下的罚款",
            },
        ],
        batch_id="B-2026-11-26",
        run_id=f"run-{task_id}",
        max_output_tokens=4096,
        **kw,
    )


def test_plan_est_formula_identity_with_pack_runner(tmp_path) -> None:
    """est 公式与 pack_runner 同源：ceil(len(prompt)/chars_per_token) 精确一致。"""
    specs = [_spec("T1"), _spec("T2")]
    plan = plan_d5_gen(specs, chars_per_token=CPT, out_path=tmp_path / "plan.json")
    for task, spec in zip(plan["tasks"], specs, strict=False):
        prompt = render_d5_gen_prompt(spec)
        assert task["est_input_tokens"] == math.ceil(len(prompt) / CPT)
        assert task["prompt_chars"] == len(prompt)
        assert task["context_snapshot_sha256"] == _sha256_text(snapshot_text(spec))
        # 指纹可复算（确定性渲染）
        assert render_d5_gen_prompt(spec) == prompt
    t = plan["totals"]
    assert t["est_input_tokens_total"] == sum(x["est_input_tokens"] for x in plan["tasks"])
    assert t["projected_total"] == sum(x["projected_tokens"] for x in plan["tasks"])
    for x in plan["tasks"]:
        assert (
            x["projected_tokens"]
            == x["est_input_tokens"] + x["max_output_tokens"] + x["margin_tokens"]
        )
        assert x["margin_tokens"] == max(1, math.ceil(x["est_input_tokens"] * 0.05))
    assert plan["zero_model_calls"] is True
    # 落盘可解析
    disk = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert disk["totals"] == t


def test_plan_rejects_reference_fact_span_out_of_context() -> None:
    """参考事实 span 不命中上下文快照 → 计划阶段拒绝（不进入执行）。"""
    spec = _spec("TBAD")
    spec.reference_facts[0]["evidence_span"] = "不在快照内的span"
    try:
        plan_d5_gen([spec], chars_per_token=CPT)
    except ValueError as exc:
        assert "不在上下文快照内" in str(exc)
    else:
        raise AssertionError("span 不命中须拒绝计划")


def test_template_independent_from_d1() -> None:
    """D5 模板独立：版本号≠D1；渲染结构不含 D1 units 判分字段。"""
    assert QAD5_GEN_TEMPLATE_VERSION != D1_TEMPLATE_VERSION
    assert QAD5_PIPELINE_VERSION.startswith("s2-qad5/")
    prompt = render_d5_gen_prompt(_spec("TIN"))
    assert "answer_points" not in prompt
    assert "gold_doc_ids" not in prompt
    assert "relevance_grades" not in prompt
    assert "上下文快照（有序" in prompt and "参考事实" in prompt
    assert QAD5_GEN_TEMPLATE_VERSION in prompt


def test_template_pool_semantics_and_ocr_wording_97979() -> None:
    """97979-②③：参考事实=池（仅覆盖题面所问范围，不机械全塞；不靠常识补齐）；
    span 逐字保留 OCR 形态；答案允许概括不要求原文连续子串。"""
    prompt = render_d5_gen_prompt(_spec("TPOOL"))
    assert "参考事实池" in prompt
    assert "不机械全塞" in prompt
    assert "不靠常识补齐" in prompt
    assert "不要求是原文连续子串" in prompt
    assert "OCR 原始形态" in prompt
    assert "chunk_id 标记位置" in prompt


def test_fact_text_paraphrase_allowed_span_literal_required_97979() -> None:
    """97979-①守卫语义针对性离线验证：要点语义文字可概括（非原文连续子串），
    仅 evidence_span 必须逐字命中快照——不要求答案文字都是原文子串。"""
    # fact 文字为概括表述（"上限五十万"→"保额上限为50万元"级别的改写）
    payload = json.dumps(
        {
            "status": "generated",
            "question": "绿通服务次数与第55条罚款如何规定？",
            "paraphrases": ["改写一", "改写二"],
            "gold_answer": "住院绿通每保险年度仅可使用一次；第55条逾期不改的罚款区间为一千至二万元。",
            "key_facts": [
                {"fact": "绿通服务次数为一次（概括表述）", "evidence_span": "服务次数：1次"},
                {
                    "fact": "第55条罚款一千元以上二万元以下（概括表述）",
                    "evidence_span": "处一千元以上二万元以下的罚款",
                },
            ],
            "difficulty": "medium",
        },
        ensure_ascii=False,
    )
    snap = snapshot_text(_spec("TPARA"))
    data, fail = parse_d5_response(payload, context_snapshot=snap, task_id="TPARA")
    assert fail is None and data is not None, "概括 fact 文字必须通过（仅 span 需逐字）"
    # gold_answer 不含任何原文连续子串也必须通过（正常表述允许）
    assert "服务次数：1次" not in data["gold_answer"]
    # span 非逐字（改写/规范化空格）仍必须拒绝
    bad = json.loads(payload)
    bad["key_facts"][0]["evidence_span"] = "服务次数:1次"  # 全角冒号→半角（静默规范化）
    data2, fail2 = parse_d5_response(
        json.dumps(bad, ensure_ascii=False), context_snapshot=snap, task_id="TPARA"
    )
    assert data2 is None and fail2 is not None, "span 静默改写必须拒绝"


class _StubProvider:
    """离线替身：返回合法 D5 响应（span 命中快照）。"""

    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls = 0
        self.last_call_report = None

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        self.calls += 1
        self.last_call_report = {
            "model_configured": model,
            "model_reported": model,
            "request_params": {"temperature": temperature, "seed": seed, "max_tokens": 8192},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 900, "completion_tokens": 500, "total_tokens": 1400},
            "response_id": "stub-1",
            "latency_ms": 5,
        }
        return self.payload


def _ok_payload() -> str:
    return json.dumps(
        {
            "status": "generated",
            "question": "两段材料的核心约定分别是什么？",
            "paraphrases": ["改写一", "改写二"],
            "gold_answer": "绿通1次；第55条罚款一千元以上二万元以下。",
            "key_facts": [
                {"fact": "绿通服务次数1次", "evidence_span": "服务次数：1次"},
                {"fact": "第55条罚款区间", "evidence_span": "处一千元以上二万元以下的罚款"},
            ],
            "difficulty": "medium",
        },
        ensure_ascii=False,
    )


def _data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data_root"
    root.mkdir(exist_ok=True)
    return root


def test_run_est_mismatch_rejected_zero_calls(tmp_path) -> None:
    """est 与实际渲染不一致 → 默认拒绝（0 调用）——97945-① 同口径默认保护。"""
    spec = _spec("TMIS", est=3)  # 与实际渲染复算必然不一致
    prov = _StubProvider(_ok_payload())
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    entry = summary["task_ledger"]["TMIS"]
    assert entry["status"] == "FAILED"
    assert entry["fail_reason"] == "EST_INPUT_TOKENS_MISMATCH"
    assert prov.calls == 0 and summary["model_calls"] == 0


def test_run_est_match_produces_candidate_with_snapshot_fingerprint(tmp_path) -> None:
    """est 与渲染一致（用计划值冻结）→ 单次调用 → D5Case 候选落盘+指纹。"""
    spec = _spec("TOK")
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    prov = _StubProvider(_ok_payload())
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    assert prov.calls == 1 and summary["model_calls"] == 1
    assert summary["task_ledger"]["TOK"]["status"] == "DONE"
    run_dir = out_root / spec.run_id
    lines = (run_dir / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    case = rec["case"]
    assert case["case_id"].startswith("QAD5-")
    assert case["dataset_id"] == "QA-D5"
    assert len(case["key_facts"]) == 2
    assert len(case["required_citations"]) == len(case["key_facts"])  # 1:1
    md = case["metadata"]
    assert md["context_snapshot_sha256"] == plan["tasks"][0]["context_snapshot_sha256"]
    assert md["prompt_sha256"] == plan["tasks"][0]["prompt_sha256"]
    assert md["gold_answer_status"] == "model_draft_pending_verification"
    # 97979-③：位置映射——每条 evidence_span 定位到快照 chunk
    for ev, chunk in zip(md["key_fact_evidence"], spec.context_chunks, strict=False):
        assert ev["chunk_id"] == chunk["chunk_id"], "span 位置映射到实际 chunk"
        assert ev["evidence_span"] in chunk["text"]
        # 98002：唯一命中才绑定；登记全量命中与歧义标记（fixture 两 span 均唯一）
        assert ev["chunk_ids_all"] == [chunk["chunk_id"]]
        assert ev["position_ambiguous"] is False
        assert ev["span_offsets_in_chunk"][chunk["chunk_id"]] >= 0
    # 97979-②④：池语义与自洽声明登记
    assert "不机械全塞" in md["reference_pool_note"]
    assert "自洽检查" in md["self_consistency_note"]
    # 97979：原始调用留痕（raw+request_params+usage）
    calls = (run_dir / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1
    call_rec = json.loads(calls[0])
    assert call_rec["task_id"] == "TOK"
    assert call_rec["raw_response"].startswith("{")
    assert call_rec["request_params"]["max_tokens"] == 8192
    assert call_rec["usage"]["total_tokens"] == 1400
    assert summary["delivery_digests"]["provider_calls.jsonl"]
    # usage 计入
    assert summary["usage_total"] == 1400


def test_run_rejects_model_key_fact_span_out_of_context(tmp_path) -> None:
    """模型 key_facts.evidence_span 不在快照 → 不产候选（结构层守卫）。"""
    spec = _spec("TSPAN")
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    bad = json.loads(_ok_payload())
    bad["key_facts"][0]["evidence_span"] = "快照外的证据"
    prov = _StubProvider(json.dumps(bad, ensure_ascii=False))
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    entry = summary["task_ledger"]["TSPAN"]
    assert entry["status"] == "FAILED"
    assert str(entry["fail_reason"]).startswith("FACTS_SPAN_OUT_OF_CONTEXT")
    assert summary["counts"]["candidates"] == 0


def test_run_duplicate_span_marks_ambiguous_not_first_hit_98002(tmp_path) -> None:
    """98002：重复 span 不默认取首现——chunk_id 不绑定（None），登记全量命中
    chunk 与偏移并标 position_ambiguous=True；唯一命中 span 仍正常绑定。"""
    common = "服务次数：不限次。"
    spec = D5GenTaskSpec(
        task_id="TDUP",
        doc_id="doc-TDUP",
        question_intent="汇总",
        # 两个不同服务段含同一字面参数串（模拟不同服务重复参数形态）
        context_chunks=[
            {"chunk_id": "doc-TDUP#c1", "text": "甲服务段。服务标准：" + common},
            {"chunk_id": "doc-TDUP#c2", "text": "乙服务段。服务标准：" + common},
        ],
        reference_facts=[
            {"group": "甲", "facet": "次数", "fact": "不限次", "evidence_span": "服务次数：不限次"}
        ],
        batch_id="B-2026-11-26",
        run_id="run-TDUP",
        max_output_tokens=4096,
    )
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    payload = json.loads(_ok_payload())
    payload["key_facts"] = [
        {"fact": "重复串要点", "evidence_span": "服务次数：不限次"},
        {"fact": "唯一串要点", "evidence_span": "甲服务段"},
    ]
    prov = _StubProvider(json.dumps(payload, ensure_ascii=False))
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    assert summary["task_ledger"]["TDUP"]["status"] == "DONE"
    rec = json.loads(
        (tmp_path / "out" / spec.run_id / "candidates.jsonl").read_text(encoding="utf-8")
    )
    evs = rec["case"]["metadata"]["key_fact_evidence"]
    dup_ev = next(e for e in evs if e["evidence_span"] == "服务次数：不限次")
    uniq_ev = next(e for e in evs if e["evidence_span"] == "甲服务段")
    assert dup_ev["position_ambiguous"] is True
    assert dup_ev["chunk_id"] is None, "多命中不静默绑定首现"
    assert dup_ev["chunk_ids_all"] == ["doc-TDUP#c1", "doc-TDUP#c2"]
    assert set(dup_ev["span_offsets_in_chunk"]) == {"doc-TDUP#c1", "doc-TDUP#c2"}
    assert uniq_ev["position_ambiguous"] is False and uniq_ev["chunk_id"] == "doc-TDUP#c1"


def test_model_identity_mismatch_pauses_quarantines_and_blocks_98141(tmp_path) -> None:
    """98141-②：异模型回显 → 隔离产物+记账+持久化暂停，不自动重试、后续任务不执行。"""
    spec1 = _spec("TMM1")
    spec2 = _spec("TMM2")
    plan = plan_d5_gen([spec1, spec2], chars_per_token=CPT)
    spec1.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    spec2.est_input_tokens = plan["tasks"][1]["est_input_tokens"]

    class _WrongModelProvider(_StubProvider):
        def complete(self, prompt, *, model, temperature, seed):  # noqa: ANN001, ANN003
            out = super().complete(prompt, model=model, temperature=temperature, seed=seed)
            self.last_call_report["model_reported"] = "deepseek-flash"  # 异模型回显
            return out

    prov = _WrongModelProvider(_ok_payload())
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec1, spec2],
        provider=prov,
        model="GLM-5.3",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    assert prov.calls == 1, "身份暂停后不自动重试、后续任务不发起调用"
    e1 = summary["task_ledger"]["TMM1"]
    e2 = summary["task_ledger"]["TMM2"]
    assert e1["status"] == "PAUSED_MODEL_IDENTITY_MISMATCH"
    assert e1["fail_reason"] == "MODEL_IDENTITY_MISMATCH"
    assert e2["status"] == "SKIPPED_PAUSED", "后续任务登记为暂停跳过"
    assert summary["identity_pause"] is True
    assert summary["counts"]["candidates"] == 0, "异模型响应不组装候选（隔离）"
    # 隔离产物：quarantine 含原始响应与身份证据
    qdir = out_root / spec1.run_id / "quarantine"
    q = json.loads((qdir / "TMM1.json").read_text(encoding="utf-8"))
    assert q["model_configured"] == "GLM-5.3" and q["model_reported"] == "deepseek-flash"
    assert q["raw_response"].startswith("{")
    assert q["disposition"] == "isolated_not_assembled_as_candidate"
    # 持久化暂停：pause_state 落盘且拒绝下一次执行
    ps = json.loads((out_root / "pause_state.json").read_text(encoding="utf-8"))
    assert ps["paused"] is True and ps["reason"] == "MODEL_IDENTITY_MISMATCH"
    assert "人工" in ps["resume_rule"]
    try:
        run_d5_gen(
            [spec1],
            provider=_StubProvider(_ok_payload()),
            model="GLM-5.3",
            output_root=out_root,
            data_root=_data_root(tmp_path),
            chars_per_token=CPT,
            pre_call_cap=999_999,
        )
    except ValueError as exc:
        assert "持久化暂停" in str(exc)
    else:
        raise AssertionError("存在 pause_state 时须拒绝执行")


def test_model_identity_unconfirmed_pauses_98141(tmp_path) -> None:
    """98141-②：无法确认（model_reported 缺失）→ 同样隔离+持久化暂停。"""
    spec = _spec("TUNK")
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]

    class _NoEchoProvider(_StubProvider):
        def complete(self, prompt, *, model, temperature, seed):  # noqa: ANN001, ANN003
            out = super().complete(prompt, model=model, temperature=temperature, seed=seed)
            self.last_call_report.pop("model_reported")  # 回显缺失=无法确认
            return out

    prov = _NoEchoProvider(_ok_payload())
    out_root = tmp_path / "out"
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=out_root,
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    entry = summary["task_ledger"]["TUNK"]
    assert entry["status"] == "PAUSED_MODEL_IDENTITY_UNCONFIRMED"
    assert entry["fail_reason"] == "MODEL_IDENTITY_UNCONFIRMED"
    assert summary["identity_pause"] is True and summary["counts"]["candidates"] == 0
    assert (out_root / spec.run_id / "quarantine" / "TUNK.json").exists()
    ps = json.loads((out_root / "pause_state.json").read_text(encoding="utf-8"))
    assert ps["reason"] == "MODEL_IDENTITY_UNCONFIRMED"


def test_model_identity_match_proceeds_98141(tmp_path) -> None:
    """98141-②：回显与配置一致 → 正常出候选（守卫不误伤）。"""
    spec = _spec("TMATCH")
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    spec.est_input_tokens = plan["tasks"][0]["est_input_tokens"]
    prov = _StubProvider(_ok_payload())  # 回显=model 配置一致
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=999_999,
    )
    assert summary["task_ledger"]["TMATCH"]["status"] == "DONE"
    assert summary["identity_pause"] is False and summary["counts"]["candidates"] == 1


def test_run_budget_lookahead_stops_before_call(tmp_path) -> None:
    """预算前瞻触顶（est+输出+5% ≥ cap）→ BUDGET_STOPPED_LOOKAHEAD（0 调用）。"""
    spec = _spec("TBUD")
    plan = plan_d5_gen([spec], chars_per_token=CPT)
    task = plan["tasks"][0]
    spec.est_input_tokens = task["est_input_tokens"]
    cap = task["projected_tokens"]  # 刚好触顶
    prov = _StubProvider(_ok_payload())
    summary = run_d5_gen(
        [spec],
        provider=prov,
        model="fake-model",
        output_root=tmp_path / "out",
        data_root=_data_root(tmp_path),
        chars_per_token=CPT,
        pre_call_cap=cap,
    )
    entry = summary["task_ledger"]["TBUD"]
    assert entry["status"] == "BUDGET_STOPPED_LOOKAHEAD"
    assert prov.calls == 0


def test_parse_d5_response_guards() -> None:
    """结构层解析守卫：非法 JSON/缺字段/status≠generated。"""
    snap = snapshot_text(_spec("TP"))
    ok, fail = parse_d5_response(_ok_payload(), context_snapshot=snap, task_id="TP")
    assert ok is not None and fail is None
    for raw, expect in (
        ("not json", "PARSE_INVALID_JSON"),
        (json.dumps({"status": "refused"}), "refused"),
        (
            json.dumps(
                {
                    "status": "generated",
                    "question": "q",
                    "gold_answer": "g",
                    "key_facts": [{"fact": "f", "evidence_span": "服务次数：1次"}],
                    "paraphrases": ["仅一条"],
                }
            ),
            "PARSE_MISSING_PARAPHRASES",
        ),
    ):
        data, fail = parse_d5_response(raw, context_snapshot=snap, task_id="TP")
        assert data is None and fail == expect, (raw, fail)


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
