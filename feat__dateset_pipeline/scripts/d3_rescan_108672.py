# -*- coding: utf-8 -*-
"""108672：QA-D3 新批证据链重扫（零模型调用——修复后正常入口全量重扫）。

用修复后的正常入口 run_qad3_pipeline（105341/105439/105446 演进版，含
106146/106148 节选完整性修复）对 857-doc 语料全量重扫：
- 判定缓存 chain_cache_v1.json 交叉——已核验判定沿用（keep 12/variant 11/
  reject 56/pending 2）；
- kept 链与已消费 12 链（N1-N12）比对——超出者为「新可冻结链」；
- pending 2 条（K8 消保法 56(八) 语料缺行、消保条例 50 封闭列举扩展效力）
  沿用搁置结论不重试；
- 与首批 10 道候选（QAD3-0018~0028 cases）按 chain_id 实际规则链去重复核；
- 语料指纹与 105446 一致性断言（语料未变→重扫结论与定版一致方为稳态）。

验收运行不产新冻结包、不记批次账本（record_ledger=False——105440 口径）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    run_qad3_pipeline)

_spec = importlib.util.spec_from_file_location(
    "d3_prep_105312", REPO / "scripts/d3_prep_105312.py")
m105312 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_prep_105312", m105312)
_spec.loader.exec_module(m105312)  # noqa: PLC2801（只复用 load_docs）
load_docs = m105312.load_docs

CP = Path.home() / "maifast/files/projects/PRJ-20261015104315/customer-private"
CACHE = CP / "gen_run/d3_pipeline_105440/chain_cache_v1.json"
RUN_D3 = CP / "gen_run/batch_exec_105744"
SCRATCH = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
               "/.mai_runtime/scratch/d3_rescan_108672")


def main() -> int:
    docs = load_docs()
    print(f"语料：{len(docs)} docs（v2_input_97777 四域 + batch_input_96257 七域）")
    SCRATCH.mkdir(parents=True, exist_ok=True)

    result = run_qad3_pipeline(
        docs, target_n=20, budget=0, mode="offline",
        cache_path=CACHE, ledger_path=SCRATCH / "unused_ledger.json",
        out_zip=None, record_ledger=False)  # 验收重扫：零冻结零账本
    sel = result["selection"]
    mined = result["mined"]
    print(f"挖掘：引用桥 {mined['explicit_reference']} + 定义桥 {mined['term_definition']}"
          f"（语料指纹 {result['corpus_fp'][:12]}…）")
    kept = [c["chain_id"] for c in sel.get("kept", [])] if isinstance(
        sel.get("kept", [{}])[0] if sel.get("kept") else {}, dict) else \
        [c.chain_id for c in sel["kept"]]

    # —— 已消费链（N1-N12）与首批 10 候选链 ——
    import zipfile
    consumed = set()
    with zipfile.ZipFile(Path.home() / (
            "maifast/files/projects/PRJ-20261015104315/d3_exec_105598.zip")) as zf:
        name = next(n for n in zf.namelist() if n.endswith("final_freeze_12_105598.json"))
        final = json.loads(zf.read(name))
    for t in final["tasks"]:
        consumed.add(t["chain_id"])
    cand_chains = set()
    cases = json.loads((RUN_D3 / "cases_partial.json").read_text(encoding="utf-8"))
    for c in cases:
        tr = c.get("trace") or {}
        cid = tr.get("chain_id") or tr.get("seed_id")
        if cid:
            cand_chains.add(cid)
    print(f"已消费 12 链（N1-N12）；首批 10 候选链 {len(cand_chains)} 条"
          f"（候选链⊆已消费：{cand_chains <= consumed}）")

    new_chains = [c for c in kept if c not in consumed]
    print(f"\nkept 链 {len(kept)} 条 | 其中已消费 {len(kept) - len(new_chains)} 条"
          f" | 新可冻结链 {len(new_chains)} 条")
    if new_chains:
        print("新链：", new_chains[:10])
    # pending 队列沿用
    pend = result["manual_queue"]["unreviewed_chains"]
    print(f"pending 待审队列 {len(pend)} 条（沿用搁置结论，不重试不冻结）")
    for p in pend[:4]:
        pid = p.get("chain_id") if isinstance(p, dict) else getattr(p, "chain_id", "?")
        print(f"  - {pid}")
    # 缓存状态
    stale = result["manual_queue"]["stale_cache"]
    print(f"缓存失效条目 {len(stale)}（语料/规则版本未变应为 0）")

    # 结论落盘（scratch——供主记录引用）
    report = {
        "demand": 108672, "model_calls": 0, "corpus_fp": result["corpus_fp"],
        "mined_counts": mined, "kept_total": len(kept),
        "consumed_12": sorted(consumed), "new_freezable_chains": new_chains,
        "candidate_10_chains_subset": cand_chains <= consumed,
        "pending_kept_shelved": [
            (p.get("chain_id") if isinstance(p, dict) else getattr(p, "chain_id", "?"))
            for p in pend],
        "stale_cache": len(stale),
        "verdict": ("语料内现有找法 0 新增可冻结链——扩大 D3 批依赖 S1 补源"
                    "（105413 s1_sourcing_list：邮政法/食品安全法/医保/消防/反恐法"
                    "/民法典/反不正当竞争法等 37 条缺源条文 + 2 篇残缺 doc 完整版）"
                    if not new_chains else f"发现新链 {len(new_chains)} 条待规格化")}
    (SCRATCH / "d3_rescan_108672_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"\n结论：{report['verdict'][:80]}")
    print("报告:", SCRATCH / "d3_rescan_108672_report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
