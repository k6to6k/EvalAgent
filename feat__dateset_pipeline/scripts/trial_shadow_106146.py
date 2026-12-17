# -*- coding: utf-8 -*-
"""106146：条款截取修复接入实际入口的离线替身回放（零模型调用）。

走真实入口 batch_exec_105744.main()（同一进程环境：.env 只读注入+授权
参数覆盖+预检+闸门+99856 发送边界），仅把 Provider 换成 Shadow 子类——
继承 _quota_enforce_authorization 真实 reserve/settled 拒绝/挂起路径，
complete() 不发 HTTP 返回伪造合法响应；运行目录=真实 RUN_DIR 的副本
（真实账本/报告零改动）。场景：
  T1 N10 截断停止：D3_ONLY=N10 → 执行侧完整性复检拦住（引用列举句中
     截断）——零发送、零占用（gate 计数 0、账本 used 仍 5、N6 reservation
     保留）、批暂停等放行；
  T2 N7 单题全链路：D3_ONLY=N7 → 预检过门（指纹=105598 冻结、节选完整）
     → quota reserve 一次 → 接受 → settle——恰好 1 次请求、N1-N6 零触碰
     （任务表仅 N7；used 5→6；候选 1 条即 QAD3-0023 起不撞历史占号）。
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import build_excerpt  # noqa: E402

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
REAL_RUN = CP / "gen_run/batch_exec_105744"
SHADOW_BASE = Path(HOME / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                   "/.mai_runtime/scratch/106146_shadow")

SPEC_MAP: dict[str, dict] = {}
EXCERPT_MAP: dict[str, dict] = {}


def load_mod():
    spec = importlib.util.spec_from_file_location(
        "batch_exec_105744", REPO / "scripts/batch_exec_105744.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_maps(mod):
    docs = mod.load_docs()
    specs, _v3 = mod.load_specs_and_targets()
    for s in specs:
        SPEC_MAP[s["task_id"]] = s
        EXCERPT_MAP[s["task_id"]] = build_excerpt(s, docs)


def make_raw(task_id: str) -> str:
    spec = SPEC_MAP[task_id]
    exc = EXCERPT_MAP[task_id]
    ev1 = spec["hop1"]["evidence_span"][:24]
    ev2 = spec["hop2"]["evidence_span"][:24]
    assert ev1 in exc["a"] and ev2 in exc["b"], f"{task_id} 替身证据须逐字在节选内"
    return json.dumps({
        "status": "generated",
        "question": f"（106146 替身）{spec['question'][:40]}",
        "hops": [
            {"step": 1, "doc": "A", "sub_question": spec["hop1"]["sub_question"][:30],
             "evidence_span": ev1, "evidence_location": "paragraph order=1",
             "step_result": spec["hop1"]["step_result"][:30]},
            {"step": 2, "doc": "B", "sub_question": spec["hop2"]["sub_question"][:30],
             "evidence_span": ev2, "evidence_location": "paragraph order=1",
             "step_result": spec["hop2"]["step_result"][:30]}],
        "bridge_explanation": "trial shadow bridge",
        "final_answer": spec["hop2"]["step_result"][:40],
    }, ensure_ascii=False)


def patch_provider(mod):
    import openkb_eval.datasets.builder.s2_generate.provider as provider_mod

    class Shadow(provider_mod.OpenAICompatProvider):
        """替身保留 99856 发送边界守卫（真实 reserve/settled/reservation 拒绝
        路径），仅以伪造响应替代 HTTP——零模型调用。"""

        calls: list[str] = []

        def complete(self, prompt, model=None, temperature=0.0, seed=None):
            m = re.search(r"D3-105506-(N\d+)", prompt)
            task_id = m.group(1) if m else "?"
            self._quota_task_id = provider_mod._quota_enforce_authorization(
                self, prompt, seed, model, temperature)
            Shadow.calls.append(task_id)
            self.last_call_report = {
                "model_configured": model, "model_reported": "glm-5.3",
                "usage": {"total_tokens": 1200, "prompt_tokens": 800,
                          "completion_tokens": 400}, "latency_ms": 11}
            return make_raw(task_id)
    provider_mod.OpenAICompatProvider = Shadow  # main() 局部 from-import 解析到替身
    return Shadow


def fresh_shadow(name: str) -> Path:
    d = SHADOW_BASE / name
    if d.exists():
        shutil.rmtree(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL_RUN, d)
    return d


def run_main(mod, shadow_dir: Path, shadow_cls) -> dict:
    import io
    import contextlib
    mod.RUN_DIR = shadow_dir
    shadow_cls.calls.clear()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mod.main()
    return {"rc": rc, "stdout": buf.getvalue()}


def read_json(d: Path, name: str):
    return json.loads((d / name).read_text(encoding="utf-8"))


def main() -> None:
    mod = load_mod()
    build_maps(mod)
    Shadow = patch_provider(mod)
    results: dict = {"demand": 106146, "model_calls": 0}
    import os

    # —— T1：N10 冻结前截断停止（预检层拦截；零进入执行段零写入） ——
    os.environ[mod.D3_ONLY_ENV] = "N10"
    os.environ.pop(mod.D3_PREFLIGHT_ONLY_ENV, None)
    t1 = fresh_shadow("t1_n10_truncated")
    real_rep_text = (REAL_RUN / "exec_report_105744.json").read_text(encoding="utf-8")
    out1 = run_main(mod, t1, Shadow)
    led1 = read_json(t1, "quota_ledger.json")
    t1_ok = (out1["rc"] == 2                                   # 冻结前停止
             and Shadow.calls == []                            # 零 HTTP 发送
             and "N10 节选完整性未过" in out1["stdout"]
             and (t1 / "exec_report_105744.json").read_text(encoding="utf-8")
             == real_rep_text                                  # 报告零改动
             and led1["used"] == 5                             # 账本零改动
             and list(led1["reservations"].keys()) == ["105744-N6"])
    print(f"T1 N10 冻结前截断停止: {'PASS' if t1_ok else 'FAIL'}——预检层拦住"
          f"（sentence_cut：引用列举句中截断）→ exit 2 零发送；账本/报告"
          f"零改动（used=5、N6 reservation 保留）")

    # —— T2：N7 单题全链路（原账本；恰好 1 次请求；历史/候选累积保留） ——
    os.environ[mod.D3_ONLY_ENV] = "N7"
    t2 = fresh_shadow("t2_n7_single_shot")
    out2 = run_main(mod, t2, Shadow)
    rep2 = read_json(t2, "exec_report_105744.json")
    led2 = read_json(t2, "quota_ledger.json")
    cases2 = read_json(t2, "cases_partial.json")
    cands = rep2["candidates_for_review"]
    cand_ids = [c["case_id"] for c in cands]
    t2_ok = (out2["rc"] == 0 and Shadow.calls == ["N7"]        # 恰好 1 次替身调用
             and rep2["tasks"]["N7"]["outcome"] == "accepted"
             and set(rep2["tasks"].keys()) == {f"N{i}" for i in range(1, 8)}  # 历史+N7
             and rep2["tasks"]["N6"]["outcome"] == "model_refused"  # 历史段保留
             and "correction_105759" in rep2                     # 审计段保留
             and rep2["settlement"]["requests_used"] == 7        # 累计 6+1
             and rep2["settlement"]["requests_prior_resumed"] == 6
             and rep2["batch_state_after"]["state"] == "paused"  # 试跑后继续暂停
             and led2["used"] == 6 and "105744-N7" in led2["settled"]
             and list(led2["reservations"].keys()) == ["105744-N6"]
             and len(cases2) == 5 and len(cands) == 5            # 候选累积 4+1
             and "QAD3-0018" in cand_ids and "QAD3-0021" in cand_ids
             and "QAD3-0023" in cand_ids                         # N7 新候选
             and not any(c == "QAD3-0022" for c in cand_ids))    # 不复用 N6 占号
    print(f"T2 N7 单题全链路: {'PASS' if t2_ok else 'FAIL'}——恰好 1 次调用→"
          f"accepted→settle（used 5→6，累计 requests 7）；历史任务/审计段保留；"
          f"候选累积 5 条（新增 QAD3-0023，双根+已登记占号不撞 0022）")

    # —— T3：预检后、发送前节选变截断（如语料中途被改）→ 执行侧复检兜底 ——
    import openkb_eval.datasets.builder.s2_generate.qad3_exec_gate as gate_mod
    orig_be = gate_mod.build_excerpt
    counts: dict[str, int] = {}

    def be_counted(spec, docs):
        key = spec["task_id"]
        counts[key] = counts.get(key, 0) + 1
        exc = orig_be(spec, docs)
        if key == "N7" and counts[key] > 1:   # 第 2 次调用=执行段重建
            exc = dict(exc)
            exc["truncated"] = True
            exc["truncation_details"] = exc.get("truncation_details") or [{
                "doc_id": "simulated", "article": "（模拟）", "kind": "article",
                "reason": "sentence_cut", "tail_context": "（模拟预检后截断）"}]
        return exc
    gate_mod.build_excerpt = be_counted       # main() 运行时 from-import 解析到补丁
    t3 = fresh_shadow("t3_exec_recheck")
    out3 = run_main(mod, t3, Shadow)
    gate_mod.build_excerpt = orig_be
    rep3 = read_json(t3, "exec_report_105744.json")
    led3 = read_json(t3, "quota_ledger.json")
    t3_ok = (out3["rc"] == 0 and Shadow.calls == []            # 零发送
             and rep3["tasks"]["N7"]["outcome"] == "EXCERPT_TRUNCATED"
             and rep3["paused"] is True
             and rep3["settlement"]["requests_used"] == 6      # 累计 6+0（本轮零占用）
             and led3["used"] == 5 and "105744-N7" not in led3["settled"]
             and list(led3["reservations"].keys()) == ["105744-N6"])
    print(f"T3 执行侧复检兜底: {'PASS' if t3_ok else 'FAIL'}——预检后节选变截断"
          f"→EXCERPT_TRUNCATED 零发送零占用暂停（累计 requests 6+0）；账本"
          f"used=5、N7 未入 settled")

    os.environ.pop(mod.D3_ONLY_ENV, None)
    real_led = read_json(REAL_RUN, "quota_ledger.json")
    results.update({
        "scenarios": {"T1_n10_freeze_stop": t1_ok,
                      "T2_n7_single_shot": t2_ok,
                      "T3_exec_recheck_backstop": t3_ok},
        "real_ledger_untouched": {
            "authorized": real_led["authorized"], "used": real_led["used"],
            "reservations": list(real_led["reservations"].keys())},
        "proposed_release": {"scope": ["N7"], "requests": 1, "retries": 0,
                             "ledger": "原账本沿用", "params": "原参数沿用"},
        "note": "真实入口回放（Provider 替身零 HTTP）；真实账本/报告零改动",
    })
    assert all(results["scenarios"].values()), results["scenarios"]
    out_path = SHADOW_BASE / "trial_shadow_106146.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    print(f"\n全场景 PASS；真实账本零改动（authorized=12/used=5/N6 挂起保留）；"
          f"回放报告: {out_path}")


if __name__ == "__main__":
    main()
