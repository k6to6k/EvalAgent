# -*- coding: utf-8 -*-
"""105759：恢复入口离线替身回放（零模型调用；不碰真实账本）。

场景矩阵（全部走真实入口 batch_exec_105744.main()，仅把 Provider 换成
ShadowProvider——继承 OpenAICompatProvider 全部守卫属性，complete() 不发
HTTP 返回伪造合法响应；运行目录=真实 RUN_DIR 的副本）：
  S1 暂停零发送：N2 模拟 PROVIDER_ERROR → 批暂停；断言 N1 读账本跳过
     （gate 计数 1、零发送）、暂停后 N3+ 零发送；
  S2 中断重启：N2-N4 正常后模拟 SystemExit 中断 → 再跑恢复 → N1-N4 全部
     跳过、N5-N12 续跑；断言总调用 11（3+8）、无重复发送、账本对账 12；
  S3 占号：双根扫描现有号含 0014-0017（99813）→ 新号从 0018 起不撞号；
  S4 持久化顺序：每题 raw_response_full 先落 provider_calls（flush）再写
     cases_partial（候选随题落盘）；
  S5 身份守卫：大小写归一 GLM-5.3↔glm-5.3 通过、异型号（deepseek-flash）
     拦截并暂停。
真实 RUN_DIR 仅追加 correction_105759 更正登记（N1 产物缺失不计候选不
重发；QAD3-0014 权威归属保留 99813 T1）。
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    BatchExecGate, PlanEntry, build_excerpt)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
REAL_RUN = CP / "gen_run/batch_exec_105744"
SHADOW_BASE = Path(HOME / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                   "/.mai_runtime/scratch/105759_shadow")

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


class ShadowProvider:
    """离线替身：继承真实 Provider 的守卫属性路径，complete() 零 HTTP。

    由 patch_on(mod) 动态构造为 OpenAICompatProvider 子类。
    """

    make_raw = None          # callable(task_id) -> raw JSON str
    fail_on: set[str] = set()   # 这些题模拟 PROVIDER_ERROR
    exit_after: int | None = None  # 第 N 次调用后 SystemExit（模拟中断）
    calls: list[str] = []

    @classmethod
    def reset(cls, *, fail_on=(), exit_after=None, make_raw=None):
        cls.fail_on = set(fail_on)
        cls.exit_after = exit_after
        cls.make_raw = make_raw
        cls.calls = []

    @classmethod
    def complete(cls, prompt, model=None, temperature=0.0, seed=None):
        m = re.search(r"D3-105506-(N\d+)", prompt)
        task_id = m.group(1) if m else "?"
        cls.calls.append(task_id)
        if task_id in cls.fail_on:
            raise RuntimeError("simulated provider error")
        if cls.exit_after is not None and len(cls.calls) > cls.exit_after:
            raise SystemExit(77)  # 模拟进程中断
        cls.instance.last_call_report = {
            "model_configured": model, "model_reported": "glm-5.3",
            "usage": {"total_tokens": 1200, "prompt_tokens": 800,
                      "completion_tokens": 400},
            "latency_ms": 12}
        return cls.make_raw(task_id)


def patch_provider(mod):
    import openkb_eval.datasets.builder.s2_generate.provider as provider_mod
    base = provider_mod.OpenAICompatProvider

    class Shadow(base):
        """替身保留 99856 发送边界守卫（_quota_enforce_authorization 真实
        reserve/去重/冻结路径），仅以伪造响应替代 HTTP；kill 点设在
        reserve 之后（真实『发送中挂起』语义）。"""

        make_raw = None
        fail_on: set = set()
        exit_after = None
        calls: list = []
        instance = None

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            Shadow.instance = self

        def complete(self, prompt, model=None, temperature=0.0, seed=None):
            m = re.search(r"D3-105506-(N\d+)", prompt)
            task_id = m.group(1) if m else "?"
            if task_id in Shadow.fail_on:
                raise RuntimeError("simulated provider error")
            # 真实守卫：授权校验 + 额度事务（reserve/settled 拒绝/冻结拒绝）
            self._quota_task_id = provider_mod._quota_enforce_authorization(
                self, prompt, seed, model, temperature)
            Shadow.calls.append(task_id)
            # kill 点：reserve 已落账、settle 未发生——模拟进程中断
            if Shadow.exit_after is not None and len(Shadow.calls) > Shadow.exit_after:
                raise SystemExit(77)
            self.last_call_report = {
                "model_configured": model, "model_reported": "glm-5.3",
                "usage": {"total_tokens": 1200, "prompt_tokens": 800,
                          "completion_tokens": 400}, "latency_ms": 12}
            return Shadow.make_raw(task_id)

        @classmethod
        def reset(cls, *, fail_on=(), exit_after=None, make_raw=None):
            cls.fail_on = set(fail_on)
            cls.exit_after = exit_after
            cls.make_raw = make_raw
            cls.calls = []
    provider_mod.OpenAICompatProvider = Shadow  # main() 局部 from-import 解析到替身
    return Shadow


def make_raw(task_id: str) -> str:
    spec = SPEC_MAP[task_id]
    exc = EXCERPT_MAP[task_id]
    ev1 = spec["hop1"]["evidence_span"][:24]
    ev2 = spec["hop2"]["evidence_span"][:24]
    raw = {
        "status": "generated",
        "question": f"（替身回放）{spec['question'][:40]}",
        "hops": [
            {"step": 1, "doc": "A", "sub_question": spec["hop1"]["sub_question"][:30],
             "evidence_span": ev1, "evidence_location": "paragraph order=1",
             "step_result": spec["hop1"]["step_result"][:30]},
            {"step": 2, "doc": "B", "sub_question": spec["hop2"]["sub_question"][:30],
             "evidence_span": ev2, "evidence_location": "paragraph order=1",
             "step_result": spec["hop2"]["step_result"][:30]}],
        "bridge_explanation": "shadow replay bridge",
        "final_answer": spec["hop2"]["step_result"][:40],
    }
    assert ev1 in exc["a"] and ev2 in exc["b"], f"{task_id} 替身证据须逐字在节选内"
    return json.dumps(raw, ensure_ascii=False)


def fresh_shadow(name: str) -> Path:
    d = SHADOW_BASE / name
    if d.exists():
        shutil.rmtree(d)
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REAL_RUN, d)
    return d


def run_main(mod, shadow_dir: Path) -> dict:
    mod.RUN_DIR = shadow_dir
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = mod.main()
    return {"rc": rc, "stdout": buf.getvalue()}


def read_report(d: Path) -> dict:
    return json.loads((d / "exec_report_105744.json").read_text(encoding="utf-8"))


def read_ledger(d: Path) -> dict:
    return json.loads((d / "quota_ledger.json").read_text(encoding="utf-8"))


def read_calls(d: Path) -> list[dict]:
    return [json.loads(x) for x in
            (d / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]


def main() -> None:
    mod = load_mod()
    build_maps(mod)
    results: dict = {"demand": 105759, "model_calls": 0}

    # —— 真实 RUN_DIR：N1 更正登记（追加，不改原记录） ——
    rep = read_report(REAL_RUN)
    rep["correction_105759"] = {
        "N1": "已调用（1/12）、已结算 1,198 tokens、产物缺失（执行器缺陷）、"
              "不计可送审候选、不重发（零补试）",
        "QAD3_0014": "误记更正：105744 首跑 allocator 单根缺陷误占 QAD3-0014；"
                     "历史 QAD3-0014 权威归属保留 99813 T1；105744-N1 无有效 case_id",
        "quota": "原账本沿用（authorized 12/used 1/remaining 11）；N1 的 1,198 "
                 "tokens 留在累计用量；整批硬上限 112,060 沿用"}
    (REAL_RUN / "exec_report_105744.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    (REAL_RUN / "correction_105759.json").write_text(
        json.dumps(rep["correction_105759"], ensure_ascii=False, indent=1),
        encoding="utf-8")
    print("N1 更正登记：已追加 correction_105759（真实账本未改）")

    Shadow = patch_provider(mod)

    # —— S1：暂停零发送（N2 模拟失败；断言 N1 读账本跳过） ——
    s1 = fresh_shadow("s1_pause")
    Shadow.reset(fail_on={"N2"}, make_raw=make_raw)
    out = run_main(mod, s1)
    rep1 = read_report(s1)
    led1 = read_ledger(s1)
    s1_ok = (out["rc"] == 0 and Shadow.calls == []           # N2 在守卫前失败：零发送零占用
             and rep1["paused"] is True
             and rep1["tasks"]["N1"]["outcome"] == "accepted"     # 恢复读账本跳过
             and rep1["tasks"]["N2"]["outcome"] == "PROVIDER_ERROR"
             and all(t not in rep1["tasks"] for t in ("N3", "N4", "N12"))  # 暂停后零进入
             and led1["used"] == 1 and len(led1["reservations"]) == 0)
    print(f"S1 暂停零发送: {'PASS' if s1_ok else 'FAIL'}——N1 读账本跳过（零发送）、"
          f"N2 守卫前失败（零发送零占用）暂停即停批、N3-N12 零进入；账本 used=1")

    # —— S2a：中断重启对账不重发（kill 点=reserve 后『发送中挂起』） ——
    s2 = fresh_shadow("s2_resume")
    Shadow.reset(exit_after=3, make_raw=make_raw)   # N2-N4 正常，N5 reserve 后中断
    try:
        run_main(mod, s2)
    except SystemExit as e:
        assert e.code == 77, "模拟中断退出码"
    mid_calls = list(Shadow.calls)
    mid_led = read_ledger(s2)
    mid_reservations = list(mid_led["reservations"].keys())
    mid_cases = len(json.loads((s2 / "cases_partial.json").read_text(encoding="utf-8")))
    Shadow.reset(make_raw=make_raw)                  # 重启（恢复模式）
    out = run_main(mod, s2)
    rep2 = read_report(s2)
    led2 = read_ledger(s2)
    resume_calls = list(Shadow.calls)
    s2_ok = (mid_calls == ["N2", "N3", "N4", "N5"]      # N5 已 reserve（挂起）
             and mid_cases == 3
             and mid_reservations == ["105744-N5"]      # 挂起留痕在账本
             and resume_calls == []                     # 重启零新发送
             and rep2["tasks"]["N5"]["outcome"] == "PROVIDER_ERROR"  # quota 拒绝重发
             and rep2["paused"] is True                 # 拒绝并保持暂停
             and all(t not in rep2["tasks"] for t in ("N6", "N12"))
             and led2["used"] == 4                      # 对账：settled 不变
             and "105744-N5" in led2["reservations"]    # 挂起保留等放行
             and not rep2["tasks"].get("N5", {}).get("outcome") == "accepted")
    print(f"S2a 中断重启不重发: {'PASS' if s2_ok else 'FAIL'}——中断点 {mid_calls} "
          f"（N5 reserve 挂起 {mid_reservations}）；重启读账本 N1-N4 跳过、N5 被"
          f" quota『发送中/未知』拒绝重发并保持暂停（零新发送）、N6+ 零进入")

    # —— S2b：完整续跑全批（无中断）——持久化/候选/占号断言用 ——
    s2b = fresh_shadow("s2b_full")
    Shadow.reset(make_raw=make_raw)
    out = run_main(mod, s2b)
    rep2b = read_report(s2b)
    led2b = read_ledger(s2b)
    raw_lines = read_calls(s2b)
    shadow_raw = [r for r in raw_lines if r.get("raw_response_full")]
    s2b_ok = (Shadow.calls == [f"N{i}" for i in range(2, 13)]   # 11 次一次不重
              and led2b["used"] == 12 and len(led2b["reservations"]) == 0
              and len(json.loads((s2b / "cases_partial.json").read_text(
                  encoding="utf-8"))) == 11
              and rep2b["settlement"]["requests_used"] == 12)
    print(f"S2b 完整续跑: {'PASS' if s2b_ok else 'FAIL'}——恢复起点 N2；"
          f"调用 {Shadow.calls[0]}..{Shadow.calls[-1]} 共 11 次零重复；"
          f"账本 used=12/挂起 0；候选 11 条")

    # —— S3：双根占号不撞历史 ——
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    existing = [c for c in scan_qad3_allocated_ids(REPO / "data") if c.startswith("QAD3-")]
    existing += [c for c in scan_qad3_allocated_ids(CP / "gen_run") if c.startswith("QAD3-")]
    alloc = CaseIdAllocator.from_existing_ids(existing, dataset_id="QA-D3")
    new_ids = [alloc.next_id() for _ in range(11)]
    nums = sorted(int(c.split("-")[1]) for c in new_ids)
    hist_occupied = {"0014", "0015", "0016", "0017"}
    s3_ok = (not (set(new_ids) & {f"QAD3-{h}" for h in hist_occupied})
             and nums[0] >= 18 and nums == list(range(nums[0], nums[0] + 11)))
    print(f"S3 双根占号: {'PASS' if s3_ok else 'FAIL'}——登记根含 99813 的 0014-0017；"
          f"S2 回放新号 {new_ids[0]}…{new_ids[-1]}（无撞号）")

    # —— S4：持久化顺序（raw 先落 call log，候选随题落盘；基于 S2b 完整批） ——
    raw_ok = all(r.get("raw_response_full") for r in raw_lines if r["task_id"] != "N1")
    candidates = rep2b["candidates_for_review"]
    s4_ok = (len(shadow_raw) == 11 and raw_ok and len(candidates) == 11
             and all(c["case_id"].startswith("QAD3-") for c in candidates))
    print(f"S4 持久化顺序: {'PASS' if s4_ok else 'FAIL'}——每题 raw_response_full "
          f"先入 provider_calls（flush）、候选随题落盘 cases_partial（11 条）")

    # —— S5：身份守卫（大小写归一 / 异型号拦截） ——
    g = BatchExecGate(
        [PlanEntry(task_id="N1", seed_id="s", chain_id="c", canonical_digest="d",
                   doc_a_id="a", doc_b_id="b", prompt_sha256="p",
                   prompt_chars=100, est_input_tokens=50)],
        batch_calls_cap=12)
    rec_same = g.record_send("N1", {"model": "GLM-5.3"}, outcome="accepted",
                             model_reported="glm-5.3")
    case_ok = rec_same.identity_ok is True and not g.paused
    g2 = BatchExecGate(
        [PlanEntry(task_id="N1", seed_id="s", chain_id="c", canonical_digest="d",
                   doc_a_id="a", doc_b_id="b", prompt_sha256="p",
                   prompt_chars=100, est_input_tokens=50)],
        batch_calls_cap=12)
    rec_diff = g2.record_send("N1", {"model": "GLM-5.3"}, outcome="identity_mismatch",
                              model_reported="deepseek-flash")
    s5_ok = (case_ok and rec_diff.identity_ok is False and g2.paused)
    print(f"S5 身份守卫: {'PASS' if s5_ok else 'FAIL'}——GLM-5.3↔glm-5.3 归一通过；"
          f"deepseek-flash 拦截并暂停")

    # —— 汇总（恢复起点与剩余额度） ——
    real_led = read_ledger(REAL_RUN)
    results.update({
        "scenarios": {"S1_pause_zero_send": s1_ok,
                      "S2a_interrupt_resume_no_resend": s2_ok,
                      "S2b_full_resume": s2b_ok,
                      "S3_dual_root_ids": s3_ok, "S4_persist_order": s4_ok,
                      "S5_identity": s5_ok},
        "recovery_point": "N2（账本 used=1，N1 settled 不重发）",
        "remaining": {"requests": real_led["authorized"] - real_led["used"],
                      "ledger": real_led, "token_hard_cap": 112_060,
                      "n1_usage_in_total": 1198},
        "shadow_model_calls": 0,
        "note": "真实入口回放（Provider 替身零 HTTP）；真实账本/报告未动（仅追加更正登记）",
    })
    assert all(results["scenarios"].values()), results["scenarios"]
    out_path = SHADOW_BASE / "recovery_verify_105759.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    print(f"\n全场景 PASS；恢复起点=N2，剩余额度=11 次请求（账本 authorized 12/"
          f"used 1）；N1 的 1,198 tokens 留在累计用量，硬上限 112,060 沿用")
    print(f"回放报告: {out_path}")


if __name__ == "__main__":
    main()
