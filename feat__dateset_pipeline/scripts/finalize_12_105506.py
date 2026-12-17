# -*- coding: utf-8 -*-
"""105506：12 道可冻结规格的最终冻结清单、指纹、逐项估算与整批硬上限。

零模型调用（纯离线汇总）。数据来源全部复用已核产出：
- 规格：d3_rescan_105341_specs.zip（N1-N3）+ d3_105439_specs8.zip（N4-N10）
  + d3_batch_105446_specs.zip（N11-N12，含 105446 默认入口验收报告）；
- 判定缓存：gen_run/d3_pipeline_105440/chain_cache_v1.json（81 条）；
- 成本口径：99813 D3 四题 provider_calls.jsonl 实测（每题 1 次调用、
  glm-5.3、total_tokens 1434-1753、均值 1609）。

等待用户确认后才按本清单启动 online 生成；K8/K9 两条待审单列不进清单；
T5/T7 沿用搁置；s1_first_batch_105439.zip 留档不转陈宇。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    D3_MINING_PIPELINE_VERSION,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    QAD3_PIPELINE_VERSION,
    canonical_json_digest,
    corpus_fingerprint,
    per_doc_fingerprints,
    verify_zip_sha256sums,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
OUT_ZIP = ROOT / "d3_final_12_105506.zip"

#: 逐题指纹字段（canonical 口径与 105440 canonical_json_digest 一致；记录在案供复算）
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")

#: 99813 D3 实测（T1-T4 provider_calls.jsonl provider_report.usage）
HIST = {"calls_per_task": 1, "model": "glm-5.3",
        "tokens_per_task": [1528, 1720, 1753, 1434], "tasks": 4}
AVG_TOKENS = round(sum(HIST["tokens_per_task"]) / HIST["tasks"])  # 1609
#: 单题调用上限（1 首轮 + 2 重试：parse/evidence/结构核对失败或 S3 修订重生成）
MAX_CALLS_PER_TASK = 3
N_TASKS = 12
BATCH_CALLS_CAP = N_TASKS * MAX_CALLS_PER_TASK                  # 36
BATCH_TOKENS_CAP = BATCH_CALLS_CAP * 1650                       # ~59,400 → 60,000 硬顶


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


def doc_title(docs: dict[str, str], doc_id: str) -> str:
    """从 doc 首部提取正式文名（N1-N3 为 105341 规格，无 formal_identity 字段）。"""
    head = docs.get(doc_id, "")[:400]
    m = re.search(r"《([^《》]{4,40})》", head)
    if m:
        return f"《{m.group(1)}》"
    line = head.splitlines()[0].strip() if head else ""
    return line[:30] or doc_id


def load_specs() -> list[dict]:
    specs: list[dict] = []
    with zipfile.ZipFile(ROOT / "d3_rescan_105341_specs.zip") as zf:
        specs.extend(json.loads(zf.read("d3_rescan_105341_specs.json"))["frozen_tasks"])
    with zipfile.ZipFile(ROOT / "d3_105439_specs8.zip") as zf:
        specs.extend(json.loads(zf.read("d3_105439_specs8.json"))["tasks"])
    with zipfile.ZipFile(ROOT / "d3_batch_105446_specs.zip") as zf:
        specs.extend(json.loads(zf.read("new_specs_105446.json"))["tasks"])
        # 冻结名单与 105446 默认入口验收一致
        rep = json.loads(zf.read("pipeline_report.json"))
        assert [f["task_id"] for f in rep["frozen"]["frozen"]] == \
            [f"N{i}" for i in range(1, 13)]
    assert len(specs) == 12, len(specs)
    return specs


def main() -> None:
    docs = load_docs()
    doc_fps = per_doc_fingerprints(docs)
    specs = load_specs()

    tasks = []
    for s in specs:
        digest = canonical_json_digest(s, DIGEST_FIELDS)
        # 复算自检：键序无关、同输入必同摘要
        assert digest == canonical_json_digest(
            {k: s[k] for k in reversed(DIGEST_FIELDS)}, tuple(reversed(DIGEST_FIELDS)))
        fi = s.get("formal_identity") or {}
        tasks.append({
            "task_id": s["task_id"],
            "chain_id": s["chain_id"],
            "question": s["question"],
            "bridge": s["chain"].get("bridge_source", ""),
            "doc_a": {"id": s["doc_a_id"], "sha256_16": doc_fps.get(s["doc_a_id"], ""),
                      "formal": fi.get("a") or doc_title(docs, s["doc_a_id"])},
            "doc_b": {"id": s["doc_b_id"], "sha256_16": doc_fps.get(s["doc_b_id"], ""),
                      "formal": fi.get("b") or doc_title(docs, s["doc_b_id"])},
            "gates": {"pre_freeze": "pass（P1-P6 程序全过，105446 默认入口验收）",
                      "manual": f"{s['manual_review']['verdict']}（{s['manual_review']['reason'][:40]}）",
                      "variant_register": s.get("variant_register", "") or "无"},
            "canonical_digest": {"algorithm": "sha256(sort_keys+紧凑JSON of DIGEST_FIELDS)",
                                 "fields": list(DIGEST_FIELDS), "digest": digest},
            "estimate": {"calls_planned": HIST["calls_per_task"],
                         "calls_cap": MAX_CALLS_PER_TASK,
                         "tokens_est": AVG_TOKENS},
        })

    plan_tokens = sum(t["estimate"]["calls_planned"] * t["estimate"]["tokens_est"]
                      for t in tasks)
    report = {
        "demand": 105506,
        "version": f"{QAD3_PIPELINE_VERSION} + {D3_MINING_PIPELINE_VERSION}",
        "basis": "105341/105439/105446 已核规格与判定直接复用；零模型调用汇总；"
                 "N1-N3（105341 规格，无 formal_identity 字段）正式文名由语料 doc 首部《》名补全",
        "final_freeze_list": tasks,
        "independent_chains": 12,
        "corpus_fingerprint": {"algorithm": "sha256 over sorted per-doc digests",
                               "docs": len(docs), "digest": corpus_fingerprint(docs)},
        "review_cache": {"path": "gen_run/d3_pipeline_105440/chain_cache_v1.json",
                         "entries": 81, "keep": 12, "variant": 11,
                         "reject": 56, "pending": 2},
        "cost_estimate": {
            "basis": "99813 D3 T1-T4 实测：每题 1 次 provider call、glm-5.3、"
                     "total_tokens 1434/1528/1720/1753（均值 1609）；程序核对与"
                     "ZIP 复验零调用",
            "per_task": {"planned": f"{HIST['calls_per_task']} 次调用 ≈ {AVG_TOKENS} tokens",
                         "cap": f"{MAX_CALLS_PER_TASK} 次调用（1 首轮+2 重试）"},
            "batch_planned": {"calls": N_TASKS, "tokens": plan_tokens},
            "batch_hard_cap": {"calls": BATCH_CALLS_CAP,
                               "tokens_cap": 60000,
                               "rule": [
                                   f"单题连续 {MAX_CALLS_PER_TASK} 次失败即停该题，转人工/退回，不再消耗",
                                   f"整批累计 {BATCH_CALLS_CAP} 次调用或 60,000 tokens 任一触顶即熔断停批",
                                   "身份守卫：model_reported ≠ glm-5.3 即该次失败留痕，不组装候选",
                                   "重试仅限 parse_failed/evidence_not_found/structural_check_failed "
                                   "三类程序性失败与 S3 修订重生成",
                               ]},
        },
        "pending_review": [
            {"id": "K8", "chain_id": "REF|998e9da1|938dd40d|第五十六条",
             "why": "消保法 56 条(八)项语料缺行（(七)直接跳(九)）——规格已就绪，"
                    "S1 修复该 doc 后重查受影响判定即可 +1 题 +1 独立链",
             "status": "待审（语料缺陷，非法律判断）"},
            {"id": "K9", "chain_id": "REF|cdb72dec|c3cf1c13|第五十条",
             "why": "消保条例 50 条一款为封闭列举（条例 10-21 条），直播办法 18 条"
                    "提供信息义务不在列举内——规章扩展条例封闭列举的效力待确认",
             "status": "待审（法律判断，确认后可入规格）"},
        ],
        "shelved": {"T5": "105341 起搁置，沿用", "T7": "105341 起搁置，沿用"},
        "sourcing_list": "s1_first_batch_105439.zip 留档（37 项+K8 修复），本轮不转陈宇",
        "next": "等用户确认本清单与硬上限后，按 105506 授权启动 online 生成（12 题按序、逐题熔断）",
        "not_run": ["模型调用（本轮零调用，等确认）"],
    }

    members = {"final_freeze_12_105506.json": json.dumps(report, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []

    print(f"最终冻结清单: {len(tasks)} 题 / 独立规则链 {report['independent_chains']}")
    for t in tasks:
        print(f"  {t['task_id']}  {t['canonical_digest']['digest'][:16]}…  "
              f"{t['chain_id']}  A={t['doc_a']['formal'][:18]}")
    print(f"\n语料指纹: {report['corpus_fingerprint']['digest'][:16]}…（857 docs）")
    print(f"逐项估算: 每题 1 次调用 ≈ {AVG_TOKENS} tokens（99813 实测均值）")
    print(f"计划: {N_TASKS} 次调用 / ~{plan_tokens} tokens | "
          f"硬上限: {BATCH_CALLS_CAP} 次调用 / 60,000 tokens（单题 3 次熔断）")
    print(f"待审单列: K8（语料缺行）、K9（扩展效力）| T5/T7 搁置 | 补源清单留档")
    print(f"交付包: {OUT_ZIP.name} sha256="
          f"{hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}… SUMS 复验零问题")
    print("零模型调用；等确认后启动。")


if __name__ == "__main__":
    main()
