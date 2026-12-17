# -*- coding: utf-8 -*-
"""105518：核正执行预算与授权条件（零模型调用；题目和证据沿用 105506 版）。

1) 上限改 12 次请求、每题一次、零自动补试；程序失败按实际原因留痕并暂停
   整批等放行；S3 修订重生成另行授权（不在本闸门）。
2) 生产入口 build_qad3_gen_prompt 逐题重渲染（doc 全文）：登记完整 prompt
   SHA-256、prompt_chars、发送参数（model/temperature/seed）与预算表
   （est=ceil(chars/cpt)；cpt/context_window/request_max/margin 来自生产
   profile 六变量——当前环境缺失，敏感性三档给出，配置后 gate 自动出
   余量；99813 实测为节选输入 est≈1.8k/题，历史 19,308 仅参考）。
3) 离线发送替身验证三拦截：冻结清单外 / 同题重复 / 第 13 次请求；并验证
   暂停-放行与身份守卫（model_reported ≠ 请求 model → 留痕+暂停）。
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    QAD3_EXEC_GATE_VERSION,
    REQUIRED_BUDGET_ENVS,
    BatchExecGate,
    GateBlockedError,
    GateBlockedReason,
    estimate_tokens_for_chars,
    render_exec_plan,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    canonical_json_digest,
    verify_zip_sha256sums,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
SRC_ZIP = ROOT / "d3_final_12_105506.zip"
OUT_ZIP = ROOT / "d3_exec_105518.zip"

BATCH_CALLS_CAP = 12
SEND_PARAMS = {"model": "glm-5.3", "temperature": 0.0, "seed": 20261110}
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")
SENSITIVITY_CPTS = (2.0, 2.5, 2.9)   # 敏感性三档（中文常见口径；授权配置后以 profile 为准）


def load_docs() -> dict[str, str]:
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for line in cf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                docs.setdefault(r["doc_id"], "")
                docs[r["doc_id"]] += r.get("text") or ""
    return docs


def load_specs() -> list[dict]:
    """原始规格（含 hop1/hop2/bridge_anchor，digest 复算必需；题目和证据沿用本版）。"""
    specs: list[dict] = []
    with zipfile.ZipFile(ROOT / "d3_rescan_105341_specs.zip") as zf:
        specs.extend(json.loads(zf.read("d3_rescan_105341_specs.json"))["frozen_tasks"])
    with zipfile.ZipFile(ROOT / "d3_105439_specs8.zip") as zf:
        specs.extend(json.loads(zf.read("d3_105439_specs8.json"))["tasks"])
    with zipfile.ZipFile(ROOT / "d3_batch_105446_specs.zip") as zf:
        specs.extend(json.loads(zf.read("new_specs_105446.json"))["tasks"])
    assert len(specs) == 12, len(specs)
    return specs


def main() -> None:
    with zipfile.ZipFile(SRC_ZIP) as zf:
        v1 = json.loads(zf.read("final_freeze_12_105506.json"))
    v1_tasks = v1["final_freeze_list"]
    specs = load_specs()  # 原始规格（hop1/hop2/bridge_anchor 原文，digest 复算必需）
    assert len(specs) == 12 and [s["task_id"] for s in specs] == \
        [t["task_id"] for t in v1_tasks]

    docs = load_docs()
    budget_config, missing_envs, allow_no = load_budget_config()

    def seed_id_of(task_id: str) -> str:
        return f"D3-105506-{task_id}"

    # —— 生产入口逐题重渲染（题目/证据沿用本版；canonical digest 复算对齐） ——
    entries, meta = render_exec_plan(
        specs, docs, seed_id_of=seed_id_of, send_params=SEND_PARAMS,
        budget_config=budget_config,
        digest_fields=DIGEST_FIELDS,
        digest_of=lambda s: canonical_json_digest(s, DIGEST_FIELDS))
    # digest 对齐断言：渲染计划 digest == 105506 清单登记 digest（题目和证据未改）
    for e, t in zip(entries, v1_tasks):
        assert e.canonical_digest == t["canonical_digest"]["digest"], e.task_id

    total_chars = sum(e.prompt_chars for e in entries)
    sensitivity = {f"chars_per_token={c}": {
        "per_task_est": [estimate_tokens_for_chars(e.prompt_chars, c) for e in entries],
        "batch_input_est": sum(estimate_tokens_for_chars(e.prompt_chars, c)
                               for e in entries),
    } for c in SENSITIVITY_CPTS}

    exec_manifest = {
        "demand": 105518, "version": QAD3_EXEC_GATE_VERSION,
        "basis": "d3_final_12_105506.zip v1 清单；题目与证据零改动"
                 "（canonical digest 逐题复算一致）；零模型调用",
        "tasks": [{**{k: v for k, v in asdict_public(e).items()
                      if k != "spec_digest_fields"},
                   "spec_digest_fields": list(DIGEST_FIELDS),
                   "question": s["question"], "chain_id": s["chain_id"],
                   "gates_v1": t["gates"], "estimate_v1": t["estimate"]}
                  for e, s, t in zip(entries, specs, v1_tasks)],
        "budget": {
            "render_meta": meta,
            "prompt_chars_total": total_chars,
            "sensitivity": sensitivity,
            "output_cap": {"configured": budget_config.request_max_tokens
                           if budget_config else None,
                           "observed_99813_completion_range": "399-539 tokens"
                           "（节选输入下的实测；全文输入输出规模将更大）",
                           "rule": "输出上限 = 生产 profile OPENKB_S2_LLM_"
                                   "REQUEST_MAX_TOKENS（未配置→待授权配置）"},
            "headroom": "context_window − (est + request_max + margin×est)"
                        "——配置六变量后 gate 自动逐题给出（当前环境缺失）",
            "batch_hard_cap": {
                "requests": BATCH_CALLS_CAP, "calls_per_task": 1,
                "auto_retry": 0,
                "token_cap_formula": "Σest + 12×request_max_tokens + Σmargin"
                                     "（profile 配置后即得数值上限）"},
            "history_reference": "105506 的 19,308 tokens 基于 99813 节选输入"
                                 "（est≈1.8k/题）；本轮全文渲染仅作参考基准，"
                                 "不作为授权上限",
        },
        "authorization_conditions": [
            "生产 profile 配置六预算变量（值不落交付件）：" + "、".join(REQUIRED_BUDGET_ENVS),
            f"白名单 = 本清单 12 题（task_id+canonical digest+prompt SHA-256 三重锚定）",
            f"整批 {BATCH_CALLS_CAP} 次请求封顶、每题恰好 1 次、零自动补试",
            "程序失败按 run_qad3_generation 实际 outcome 留痕并暂停整批，"
            "等用户明确放行（release token）后才继续",
            "S3 修订重生成不在本闸门内，另行授权",
            "身份守卫沿用：model_reported ≠ glm-5.3 即失败留痕不组装并暂停",
        ],
        "paused_until": "等用户授权后按 105518 放行执行",
    }
    if missing_envs:
        exec_manifest["budget"]["missing_envs_now"] = missing_envs

    # —— 离线发送替身：三拦截 + 暂停放行 + 身份守卫 ——
    ver = {"version": QAD3_EXEC_GATE_VERSION, "provider": "ShadowProvider（离线替身，零请求）"}

    g = BatchExecGate(entries, batch_calls_cap=BATCH_CALLS_CAP)
    for e in entries:  # 正常路径：12 题各 1 次
        g.record_send(e.task_id, SEND_PARAMS, outcome="accepted",
                      model_reported="glm-5.3")
    ver["normal_run"] = g.summary()

    def blocked_case(name, gate_obj, task_id):
        try:
            gate_obj.authorize(task_id)
            return {"case": name, "blocked": False}
        except GateBlockedError as exc:
            return {"case": name, "blocked": True, "reason": exc.reason.value,
                    "detail": str(exc)}

    g2 = BatchExecGate(entries, batch_calls_cap=BATCH_CALLS_CAP)
    for e in entries:
        g2.record_send(e.task_id, SEND_PARAMS, outcome="accepted",
                       model_reported="glm-5.3")
    ver["blocks"] = [
        blocked_case("冻结清单外请求", g2, "X99"),
        blocked_case("第 13 次请求（重发 N1）", g2, "N1"),
        blocked_case("第 13 次请求（他题）", g2, "N7"),
    ]
    g3 = BatchExecGate(entries, batch_calls_cap=BATCH_CALLS_CAP)
    for e in entries[:3]:
        g3.record_send(e.task_id, SEND_PARAMS, outcome="accepted",
                       model_reported="glm-5.3")
    ver["duplicate_block"] = blocked_case("同题重复发送（批内）", g3, "N1")
    g3.fail("N4", "parse_failed_syntax")
    ver["pause_on_program_failure"] = {
        "paused": g3.paused, "reason": g3.paused_reason,
        "authorize_while_paused": blocked_case("暂停期请求", g3, "N5"),
        "wrong_release_rejected": not g3.release("deadbeef"),
        "released_with_token": g3.release(g3.release_token),
        "after_release": blocked_case("放行后已发题重发仍拦", g3, "N1"),
    }
    g4 = BatchExecGate(entries, batch_calls_cap=BATCH_CALLS_CAP)
    rec = g4.record_send("N1", SEND_PARAMS, outcome="identity_mismatch",
                         model_reported="wrong-model")
    ver["identity_guard"] = {"identity_ok": rec.identity_ok,
                             "model_reported": rec.model_reported,
                             "paused": g4.paused, "paused_reason": g4.paused_reason}

    # 断言三拦截硬要求
    assert all(b["blocked"] and b["reason"] == "not_in_freeze_list"
               for b in [ver["blocks"][0]])
    assert ver["blocks"][1]["reason"] == "batch_cap_reached"
    assert ver["blocks"][2]["reason"] == "batch_cap_reached"
    assert ver["duplicate_block"]["reason"] == "duplicate_send"
    assert ver["pause_on_program_failure"]["authorize_while_paused"]["reason"] == "batch_paused"
    assert ver["pause_on_program_failure"]["released_with_token"] is True
    assert ver["identity_guard"]["identity_ok"] is False and g4.paused

    # —— 交付包 ——
    members = {"final_freeze_12_105518.json": json.dumps(exec_manifest,
                                                         ensure_ascii=False, indent=1),
               "gate_verification_105518.json": json.dumps(ver, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []

    print(f"渲染登记: 12 题 prompt SHA-256 全登记（canonical digest 与 105506 逐题一致）")
    print(f"prompt_chars 合计 {total_chars:,}（全文渲染；99813 为节选输入）")
    for k, v in sensitivity.items():
        print(f"  {k}: 批输入估算 {v['batch_input_est']:,} tokens")
    print(f"预算配置: {'已配置' if budget_config else '缺失（六变量名已登记为授权条件）'}"
          f"{'; missing=' + ','.join(missing_envs) if missing_envs else ''}")
    print(f"硬上限: {BATCH_CALLS_CAP} 次请求 / 每题 1 次 / 零补试；"
          f"token 上限=Σest+12×request_max+Σmargin（配置后即得）")
    print("替身验证: 清单外拦/重复拦/第 13 次拦/暂停放行/身份守卫 全过")
    print(f"交付包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}… SUMS 复验零问题")
    print("零模型调用；等授权后执行。")


def asdict_public(e):
    from dataclasses import asdict
    return asdict(e)


if __name__ == "__main__":
    main()
