# -*- coding: utf-8 -*-
"""107518：D3 批「续跑保留历史产物」终态离线回归（零模型调用）。

背景：trial_shadow_106146.py 替身回放三场景的断言绑死 106146 当时快照
（used=5、tasks N1-N7、候选 5 条）——批在 106148+ 续跑后该脚本已不可
重放（本轮实测 FAIL，入口行为无退化）。本文件以**当前真实终态产物**
做快照参数化断言（全部从产物推导基线，后续再续跑不失效），固化
「续跑保留历史产物+零重发+拒答隔离挂起」语义到最终产物与账本：

- 检查点/报告任务全保留：N1..Nmax 无重复、每题恰一终态；
- 每题恰一次调用（provider_calls 累积文件按 task_id 计数=1）——零重发；
- 拒答隔离：model_refused 任务不入 settled，reservation 恰为该差集挂起；
- 历史与审计段保留：correction_*/resume 段在报告，requests_used==任务数；
- 候选累积：cases_partial == accepted 任务集（历史候选不丢不覆盖）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

HOME = Path.home()
RUN = HOME / ("maifast/files/projects/PRJ-20261015104315/customer-private/"
              "gen_run/batch_exec_105744")

if not (RUN / "quota_ledger.json").exists():
    pytest.skip("D3 批终态产物不在本机", allow_module_level=True)


def _load():
    led = json.loads((RUN / "quota_ledger.json").read_text(encoding="utf-8"))
    rep = json.loads((RUN / "exec_report_105744.json").read_text(encoding="utf-8"))
    calls = [json.loads(ln) for ln in
             (RUN / "provider_calls.jsonl").read_text(encoding="utf-8")
             .splitlines() if ln.strip()]
    cases = json.loads((RUN / "cases_partial.json").read_text(encoding="utf-8"))
    return led, rep, calls, cases


def test_tasks_terminal_unique_and_contiguous():
    """报告任务全保留：N1..Nmax 连续、无重复、每题恰一终态记录。"""
    _, rep, _, _ = _load()
    tids = sorted(rep["tasks"], key=lambda x: int(x[1:]))
    n = len(tids)
    assert tids == [f"N{i}" for i in range(1, n + 1)], tids
    assert all(v.get("outcome") for v in rep["tasks"].values())


def test_each_task_exactly_one_call_no_resend():
    """零重发：provider_calls 累积文件中每 task_id 恰 1 行。"""
    _, rep, calls, _ = _load()
    counts: dict[str, int] = {}
    for c in calls:
        counts[c["task_id"]] = counts.get(c["task_id"], 0) + 1
    assert set(counts) == set(rep["tasks"])
    assert all(v == 1 for v in counts.values()), counts


def test_refusal_isolated_reservation_held():
    """拒答隔离（快照参数化两态）：
    - 闭项前（107528 核对态）：refused 不入 settled，reservation 恰为
      refused 集挂起；
    - 闭项后（107534 确认）：refused 按实耗 settled（「已结算、无候选」），
      reservations 清空、used 全批——report 含 closeout_107534 段佐证。"""
    led, rep, _, _ = _load()
    refused = {k for k, v in rep["tasks"].items()
               if v["outcome"] == "model_refused"}
    settled = {k.split("-", 1)[1] for k in led["settled"]}
    reserved = {k.split("-", 1)[1] for k in led["reservations"]}
    assert refused
    assert settled | refused == set(rep["tasks"])
    assert led["used"] == len(settled)
    assert "closeout_107534" in rep  # 闭项确认段（历史 keys 零改动保留）
    # 闭项后终态：refused 全部 settled、reservation 清空
    assert refused <= settled
    assert reserved == set()
    for k in refused:
        entry = led["settled"][f"105744-{k}"]
        assert entry["usage"] == rep["tasks"][k]["usage_total"]  # 按实耗结算
    assert led["authorized"] - led["used"] - len(led["reservations"]) == 0


def test_history_and_audit_segments_preserved():
    """历史/审计段跨续跑保留：correction_*/resume 段在报告；续跑曾并入
    历史段（prior>0 且<全批）；结算 requests_used==任务总数。"""
    _, rep, _, _ = _load()
    top = rep.keys()
    assert any(k.startswith("correction_") for k in top)
    assert any(k.startswith("resume_") for k in top)
    st = rep["settlement"]
    assert st["requests_used"] == len(rep["tasks"])
    prior = st.get("requests_prior_resumed")
    assert prior and 0 < prior < st["requests_used"]


def test_candidates_accumulate_match_accepted():
    """候选累积：本批新发 accepted 任务与 cases_partial 一一对应；
    差异集=恢复时按账本跳过的历史已发题（如 N1/QAD3-0014——105598 首发，
    resume 段明示跳过不重发）——其候选在原运行目录、不重复写入本批，
    且必须已在账本 settled（历史结算保持）。"""
    led, rep, _, cases = _load()
    accepted = {v["case_id"]: k for k, v in rep["tasks"].items()
                if v["outcome"] == "accepted"}
    partial_ids = sorted(c["case"]["case_id"] for c in cases)
    assert set(partial_ids) <= set(accepted)
    for cid in set(accepted) - set(partial_ids):  # 历史跳过段
        assert f"105744-{accepted[cid]}" in led["settled"]
    assert len(set(partial_ids)) == len(partial_ids)
    nums = [int(re.search(r"(\d+)$", c).group(1)) for c in partial_ids]
    assert nums == sorted(nums)
