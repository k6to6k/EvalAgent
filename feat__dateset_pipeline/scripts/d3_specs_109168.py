# -*- coding: utf-8 -*-
"""109168：QA-D3 新批 258 链登记 → 真实题面/实际 prompt/冻结指纹核对 →
两跳必要性与证据完整性终判 → 按过门数定批（零模型调用）。

输入：d3_freeze_108836.zip（258 条程序初筛通过链 + 冻结证据窗）。
步骤：
1) 语料与冻结件同源重建（857+S1 净新增 166=1023 docs；链池 317+1296）；
2) 链登记：按冻结件 chain_id 全集登记（登记数=258）；
3) 每链补真实题面（程序草案：情形句+单问句；S3/人工可驳回）；
4) 实际 prompt 渲染（build_qad3_gen_prompt，doc 文本=冻结证据窗——
   指纹核对=冻结 hop1/hop2 excerpt 逐字节一致且逐字∈原文）；
5) pre_freeze_checks 终判（P1/P1b 两跳必要性、P2 题面泄露〔题面在场〕、
   P3 证据逐字、P4/P5/P6）；
6) RuleChainRegistry 去重后按过门数定批 → d3_specs_109168.zip（deterministic）。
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
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    assert_prompt_carries_no_reference, build_qad3_gen_prompt)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    ChainReviewCache, corpus_fingerprint)

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = CWD / "customer-private"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
CACHE = CP / "gen_run/d3_pipeline_105440/chain_cache_v1.json"
FREEZE_IN = CWD / "d3_freeze_108836.zip"
FREEZE_OUT = CWD / "d3_specs_109168.zip"

CHARS_PER_TOKEN = 1.633   # 99433/105312 D3 批口径
MARGIN_RATIO = 0.05
MAX_TOKENS = 8192


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def load_corpus() -> dict[str, str]:
    """出题语料装配（109196 版本账感知）。

    同 ID 不同文本的解析次序（109196 陈宇定版）：
    1) 版本账（customer-private/S2语料版本记录_149定版_109196.json）在位时，
       账内 doc_id 一律取 S1 现行版（adopt=S1_POOL_CURRENT）——gen_run 旧版
       superseded（历史输入/坐标/审计保留在 gen_run 原处，不加载入新任务）；
    2) 账外同 ID 冲突维持隔离（不替换，另册待裁）；
    3) 保险 11-25/12-07 重标取 12-07 版（既有口径）。
    """
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for r in jl(cf):
            docs.setdefault(r["doc_id"], "")
            docs[r["doc_id"]] += r.get("text") or ""
    old_ids = set(docs)
    old_shas = {sha(t) for t in docs.values()}
    # 109196 版本账：adopt=S1_POOL_CURRENT 的 doc_id → 裁定批次（取其最早
    # conflict_batch 的交付文本；其余批次出现一律跳过——防他批异文抢先）
    adopt_batch: dict[str, str] = {}
    ledger_path = CP / "S2语料版本记录_149定版_109196.json"
    if ledger_path.exists():
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        for e in ledger.get("entries", []):
            if e.get("adopt") == "S1_POOL_CURRENT":
                adopt_batch[e["doc_id"]] = min(e["conflict_batches"])
    assert sha_b(S1_ZIP.read_bytes()) == S1_ZIP_SHA, "S1 包 SHA 不符"
    with zipfile.ZipFile(S1_ZIP) as zf:
        batches = sorted({n.split("/")[1] for n in zf.namelist()
                          if n.startswith("corpus_pool/B-")})
        seen: set[str] = set()
        for b in batches:
            by_doc: dict[str, list[dict]] = {}
            for c in [json.loads(x) for x in
                      zf.read(f"corpus_pool/{b}/corpus.jsonl").decode("utf-8")
                      .splitlines() if x.strip()]:
                by_doc.setdefault(c["doc_id"], []).append(c)
            for did, cs in by_doc.items():
                cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
                text = "".join(c.get("text") or "" for c in cs)
                if did in adopt_batch:
                    if b != adopt_batch[did]:
                        continue  # 非裁定批次出现（重交付/异文）不参与
                    seen.add(sha(text))
                    docs[did] = text  # 版本裁定：S1 现行版替换 superseded 旧版
                    continue
                if sha(text) in old_shas or sha(text) in seen:
                    continue
                if b == "B-2026-11-25":
                    continue  # 保险重标取 12-07 版
                if did in old_ids:
                    continue  # 账外同 ID 冲突：隔离（另册待裁）
                seen.add(sha(text))
                docs[did] = text
    return docs


def build_question(a_yields: str) -> str:
    cond = (a_yields or "").strip().rstrip("。；;，,")
    cond = cond[:80]
    return f"某单位存在如下情形：{cond}。按照相关规定，该情形应当如何处理？"


def main() -> int:
    docs = load_corpus()
    assert len(docs) == 1023, f"语料应 1023，实际 {len(docs)}"
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    assert (len(ref_chains), len(def_chains)) == (317, 1296)
    # 语料/链池与冻结时一致（同源复核）
    cache = ChainReviewCache(CACHE)
    from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: PLC0415
        per_doc_fingerprints)
    doc_fps = per_doc_fingerprints(docs)

    with zipfile.ZipFile(FREEZE_IN) as zf:
        frozen = json.loads(zf.read("d3_freeze_108836_manifest.json"))
        chains = frozen["tasks"]
    assert len(chains) == 258, f"冻结链应 258，实际 {len(chains)}"
    reg_ids = [c["chain_id"] for c in chains]
    assert len(set(reg_ids)) == 258, "冻结链 chain_id 重复"

    # 重建链对象（登记用）——从冻结字段恢复
    rebuilt: dict[str, BridgeChain] = {}
    for c in chains:
        ch = BridgeChain(
            chain_id=c["chain_id"], a_doc_id=c["a_doc_id"], b_doc_id=c["b_doc_id"],
            bridge_source=c["bridge_source"], a_yields=c["a_yields"],
            a_criterion=c["a_criterion"], b_consume=c["b_consume"],
            bridge_key=c["bridge_key"])
        rebuilt[c["chain_id"]] = ch

    registry = RuleChainRegistry()
    tasks_out, dropped = [], []
    for i, c in enumerate(sorted(chains, key=lambda x: x["chain_id"]), start=1):
        ch = rebuilt[c["chain_id"]]
        a_text, b_text = docs.get(ch.a_doc_id, ""), docs.get(ch.b_doc_id, "")
        # 指纹核对：冻结 excerpt 与现场重建逐字节一致；锚句逐字∈原文
        fp_ok = (c["hop1_excerpt"] in a_text and c["hop2_excerpt"] in b_text
                 and ch.a_criterion in a_text and ch.b_consume in b_text)
        if not fp_ok:
            dropped.append({"chain_id": c["chain_id"], "stage": "FINGERPRINT_MISMATCH"})
            continue
        question = build_question(ch.a_yields)
        task = {
            "task_id": f"D3R109168-T{i:03d}", "question": question,
            "doc_a_id": ch.a_doc_id, "doc_b_id": ch.b_doc_id,
            "hop1": {"sub_question": "该情形如何认定？",
                     "evidence_span": ch.a_criterion,
                     "step_result": ch.a_yields},
            "hop2": {"sub_question": "该情形如何处理？",
                     "evidence_span": ch.b_consume, "step_result": ""},
            "bridge_anchor": [ch.bridge_key] if ch.bridge_key
                              and len(ch.bridge_key) <= 24 else [],
            "hop2_consumption": ch.b_consume,
            "chain": dataclasses.asdict(ch)}
        pre = pre_freeze_checks(task, docs)
        if pre["verdict"] != "pass":
            dropped.append({"chain_id": c["chain_id"], "stage": "GATE_" + pre["verdict"],
                            "hard": [f"{h['gate']}: {h['reason'][:48]}"
                                     for h in pre["hard"]][:2],
                            "soft": [f"{s['gate']}: {s['reason'][:48]}"
                                     for s in pre["soft"]][:2]})
            continue
        try:
            registry.register(ch)
        except ValueError:
            dropped.append({"chain_id": c["chain_id"], "stage": "REGISTRY_CONFLICT"})
            continue
        prompt = build_qad3_gen_prompt(task["task_id"], ch.a_doc_id,
                                       c["hop1_excerpt"], ch.b_doc_id,
                                       c["hop2_excerpt"])
        # 防夹带：prompt 仅含文档/种子/要求——题面与人工结论不得进入
        assert_prompt_carries_no_reference(prompt, [task],
                                           doc_texts=[c["hop1_excerpt"],
                                                      c["hop2_excerpt"]])
        est = math.ceil(len(prompt) / CHARS_PER_TOKEN)
        margin = max(1, math.ceil(est * MARGIN_RATIO))
        tasks_out.append({
            "task_id": task["task_id"], "chain_id": c["chain_id"],
            "question": question,
            "question_basis": "程序草案（a_yields 情形句+单问句模板；S3/人工可驳回）",
            "doc_a_id": ch.a_doc_id, "doc_b_id": ch.b_doc_id,
            "bridge_source": ch.bridge_source, "bridge_key": ch.bridge_key,
            "a_yields": ch.a_yields, "a_criterion": ch.a_criterion,
            "b_consume": ch.b_consume,
            "hop1_excerpt": c["hop1_excerpt"], "hop2_excerpt": c["hop2_excerpt"],
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "prompt_chars": len(prompt),
            "est_input_tokens": est, "margin_tokens": margin,
            "budget_total": est + MAX_TOKENS + margin,
            "gates": "P1/P1b/P2/P3/P4/P5/P6 程序门全 pass（题面在场终判）"})

    n = len(tasks_out)
    est_sum = sum(t["est_input_tokens"] for t in tasks_out)
    budget_sum = sum(t["budget_total"] for t in tasks_out)
    assert registry.independent_chain_count() == n
    from collections import Counter  # noqa: PLC0415
    drop_stages = Counter(d["stage"] for d in dropped)
    print(f"登记 258 链 | 过门定批 {n}（独立链）| 退回 {len(dropped)}：{dict(drop_stages)}")
    print(f"预算（实际 prompt 口径）：Σest={est_sum:,} Σbudget={budget_sum:,}"
          f" 硬上限建议 {budget_sum + 1:,}")

    manifest = {
        "schema_version": "qad3-109168-specs/1", "demand": 109168,
        "pack_version": "deterministic-1",
        "registered_chains": {"source": "d3_freeze_108836.zip（程序初筛通过 258 链）",
                              "count": 258, "chain_ids": reg_ids},
        "corpus": {"total": len(docs), "corpus_fingerprint": corpus_fingerprint(docs),
                   "s1_package_sha256": S1_ZIP_SHA,
                   "chain_pool_recheck": {"explicit_reference": len(ref_chains),
                                          "term_definition": len(def_chains)}},
        "question_surface": "程序草案模板（a_yields 情形句+单问句）——"
                            "题面撰写语义质量归 S3/人工复核，可整题驳回",
        "fingerprint_check": "冻结 hop1/hop2 excerpt 逐字节复用且逐字∈现场原文；"
                             "prompt_sha256 为实际渲染指纹",
        "final_gate": "pre_freeze_checks 全门（P1/P1b/P2/P3/P4/P5/P6，题面在场）；"
                      "RuleChainRegistry 主链唯一",
        "dropped": {"count": len(dropped), "stages": dict(drop_stages),
                    "detail": dropped[:40]},
        "budget": {"formula": f"est=ceil(prompt_chars/{CHARS_PER_TOKEN})；"
                              f"margin=ceil(est×{MARGIN_RATIO})；"
                              f"total=est+{MAX_TOKENS}+margin",
                   "tasks": n, "est_input_tokens_total": est_sum,
                   "budget_total_sum": budget_sum,
                   "execution_cap_suggestion": f"Σbudget={budget_sum}；"
                                               f"硬上限建议 {budget_sum + 1}（=cap 拦）"},
        "authorization": "仅离线定批——等明确授权后执行（题面终稿与调用均未发生）",
        "model_calls": 0,
        "tasks": tasks_out}
    members = {
        "d3_specs_109168_manifest.json": json.dumps(manifest, ensure_ascii=False,
                                                    indent=1),
        "d3_specs_109168_tasks_detail.json": json.dumps(
            {"count": n, "tasks": tasks_out}, ensure_ascii=False, indent=1)}
    FREEZE_OUT.write_bytes(b"")
    with zipfile.ZipFile(FREEZE_OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    with zipfile.ZipFile(FREEZE_OUT) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
        m2 = json.loads(zf.read("d3_specs_109168_manifest.json"))
        assert len(m2["tasks"]) == n
    print(f"定批冻结件：{FREEZE_OUT} sha256={sha_b(FREEZE_OUT.read_bytes())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
