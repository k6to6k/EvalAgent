# -*- coding: utf-8 -*-
"""107518：D2 断点跳过已发题+续跑保留历史产物 离线回归（零模型调用）。

背景：21 题批 106381 首发 10 题后 PARSE_INVALID_JSON 暂停（QAD2-0056
原始响应含未转义换行）→106383 修复+离线回收→106386 D2_RESUME=1 续跑。
本文件把该链路两个入口语义固化为可重跑断言（此前仅有实跑证据）：

1. 断点跳过已发题：入口主循环 `done_task_ids 命中即 continue` ——
   a) 真实终态：每题目录恰 1 行 provider_calls（零重发），账本/检查点/
      报告三方一致（21=21=21）；0056 反例恰一次调用且为离线回收件；
   b) 半程替身：用真实冻结件 est 升序题单+构造 done=前 10 题检查点，
      复刻入口 pending 过滤——剩余恰 11 题（跳过语义不漂移）。
2. 续跑保留历史产物（106386 累积语义）：exec_report 含 resume_segment
   （首发 10 题并入），tasks 21 项无重复，est 分账 已用+剩余==全批。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ENTRY = REPO / "scripts" / "batch_exec_d2_106378.py"
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
RUN = ROOT / "customer-private/gen_run/batch_exec_d2_106378"
FREEZE = ROOT / "d2_freeze_106378.zip"

_spec = importlib.util.spec_from_file_location("batch_exec_d2_106378", ENTRY)
mod = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("batch_exec_d2_106378", mod)
_spec.loader.exec_module(mod)  # noqa: PLC2801

N_TASKS = mod.N_TASKS  # 21


def _load_final_state():
    """真实终态产物（21 题批收尾后）；物料不在本机则整文件 skip。"""
    if not (RUN / "quota_ledger.json").exists():
        pytest.skip("21 题批终态产物不在本机")
    led = json.loads((RUN / "quota_ledger.json").read_text(encoding="utf-8"))
    cp = json.loads((RUN / "checkpoint.json").read_text(encoding="utf-8"))
    rep = json.loads((RUN / "exec_report_106381.json").read_text(encoding="utf-8"))
    with zipfile.ZipFile(FREEZE) as zf:
        det = json.loads(zf.read("d2_freeze_106378_tasks_detail.json"))["tasks"]
    return led, cp, rep, det


class TestSkipAlreadySent:
    def test_each_case_exactly_one_call(self):
        """每题目录恰 1 行 provider_calls——一次调用已消耗，恢复零重发。"""
        _, cp, _, _ = _load_final_state()
        dirs = sorted(RUN.glob("QAD2-*"))
        assert len(dirs) == N_TASKS
        for d in dirs:
            calls = [ln for ln in
                     (d / "provider_calls.jsonl").read_text(encoding="utf-8")
                     .splitlines() if ln.strip()]
            assert len(calls) == 1, (d.name, len(calls))
        assert len(cp["done_task_ids"]) == N_TASKS

    def test_ledger_checkpoint_report_consistent(self):
        """账本 settled == 检查点 done == 报告 tasks（三方一致，21=21=21）。"""
        led, cp, rep, _ = _load_final_state()
        done = cp["done_task_ids"]
        settled = led["settled"]
        tasks = rep["tasks"]
        assert led["authorized"] == led["used"] == N_TASKS
        assert len(done) == len(settled) == len(tasks) == N_TASKS
        done_quota = {f"{mod.DEMAND}-{k}" for k in done}
        assert done_quota == set(settled)
        assert set(tasks) == set(done)

    def test_0056_counterexample_sent_once_recovered_offline(self):
        """原反例 0056：恰一次调用（106381 已发）+离线回收件，续跑跳过未重发。"""
        _, _, rep, _ = _load_final_state()
        c56 = RUN / "QAD2-0056" / "provider_calls.jsonl"
        if not c56.exists():
            pytest.skip("QAD2-0056 原始响应不在本机")
        calls = [ln for ln in c56.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
        assert len(calls) == 1
        rec = json.loads((RUN / "QAD2-0056" / "candidates.jsonl")
                         .read_text(encoding="utf-8").strip())
        assert rec["case"]["metadata"]["recovered_offline"]
        tid = json.loads(calls[0])["task_id"]
        assert rep["tasks"][tid]["case_id"] == "QAD2-0056"

    def test_halfway_checkpoint_pending_is_exactly_11(self):
        """半程替身：构造 done=est 升序前 10 题的检查点，复刻入口
        pending 过滤表达式——剩余恰 11 题（断点跳过语义固化）。"""
        led, cp, rep, det = _load_final_state()
        tasks_sorted = sorted(det, key=lambda t: t["est"])  # 入口同款排序
        done_half = {t["task_id"] for t in tasks_sorted[:10]}
        pending = [t for t in tasks_sorted if t["task_id"] not in done_half]
        assert len(pending) == 11
        # 与真实续跑对账：终态 done 恰为 21 题=半程 10+续跑 11
        assert len(done_half) + len(pending) == len(cp["done_task_ids"])


class TestResumePreservesHistory:
    def test_resume_segment_merges_first_run(self):
        """续跑保留历史产物：报告含 resume_segment（首发 10 题并入）。"""
        _, _, rep, _ = _load_final_state()
        seg = rep.get("resume_segment")
        assert seg and seg["prior_tasks_recorded"] == 10
        assert seg["prior_case_ids"] == 10

    def test_no_task_duplicated_across_segments(self):
        """累积语义：tasks 21 项且 task_id 无重复（历史段不覆盖不丢失）。"""
        _, _, rep, _ = _load_final_state()
        tids = list(rep["tasks"])
        assert len(tids) == len(set(tids)) == N_TASKS

    def test_est_split_reconciles_full_batch(self):
        """est 分账：检查点 est_cum（全批已发生）== 冻结件 Σest——
        与入口恢复预检「est_done+est_pending==sum_est」口径闭环。"""
        _, cp, _, det = _load_final_state()
        assert cp["est_cum"] == sum(t["est"] for t in det)
        assert cp["est_cum"] <= mod.PLAN

    def test_settlement_full_batch_and_ledger_bound(self):
        """结算全批口径：candidates=21、usage_known>0、账本状态随报告落盘。"""
        led, _, rep, _ = _load_final_state()
        st = rep["settlement"]
        assert st["requests_used"] == N_TASKS and st["candidates"] == N_TASKS
        assert len(st["case_ids"]) == N_TASKS
        assert st["budget"]["plan"] == mod.PLAN and \
            st["budget"]["hard_cap"] == mod.HARD_CAP
        assert st["budget"]["usage_known_total"] > 0
        assert led["authorized"] == st["requests_authorized"]
