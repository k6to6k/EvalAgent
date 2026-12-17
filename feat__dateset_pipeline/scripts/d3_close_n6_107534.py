# -*- coding: utf-8 -*-
"""107534：D3 批（105744）N6 账本闭项（零模型调用）。

授权：账本所有方（祖堃）依据 107528 回执本轮明确确认——N6 转
「已结算、无候选」：按 899 tokens 实耗结算、保留原始响应与拒答记录。

步骤：
  1. 前置断言：账本恰处于 107528 核对态（authorized=12/used=11/
     settled 11 不含 105744-N6/reservations 恰 105744-N6）；
     N6 原始调用恰 1 次 usage_total=899；批累计实耗（settled Σusage）
     == 13,199（闭项前）→ 14,098（闭项后）。
  2. 原始记录指纹：provider_calls.jsonl / exec_report / cases_partial
     字节 SHA 前置记录。
  3. 闭项走账本同一入口 QuotaLedger.settle("105744-N6", 899)
     （释放 reservation + settled 记实耗 + used=len(settled)）。
  4. exec_report 追加 closeout_107534 段（历史 keys 零改动）。
  5. 后验：used=12、reservations 清空、remaining=0、Σsettled=14,098；
     三个原始记录文件字节零改动。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402

RUN = Path.home() / ("maifast/files/projects/PRJ-20261015104315/"
                     "customer-private/gen_run/batch_exec_105744")
QUOTA_ID = "105744-N6"
USAGE_N6 = 899
BATCH_TOTAL_EXPECT = 14_098


def sha_f(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    led_path = RUN / "quota_ledger.json"
    report_path = RUN / "exec_report_105744.json"
    calls_path = RUN / "provider_calls.jsonl"
    cases_path = RUN / "cases_partial.json"

    # —— 1. 前置核对 ——
    led = json.loads(led_path.read_text(encoding="utf-8"))
    assert led["authorized"] == 12, led["authorized"]
    assert led["used"] == 11 and len(led["settled"]) == 11
    assert QUOTA_ID not in led["settled"], "N6 已在 settled——不可重复闭项"
    assert list(led["reservations"].keys()) == [QUOTA_ID], led["reservations"]
    prior_total = sum((v.get("usage") or 0) for v in led["settled"].values())
    assert prior_total == BATCH_TOTAL_EXPECT - USAGE_N6, \
        f"闭项前批累计实耗 {prior_total} ≠ {BATCH_TOTAL_EXPECT - USAGE_N6}"
    n6_calls = [json.loads(x) for x in calls_path.read_text(encoding="utf-8")
                .splitlines() if x.strip() and json.loads(x)["task_id"] == "N6"]
    assert len(n6_calls) == 1 and n6_calls[0]["usage_total"] == USAGE_N6
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["tasks"]["N6"]["outcome"] == "model_refused"
    assert "closeout_107534" not in rep, "已闭项——禁止重复执行"

    # —— 2. 原始记录指纹 ——
    before = {p.name: sha_f(p) for p in (calls_path, report_path, cases_path)}

    # —— 3. 闭项（账本同一入口）——
    ledger = QuotaLedger(led_path)
    ledger.settle(QUOTA_ID, USAGE_N6)

    # —— 4. exec_report 追加 closeout 段（历史字段零改动）——
    rep["closeout_107534"] = {
        "confirmed_by": "账本所有方（祖堃）——107534 明确确认（依据 107528 回执）",
        "disposition": "N6 转『已结算、无候选』",
        "settled_usage": USAGE_N6,
        "raw_and_refusal_kept": ("provider_calls.jsonl N6 原始响应（status=refused）"
                                 "与 tasks.N6 拒答记录零改动保留"),
        "no_candidate": "cases_partial 不含 QAD3-0022（拒答从始不入候选）",
        "model_calls": 0,
        "closed_at": datetime.now(timezone.utc).isoformat()}
    report_path.write_text(
        json.dumps(rep, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n")

    # —— 5. 后验 ——
    led2 = json.loads(led_path.read_text(encoding="utf-8"))
    assert led2["used"] == 12 and len(led2["settled"]) == 12
    assert QUOTA_ID in led2["settled"] and \
        led2["settled"][QUOTA_ID]["usage"] == USAGE_N6
    assert led2["reservations"] == {}
    remaining = led2["authorized"] - led2["used"] - len(led2["reservations"])
    assert remaining == 0
    total = sum((v.get("usage") or 0) for v in led2["settled"].values())
    assert total == BATCH_TOTAL_EXPECT, f"批累计实耗 {total} ≠ {BATCH_TOTAL_EXPECT}"
    after = {p.name: sha_f(p) for p in (calls_path, cases_path)}
    assert all(before[k] == after[k] for k in after), "原始记录被改动！"
    # exec_report 仅新增 closeout 段——其余 keys 全等
    rep2 = json.loads(report_path.read_text(encoding="utf-8"))
    rep1 = dict(rep)
    rep1.pop("closeout_107534")
    assert all(rep2[k] == rep1[k] for k in rep1) and \
        set(rep2) == set(rep1) | {"closeout_107534"}

    print("D3 N6（105744-N6）闭项完成：")
    print(f"  used=12 | reservations={{}}（N6 挂起解除）| remaining=0")
    print(f"  N6 按 899 tokens 实耗结算（settled 并入，原始响应/拒答记录零改动）")
    print(f"  批累计实耗 Σsettled = {total:,} tokens（核对 {BATCH_TOTAL_EXPECT:,} 一致）")
    print(f"  provider_calls/cases_partial 字节零改动；exec_report 仅追加 "
          f"closeout_107534 段（历史 keys 全等）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
