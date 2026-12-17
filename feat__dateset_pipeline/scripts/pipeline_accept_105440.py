# -*- coding: utf-8 -*-
"""105440 验收：默认入口 run_qad3_pipeline 用真实案例回归（零模型调用）。

验收矩阵：
A. 回放层回归——105338/105341 反例 6 题（民航四题 P1 / T6 P5 / T8 P6）在
   冻结前检查层拦住；105341 正例 3 题（D3-0014/0015/0017）保留；
B. 默认入口回归——历史判定注入缓存种子（105341 keep3+variant12+reject、
   105413 keep8+reject15+variant3、K8 pending-语料缺陷）→ run_qad3_pipeline
   offline：独立链先行、N1-N10 十题过双门冻结、K8 因语料缺陷 P3 拦截、
   失效重查（语料指纹变化→stale→受影响链回待审）；
C. S3 反馈纳入——103909 复核记录归类（同 code 先公共入口）；
D. D1 通用检查核对——103909/103948/103965 三批交付路径：
   SHA256SUMS 复验、0147 r2/r3 canonical digest 复算、103965 presubmit/
   quota/request 留痕、103948 真实入口验证/门禁台账存在；
E. 批次账本离线基线——99813（D3 四题）与 103909（D1 十二题）的历史送审
   与调用留痕统计；实际接受率/人工耗时待授权批次记录。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    D3_MINING_PIPELINE_VERSION,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    GATE_INVENTORY,
    QAD3_PIPELINE_VERSION,
    BatchLedger,
    BatchRecord,
    ChainReviewCache,
    classify_s3_feedback,
    corpus_fingerprint,
    per_doc_fingerprints,
    recompute_unit_digest,
    verify_zip_sha256sums,
    run_qad3_pipeline,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
RUN_DIR = CP / "gen_run/d3_pipeline_105440"
CACHE_PATH = RUN_DIR / "chain_cache_v1.json"
LEDGER_PATH = RUN_DIR / "batch_ledger.json"
OUT_ZIP = ROOT / "d3_pipeline_accept_105440.zip"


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


def load_audit_tables():
    """复用 105413 审计脚本的人工判定登记表（不重复维护两份）。"""
    spec = importlib.util.spec_from_file_location(
        "d3_gap_audit_105413", REPO / "scripts/d3_gap_audit_105413.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed_cache(docs: dict[str, str]) -> ChainReviewCache:
    """缓存种子：105341/105413/105439 人工判定 → 当前代码链对象（fingerprint
    现算保证与 d3_mining 版本自洽）。K8 登记 pending（语料缺陷待修复）。"""
    audit = load_audit_tables()
    cache = ChainReviewCache(CACHE_PATH)
    from openkb_eval.datasets.builder.s2_generate.d3_mining import (
        mine_explicit_reference_chains, mine_term_definition_chains)
    chains = (mine_explicit_reference_chains(docs)
              + mine_term_definition_chains(docs))
    verdict_of: dict[str, str] = {}
    for cid in audit.KEEP + list(audit.REVIEW_105413_KEEP):
        verdict_of[cid] = "keep"
    for cid in audit.VARIANTS:
        verdict_of.setdefault(cid, "variant")
    for cid in (audit.REJECT_A_SELF + audit.REJECT_B_SELF + audit.REJECT_VERSION
                + audit.REJECT_NOT_NORM + list(audit.REVIEW_105413_REJECT)):
        verdict_of.setdefault(cid, "reject")
    verdict_of["REF|998e9da1|938dd40d|第五十六条"] = "pending"  # K8 语料缺陷（105439）
    seeded = 0
    doc_fps = per_doc_fingerprints(docs)
    for chain in chains:
        v = verdict_of.get(chain.chain_id)
        if v:
            cache.put(chain, doc_fps, v,
                      reasons=[f"历史判定（105341/105413/105439 复核）"],
                      reviewed_at="105439")
            seeded += 1
    cache.save()
    print(f"缓存种子: {seeded} 条判定（keep {sum(1 for e in cache.entries.values() if e.verdict == 'keep')} / "
          f"variant {sum(1 for e in cache.entries.values() if e.verdict == 'variant')} / "
          f"reject {sum(1 for e in cache.entries.values() if e.verdict == 'reject')} / "
          f"pending {sum(1 for e in cache.entries.values() if e.verdict == 'pending')}）")
    return cache


def load_specs_from_history() -> list[dict]:
    """从 105341/105439 规格包加载 N1-N10 十题规格（含 chain_id、manual_review）。"""
    specs: list[dict] = []
    with zipfile.ZipFile(ROOT / "d3_rescan_105341_specs.zip") as zf:
        s341 = json.loads(zf.read("d3_rescan_105341_specs.json"))
    for t in s341["frozen_tasks"]:
        specs.append(t)
    with zipfile.ZipFile(ROOT / "d3_105439_specs8.zip") as zf:
        s539 = json.loads(zf.read("d3_105439_specs8.json"))
    specs.extend(s539["tasks"])
    assert len(specs) == 10, f"历史规格加载异常: {len(specs)}"
    return specs


def main() -> None:
    print(f"{QAD3_PIPELINE_VERSION} / d3_mining {D3_MINING_PIPELINE_VERSION}（零模型调用）")
    docs = load_docs()
    RUN_DIR.mkdir(parents=True, exist_ok=True)

    # —— A. 回放层回归（105338/105341 真实案例：反例拦在冻结前检查层） ——
    print("\n== A. 回放层回归 ==")
    r = subprocess.run([sys.executable, str(REPO / "scripts/d3_replay_105341.py")],
                       capture_output=True, text=True, check=True)
    assert "负例 6/6 全部拦截" in r.stdout and "正例 3/3 全部保留" in r.stdout
    print("105341 回放: 负例 6/6 拦截（P1×4/P5/P6 冻结前层）、正例 3/3 保留 ✓")

    # —— B. 默认入口回归 ——
    print("\n== B. 默认入口回归 ==")
    cache = seed_cache(docs)
    specs = load_specs_from_history()

    def provider(kept_chains) -> list[dict]:
        kept_ids = {c.chain_id for c in kept_chains}
        return [s for s in specs if s.get("chain_id") in kept_ids]

    report = run_qad3_pipeline(docs, target_n=20, budget=20573, mode="offline",
                               cache_path=CACHE_PATH, ledger_path=LEDGER_PATH,
                               out_zip=OUT_ZIP, specs_provider=provider)
    frozen_ids = [f["task_id"] for f in report["frozen"]["frozen"]]
    assert frozen_ids == [f"N{i}" for i in range(1, 11)], frozen_ids
    print(f"独立链先行: keep {len(report['selection']['kept'])} | 目标 20 → 缺口 "
          f"{report['selection']['shortfall']}")
    print(f"冻结 10 题（N1-N10）| 淘汰 {len(report['frozen']['eliminated'])} 条规格"
          f"（K8 语料缺陷 P3 拦截不在规格内）")
    assert report["zip"]["verify_issues"] == [], report["zip"]
    print(f"ZIP 复验: sha256={report['zip']['sha256'][:16]}… SHA256SUMS 零问题 ✓")

    # 失效重查（双向验证）：无关 doc 变化 → 判定沿用；链依赖 doc 变化 → 仅该链 stale 回待审
    docs_unrelated = dict(docs)
    ku = sorted(docs_unrelated)[0]
    docs_unrelated[ku] += "\n（无关语料注入）"
    rep_u = run_qad3_pipeline(docs_unrelated, target_n=20, budget=20573,
                              mode="offline", cache_path=CACHE_PATH,
                              specs_provider=provider)
    assert len(rep_u["frozen"]["frozen"]) == 10 and not rep_u["manual_queue"]["stale_cache"]
    print("失效重查(无关 doc 变化): 判定全部沿用、10 题照常冻结、零 stale ✓")
    docs_dep = dict(docs)
    kd = next(d for d in docs_dep if "ae61ac" in d)  # 药品管理法（K1-K5 链依赖）
    docs_dep[kd] += "\n（依赖语料变化注入）"
    rep_d = run_qad3_pipeline(docs_dep, target_n=20, budget=20573, mode="offline",
                              cache_path=CACHE_PATH, specs_provider=provider)
    stale_n = len(rep_d["manual_queue"]["stale_cache"])
    pending_recheck = sum(1 for p in rep_d["selection"]["pending"]
                          if "失效待重查" in p["why"])
    assert stale_n >= 5 and pending_recheck >= 5, (stale_n, pending_recheck)
    assert len(rep_d["frozen"]["frozen"]) == 5  # 药品族 5 链回待审后不在冻结
    print(f"失效重查(依赖 doc 变化): 缓存 stale {stale_n} 条（药品族 5 链+其余依赖该 doc 判定）、"
          f"回待审 {pending_recheck} 条、冻结降至 {len(rep_d['frozen']['frozen'])} 题 ✓"
          "（仅受影响部分重查）")

    # —— C. S3 反馈纳入（103909 真实复核记录） ——
    print("\n== C. S3 反馈纳入 ==")
    with zipfile.ZipFile(ROOT / "d1_103909_revision_and_validation.zip") as zf:
        case_status = json.loads(zf.read("case_status_103905.json"))
    records = [{"case_id": c["case_id"], "code": c.get("code") or "ACCEPTED_DIAGNOSTIC_REVISION",
                "severity": c.get("severity", "")}
               for c in case_status["cases"]]
    # r1(103905) 与 r2(105439 复核附件) 的 0147 同为证据覆盖类问题——公共入口归类演示
    records.append({"case_id": "QAD1-0147", "revision": "r2-105439",
                    "code": "EVIDENCE_COVERAGE_INCOMPLETE", "result": "REVISION_REQUIRED"})
    cls = classify_s3_feedback(records)
    common_codes = list(cls["common_entry_first"].keys())
    assert "EVIDENCE_COVERAGE_INCOMPLETE" in common_codes
    print(f"103909+105439 反馈 {len(records)} 条 → 公共入口类 {common_codes}"
          f"（先修公共入口+加回归）、当批 {sum(len(v) for v in cls['per_case'].values())} 条")

    # —— D. D1 通用检查核对（三批交付路径） ——
    print("\n== D. D1 通用检查核对 ==")
    for name in ("d1_103909_revision_and_validation.zip", "d1_103948_status_freeze_prep.zip",
                 "d1_103965_s3_submission.zip"):
        issues = verify_zip_sha256sums(ROOT / name)
        assert issues == [], (name, issues)
        print(f"SHA256SUMS 复验 {name}: 零问题 ✓")
    with zipfile.ZipFile(ROOT / "d1_0147_r3_105439.zip") as zf:
        r3 = json.loads(zf.read("r3_units/QAD1-0147.json"))
    dg = recompute_unit_digest(r3, ("question", "paraphrases", "verification_facts",
                                    "gold_spans", "gold_doc_ids"))
    assert dg == r3["recompute_digest"]["digest"]
    print(f"0147 r3 canonical digest 复算一致（{dg[:16]}…）✓")
    with zipfile.ZipFile(ROOT / "d1_103965_s3_submission.zip") as zf:
        nm = zf.namelist()
        assert "runs/run-103965-N001/presubmit_review.jsonl" in nm
        assert "runs/run-103965-N001/provider_calls.jsonl" in nm
        assert any(n.startswith("runs/run-103965-N001/request_archive/") for n in nm)
    print("103965 生成后核对留痕齐全：presubmit_review / provider_calls / request_archive ✓")
    with zipfile.ZipFile(ROOT / "d1_103948_status_freeze_prep.zip") as zf:
        nm = zf.namelist()
        assert "real_entry_verification_103948.json" in nm
        assert "gate_run_task_ledger.json" in nm
    print("103948 真实入口验证与门禁台账存在 ✓")

    # —— E. 批次账本离线基线 ——
    print("\n== E. 批次账本离线基线 ——")
    ledger = BatchLedger(LEDGER_PATH)
    calls = 0
    for tdir in sorted((CP / "gen_run/batch_exec_99813").glob("T*_QAD3-*")):
        f = tdir / "provider_calls.jsonl"
        if f.exists():
            calls += sum(1 for l in f.read_text(encoding="utf-8").splitlines() if l.strip())
    ledger.record(BatchRecord(
        batch_id="99813-D3-offline-baseline", sent_to_review=4,
        accepted_first_round=0,  # 首轮免修接受 0：0014 r1 审计更正、0015/0017 r2 修订
        cost_per_submittable_task=round(calls / 4, 2), manual_review_minutes=None,
        note="99813 D3 四题：首轮 4 送审、0 题免修接受（0014 经审计更正、0015/0017 "
             f"经 r2 修订后接受）；调用留痕 {calls} 次（含失败重试）；"
             "人工复核耗时无系统记录，待授权批次实测"))
    ledger.record(BatchRecord(
        batch_id="103909-D1-offline-baseline", sent_to_review=12,
        accepted_first_round=11, cost_per_submittable_task=0.0,
        manual_review_minutes=None,
        note="103909 D1 十二题定向复核：11 题诊断性修订接受、1 题（0147）需 r3；"
             "r2 批零模型调用，成本 0；人工复核耗时无系统记录"))
    print(json.dumps(ledger.acceptance_summary(), ensure_ascii=False))
    print("（实际首轮接受率、每题调用成本、人工复核耗时以授权批次实测为准）")

    # —— 待审环节（仍需人工判断） ——
    print("\n== 仍需人工判断的环节 ==")
    for k, v in GATE_INVENTORY.items():
        if v["layer"] == "manual":
            print(f"  - {k}: {v['where']}")

    # 汇总落盘
    print(f"\n验收包: {OUT_ZIP.name} sha256={report['zip']['sha256'][:16]}…")
    print("105440 验收全过：反例拦在最早可判断环节、正例保留、默认入口十题冻结、"
          "缓存失效重查、S3 公共入口归类、D1 三批通用检查、账本离线基线。")


if __name__ == "__main__":
    main()
