# -*- coding: utf-8 -*-
"""109631：QA-D1 补源清单（向 S1 提出的种子需求，零模型调用）。

- 缺口：109616 修订净缺口 245 − 本轮补产 7（QAD1-0256..0262）= 238；
- 已耗面实测：登记根 trace 去重 80 + 103965 输入组 35 = 115（交集 0）；
  盘面 seed_queue 全量 148 行（池内 38 副本另存交付包）；
- 需求量：按历史接收率 ≥0.85（108836：35→34；103965：35→35 终态），
  238/0.85≈280，取 280 颗（含损耗余量，不分批亦可两批各 140）；
- 领域/chunk 绑定/去重要求按现行 seed_queue 行结构列明。
"""
from __future__ import annotations

import json
from pathlib import Path

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
OUT = C / "customer-private/D1补源清单_给S1_109631.json"
ROOT = Path.home() / "maifast/private_corpora"


def main() -> int:
    # 已耗面实测（可复核）
    reg = ROOT / "registry_qad1/unified_registry/candidates.jsonl"
    trace_seeds = set()
    for line in reg.read_text(encoding="utf-8").splitlines():
        if line.strip():
            t = json.loads(line).get("trace") or {}
            if t.get("seed_id"):
                trace_seeds.add(t["seed_id"])
    q_ids, doc_first = set(), set()
    for q in ROOT.glob("**/seed_queue.jsonl"):
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                q_ids.add(r["seed_id"])
                for c in (r.get("chunk_ids") or []):
                    doc_first.add(c.split("#")[0] + "#" + c.split("#")[-1]
                                  if "#" in c else c)
    consumed = trace_seeds | (q_ids & {f"D1R103965-S{n:03d}" for n in range(1, 36)})
    request = {
        "schema_version": "d1-seed-request/1", "demand": 109631,
        "to": "S1（语料与种子供应）", "model_calls": 0,
        "gap_basis": "109616 修订净缺口 245 − 109631 补产 7 = 238",
        "seed_quantity": {
            "needed_accepted_cases": 238,
            "assumed_accept_rate": ">=0.85（历史：108836 35→34；103965 35→35 终态）",
            "request_seeds": 280,
            "delivery": "可一次或分两批各 140；每批附 seed_queue.jsonl 增量行",
        },
        "domain_mix": {
            "insurance": 168,
            "ecommerce": 14, "finance": 14, "research": 14, "mobility": 14,
            "education": 10, "it": 10, "enterprise_mgmt": 10,
            "manufacturing": 10, "healthcare": 12,
            "note": "延续现行池内/103965 分布（insurance 为主 ~60%，其余"
                    "九域均衡）；数量可按 S1 现货 ±10% 调整，总额不低于 262",
        },
        "chunk_binding_requirements": {
            "row_schema": "seed_id / chunk_ids / target_datasets / domain / "
                          "track / quality_score（与现行 seed_queue.jsonl 同构）",
            "same_document_chunks": "每颗 seed 的 chunk_ids 必须来自同一 S1 "
                                    "现行版文档（版本账感知口径），连续 5–11 "
                                    "chunks（池内样例 11），保证 keep 3–6 "
                                    "chunks 的候选空间",
            "target_datasets": "含 QA-D1（可与 QA-D3/QA-D5 复用同一颗）",
            "track": "PRIVATE 为主（池内 36/38）",
            "quality_score": ">=0.5（池内实测 0.52–0.70）",
        },
        "dedup_requirements": {
            "against_consumed": "新 seed 不得与已耗 115 颗（登记根 trace 80 + "
                                "103965 输入组 35，交集 0）在 (doc_id, 知识点)"
                                "层面重复；同 doc 不同知识域 chunk 段可放行",
            "against_queue_pool": "与盘面 seed_queue 全量 148 行做 doc#chunk "
                                  "级对撞，重复行剔除",
            "hint_field": "如可行，行内附 kp 摘要/主题短语，便于 (doc_id, kp) "
                          "精确去重",
        },
        "verification_on_receipt": "收到后按 103965 流程建独立输入组：est 门、"
                                   "指纹冻结、统一编号（下一号 QAD1-0263）、"
                                   "独立账本，等单独授权执行",
        "consumed_evidence": {
            "registry_trace_unique_seeds": len(trace_seeds),
            "queue_rows_on_disk": len(q_ids),
            "consumed_union": len(consumed),
            "note": "109616 台账暂记 113；实测并集 114（登记根含 seed_id "
                    "的 79 + 103965 输入组 35，交集 0；另有 1 行仅 run_id "
                    "回退无 seed_id 不计）。口径差 1 不影响 280 颗需求量",
        },
    }
    OUT.write_text(json.dumps(request, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    print(f"D1 补源清单：{OUT.name}｜需求 280 颗（覆盖缺口 238）｜"
          f"已耗并集 {len(consumed)}｜盘面队列 {len(q_ids)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
