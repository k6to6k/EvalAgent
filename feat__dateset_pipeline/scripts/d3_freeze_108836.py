# -*- coding: utf-8 -*-
"""108836：QA-D3 S1 新材料待核链程序门核查与冻结（零模型调用）。

输入面（108767 盘点口径复现，本轮重挖复核）：
- 语料 = 旧 857 docs（customer-private gen_run v2_input_97777 +
  batch_input_96257）+ S1 净新增 166 docs（文本级去重；保险 11-25/12-07
  取 12-07 重标版；同 doc_id 不同文本的版本冲突不静默替换——搁置另册）；
- 链池 = mine_explicit_reference_chains + mine_term_definition_chains
  （重挖复核 317 + 1296）；
- 待核面 = 无人工判定且涉及新 docs 的 pending 候选链（复核 305）。

程序门（pre_freeze_checks，105341/105439/105446 演进版）：
- P1/P1b 两跳必要性（两侧全文消融单篇自足检测——hard 拦）；
- P3 桥接与证据完整性（a_criterion/b_consume 逐字∈原文）；
- P4 主体/地域对齐、P5 边界适用依据、P6 事件时点相容；
- P2 题面泄露：题面未撰写，留待任务构造后复检（冻结件注明）。

冻结口径（108836 指示）：305 条待核链中程序门全 pass 的独立链冻结
（RuleChainRegistry 主链唯一；manual keep 判定由 108836 明示以程序门
结果替代——P4-manual 21 条与 hard 拒 26 条不冻结）。

预算口径（105312/105598）：cpt=1.633 / margin 5% / max_tokens 8192；
链级估算（题面与任务规格在授权执行前构造；骨架 1650 chars 由 105598
实测 prompt 2494~2670 chars 校准 + 两跳证据窗）。

产出：项目根 d3_freeze_108836.zip（deterministic，无时间戳）。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    BridgeChain, RuleChainRegistry, pre_freeze_checks,
    mine_explicit_reference_chains, mine_term_definition_chains)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    ChainReviewCache, corpus_fingerprint, per_doc_fingerprints)

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = CWD / "customer-private"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
CACHE = CP / "gen_run/d3_pipeline_105440/chain_cache_v1.json"

CHARS_PER_TOKEN = 1.633   # 99433 已验证 D3 批口径
MARGIN_RATIO = 0.05
MAX_TOKENS = 8192
SKELETON_CHARS = 1650     # 105598 实测 prompt 2494~2670 chars 校准骨架
WIN_BEFORE, WIN_AFTER, WIN_CAP = 200, 400, 900


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def load_corpus() -> tuple[dict[str, str], set[str], list[dict], list[str]]:
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for r in jl(cf):
            docs.setdefault(r["doc_id"], "")
            docs[r["doc_id"]] += r.get("text") or ""
    old_ids = set(docs)

    assert sha_b(S1_ZIP.read_bytes()) == S1_ZIP_SHA, "S1 包 SHA 不符"
    with zipfile.ZipFile(S1_ZIP) as zf:
        batches = sorted({n.split("/")[1] for n in zf.namelist()
                          if n.startswith("corpus_pool/B-")})
        per_batch_chunks: dict[str, list[dict]] = {}
        for b in batches:
            per_batch_chunks[b] = [json.loads(x) for x in
                                   zf.read(f"corpus_pool/{b}/corpus.jsonl")
                                   .decode("utf-8").splitlines() if x.strip()]
    new_ids: set[str] = set()
    ins_dropped: list[str] = []
    collisions: list[dict] = []
    seen_text: set[str] = set()
    old_shas = {sha(t) for t in docs.values()}  # 旧语料全文指纹（重交付去重基线）
    for b in batches:
        by_doc: dict[str, list[dict]] = {}
        for c in per_batch_chunks[b]:
            by_doc.setdefault(c["doc_id"], []).append(c)
        for did, cs in by_doc.items():
            cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
            text = "".join(c.get("text") or "" for c in cs)
            if sha(text) in old_shas:
                continue  # 旧语料已有同文本 doc（不同 chunking 的重交付）
            if sha(text) in seen_text:
                continue
            if b == "B-2026-11-25":  # 保险重标取 12-07 版
                ins_dropped.append(did)
                continue
            if did in old_ids:
                # 同 doc_id 不同文本（旧文档的新版本）——不静默替换旧语料
                collisions.append({"batch": b, "doc_id": did})
                continue
            seen_text.add(sha(text))
            docs[did] = text
            new_ids.add(did)
    return docs, new_ids, collisions, ins_dropped


def excerpt(doc_text: str, span: str) -> str:
    i = doc_text.find(span)
    if i < 0:
        return span
    return doc_text[max(0, i - WIN_BEFORE):i + len(span) + WIN_AFTER][:WIN_CAP]


def main() -> int:
    docs, new_ids, collisions, ins_dropped = load_corpus()
    print(f"语料：旧 857 + S1 净新增 {len(new_ids)} = {len(docs)} docs"
          f"（保险 11-25 剔除 {len(ins_dropped)} 重标；doc_id 版本冲突搁置 "
          f"{len(collisions)}）")
    assert len(docs) == 1023, f"语料应为 1023 docs，实际 {len(docs)}"

    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    print(f"链池：explicit_reference {len(ref_chains)} + term_definition "
          f"{len(def_chains)}（108767 回执 317+1296）")
    assert (len(ref_chains), len(def_chains)) == (317, 1296)

    cache = ChainReviewCache(CACHE)
    doc_fps = per_doc_fingerprints(docs)
    pending_new = []
    for c in ref_chains + def_chains:
        entry = cache.lookup(c, doc_fps)
        if entry is not None:
            continue  # 已有人工判定（keep/reject/variant）——沿用
        if (c.a_doc_id in new_ids) or (c.b_doc_id in new_ids):
            pending_new.append(c)
    print(f"涉及新 docs 的 pending 候选链 {len(pending_new)}（108836 待核面 305）")
    assert len(pending_new) == 305

    registry = RuleChainRegistry()
    frozen, rejected, manual = [], [], []
    for c in sorted(pending_new, key=lambda x: (x.bridge_source, x.chain_id)):
        task = {
            "task_id": c.chain_id, "question": "",
            "doc_a_id": c.a_doc_id, "doc_b_id": c.b_doc_id,
            "hop1": {"evidence_span": c.a_criterion, "step_result": c.a_yields,
                     "sub_question": ""},
            "hop2": {"evidence_span": c.b_consume, "step_result": "",
                     "sub_question": ""},
            "bridge_anchor": [c.bridge_key] if c.bridge_key
                              and len(c.bridge_key) <= 24 else [],
            "hop2_consumption": c.b_consume,
            "chain": dataclasses.asdict(c)}
        pre = pre_freeze_checks(task, docs)
        base = {"chain_id": c.chain_id, "bridge_source": c.bridge_source,
                "bridge_key": c.bridge_key,
                "a_doc_id": c.a_doc_id, "b_doc_id": c.b_doc_id,
                "a_is_new": c.a_doc_id in new_ids, "b_is_new": c.b_doc_id in new_ids}
        if pre["verdict"] == "pass":
            try:
                registry.register(c)
            except ValueError:
                rejected.append({**base, "verdict": "registry_conflict"})
                continue
            hop1_ev = excerpt(docs[c.a_doc_id], c.a_criterion)
            hop2_ev = excerpt(docs[c.b_doc_id], c.b_consume)
            est_chars = SKELETON_CHARS + len(hop1_ev) + len(hop2_ev)
            est = math.ceil(est_chars / CHARS_PER_TOKEN)
            margin = max(1, math.ceil(est * MARGIN_RATIO))
            frozen.append({
                **base, "a_yields": c.a_yields, "a_criterion": c.a_criterion,
                "b_consume": c.b_consume,
                "hop1_excerpt": hop1_ev, "hop2_excerpt": hop2_ev,
                "est_basis": {"skeleton_chars": SKELETON_CHARS,
                              "hop1_excerpt_chars": len(hop1_ev),
                              "hop2_excerpt_chars": len(hop2_ev),
                              "prompt_chars_estimate": est_chars},
                "est_input_tokens": est, "margin_tokens": margin,
                "budget_total": est + MAX_TOKENS + margin,
                "gates": "P1/P1b/P3/P4/P5/P6 程序门全 pass（P2 留待题面撰写后复检）"})
        elif pre["verdict"] == "manual":
            manual.append({**base, "soft": [f"{i['gate']}: {i['reason'][:60]}"
                                            for i in pre["soft"]]})
        else:
            rejected.append({**base, "hard": [f"{i['gate']}: {i['reason'][:60]}"
                                              for i in pre["hard"]]})

    n = len(frozen)
    est_sum = sum(t["est_input_tokens"] for t in frozen)
    budget_sum = sum(t["budget_total"] for t in frozen)
    independent = registry.independent_chain_count()
    assert independent == n, f"独立链 {independent} ≠ 冻结 {n}"
    print(f"程序门：pass {n}（独立链）/ manual {len(manual)} / reject+冲突 "
          f"{len(rejected)} | Σest={est_sum:,} Σbudget={budget_sum:,}")

    manifest = {
        "schema_version": "qad3-108836-frozen/1", "demand": 108836,
        "pack_version": "deterministic-1",
        "corpus": {"old_docs": 857, "s1_net_new_docs": len(new_ids),
                   "total": len(docs), "corpus_fingerprint": corpus_fingerprint(docs),
                   "s1_package_sha256": S1_ZIP_SHA,
                   "insurance_1125_dropped": len(ins_dropped),
                   "doc_id_version_collisions_shelved": len(collisions),
                   "collision_list": collisions[:20]},
        "mining": {"explicit_reference": len(ref_chains),
                   "term_definition": len(def_chains),
                   "pending_involving_new_docs": len(pending_new)},
        "gate_basis": {
            "checks": "P1/P1b 两跳必要性（两侧全文消融）、P3 证据逐字（桥接与"
                      "证据完整性）、P4 主体/地域、P5 边界依据、P6 时点相容"
                      "（pre_freeze_checks 105341/105439/105446 演进版）",
            "manual_gate_deviation": "105446 口径要求程序 pass + 人工 keep 判定；"
                                     "108836 明示『有多少独立链通过就冻结多少』——"
                                     "本批以程序门结果替代人工 keep 判定，S3 审阅"
                                     "可整链驳回",
            "not_frozen": {"p4_manual_pending_human": len(manual),
                           "hard_rejected": len(rejected) - (
                               1 if any(r.get("verdict") == "registry_conflict"
                                        for r in rejected) else 0)},
            "p2_note": "题面未撰写——P2 题面泄露检查在授权执行前的任务构造环节复检"},
        "budget": {
            "formula": f"est=ceil(prompt_chars_estimate/{CHARS_PER_TOKEN})"
                       f"（105312/99433 D3 批口径）；margin=ceil(est×{MARGIN_RATIO})；"
                       f"total=est+{MAX_TOKENS}+margin",
            "estimate_basis": f"链级估算：骨架 {SKELETON_CHARS} chars"
                              f"（105598 实测 12 任务 prompt 2494~2670 chars 校准）"
                              f"+ 两跳证据窗（±{WIN_BEFORE}/+{WIN_AFTER}，cap {WIN_CAP}）",
            "chains": n, "est_input_tokens_total": est_sum,
            "budget_total_sum": budget_sum,
            "execution_cap_suggestion": f"Σbudget={budget_sum}；"
                                        f"硬上限建议 {budget_sum + 1}（前瞻门=cap 拦）"},
        "authorization": {
            "status": "仅离线冻结——等 108836 后明确授权执行（题面构造+调用均未发生）",
            "materials": "旧 857 授权语料 + S1 净新增 166 docs（INTERNAL/PRIVATE，"
                         "不出库）",
            "per_task": "每链一次，零自动补试"},
        "numbering": "登记根 QAD3-0001~0028 已占（首批 10 候选+N1~N12）；"
                     "新候选题号在授权执行时按登记根复扫分配",
        "model_calls": 0,
        "tasks": frozen}
    members = {
        "d3_freeze_108836_manifest.json": json.dumps(manifest, ensure_ascii=False,
                                                     indent=1),
        "d3_freeze_108836_chains_detail.json": json.dumps(
            {"count": n, "frozen": frozen, "p4_manual": manual,
             "hard_rejected": rejected}, ensure_ascii=False, indent=1)}
    freeze_zip = CWD / "d3_freeze_108836.zip"
    freeze_zip.write_bytes(b"")
    with zipfile.ZipFile(freeze_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    with zipfile.ZipFile(freeze_zip) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
        m2 = json.loads(zf.read("d3_freeze_108836_manifest.json"))
        assert len(m2["tasks"]) == n
    print(f"冻结包：{freeze_zip} sha256={sha_b(freeze_zip.read_bytes())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
