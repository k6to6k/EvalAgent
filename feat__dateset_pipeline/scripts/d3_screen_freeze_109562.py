# -*- coding: utf-8 -*-
"""109562-②③：D3 新线索全量离线筛选 + 一次成批（零模型调用）。

输入：S1 定版语料（版本账感知 loader，1023 docs）；
挖掘：mine_explicit_reference_chains + mine_term_definition_chains
（109562 v2 消费门内嵌）→ 链池 − 本批已消耗 220 链；
逐题四查：
  ① 消费有效：bridge_consumption_verdict v2（九形态：四旧+TITLE_CITE/
     CRIME_NAME/ROLE_LIST/并列扩展/复合词扩展）；
  ② 两侧消融：pre_freeze_checks P1/P1b（单篇自足即拦——两跳必要性）；
  ③ 题面泄露：P2 + hop2 核心片段（≥12 连续字）不入题面；
  ④ 支撑与卫生：a_yields←a_criterion（clause_supported）+
     review_question_hygiene 硬门；
去重：RuleChainRegistry（批内主链唯一）+ 已消耗 220 链 chain_id 排除
（跨批）+ 生成期 dedup_registry 为执行层最后防线（留痕于 manifest）；
产出：d3_batch_freeze_109562.zip（deterministic，固定 date_time）。
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import math
import re
import sys
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    BridgeChain, RuleChainRegistry, _key_fragments, bridge_consumption_verdict,
    check_leakage, mine_explicit_reference_chains, mine_term_definition_chains,
    pre_freeze_checks)
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported, review_question_hygiene)
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt, scan_qad3_allocated_ids)

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m109168 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m109168)
_spec.loader.exec_module(m109168)  # noqa: PLC2801
load_corpus = m109168.load_corpus

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN_RUN = CWD / "customer-private/gen_run"
FREEZE_109491 = CWD / "d3_batch_final_109491.zip"
OUT = CWD / "d3_batch_freeze_109562.zip"
FIXED_DT = (2026, 12, 9, 0, 0, 0)
CHARS_PER_TOKEN, MARGIN_RATIO, MAX_TOKENS = 1.633, 0.05, 8192
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261110
WIN_BEFORE, WIN_AFTER, WIN_CAP = 200, 400, 900


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def build_question(a_yields: str) -> str:
    cond = (a_yields or "").strip().rstrip("。；;，,")[:80]
    return f"某单位存在如下情形：{cond}。按照相关规定，该情形应当如何处理？"


def excerpt(doc_text: str, span: str) -> str:
    i = doc_text.find(span)
    if i < 0:
        return span
    return doc_text[max(0, i - WIN_BEFORE):i + len(span) + WIN_AFTER][:WIN_CAP]


def main() -> int:
    docs = load_corpus()
    assert len(docs) == 1023, f"语料应 1023，实际 {len(docs)}"
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    pool = {c.chain_id: c for c in ref_chains} | {c.chain_id: c for c in def_chains}
    with zipfile.ZipFile(FREEZE_109491) as zf:
        consumed = {t["chain_id"] for t in json.loads(
            zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
    pend = {cid: c for cid, c in pool.items() if cid not in consumed}
    print(f"链池：explicit {len(ref_chains)} + term_def(v2门后) {len(def_chains)}"
          f" = {len(pool)}｜池内在耗 {len(set(pool) & consumed)}｜实际新线索 "
          f"{len(pend)}")

    registry = RuleChainRegistry()
    tasks_out: list[dict] = []
    issue_rows: list[dict] = []
    seen_yields: set[str] = set()
    for cid, ch in sorted(pend.items(), key=lambda x: (x[1].bridge_source, x[0])):
        t_row = {"chain_id": cid, "bridge_source": ch.bridge_source,
                 "bridge_key": ch.bridge_key,
                 "doc_a_id": ch.a_doc_id, "doc_b_id": ch.b_doc_id}
        a_text, b_text = docs.get(ch.a_doc_id, ""), docs.get(ch.b_doc_id, "")
        # ① 消费门 v2
        gv = bridge_consumption_verdict(ch.bridge_key, ch.a_criterion, ch.b_consume)
        if not gv["passed"]:
            t_row["issues"] = [{"gate": f"GATE_{r}", "level": "hard"} for r in gv["reasons"]]
            issue_rows.append(t_row)
            continue
        # ②③④ 程序门 + 泄露 + 支撑 + 卫生
        question = build_question(ch.a_yields)
        task_view = {
            "task_id": cid, "question": question,
            "doc_a_id": ch.a_doc_id, "doc_b_id": ch.b_doc_id,
            "hop1": {"sub_question": "该情形如何认定？",
                     "evidence_span": ch.a_criterion, "step_result": ch.a_yields},
            "hop2": {"sub_question": "该情形应当如何处理？",
                     "evidence_span": ch.b_consume, "step_result": ""},
            "bridge_anchor": [ch.bridge_key] if ch.bridge_key
                             and len(ch.bridge_key) <= 24 else [],
            "hop2_consumption": ch.b_consume,
            "chain": dataclasses.asdict(ch)}
        pre = pre_freeze_checks(task_view, docs)
        hard = [h for h in pre["hard"]]
        for h2 in pre.get("soft", []):
            pass  # soft 存疑不剔除（留 S3）
        for frag in _key_fragments(ch.b_consume):
            if frag and frag in question:
                hard.append({"gate": "HOP2_FRAGMENT_LEAK", "reason": frag[:24]})
                break
        sup = clause_supported(ch.a_yields, ch.a_criterion,
                               re.sub(r"[\s\*|#>`]+", "", ch.a_criterion))
        if not sup["supported"]:
            hard.append({"gate": "HOP1_CONCLUSION_UNSUPPORTED",
                         "reason": str(sup["anchor"])[:48]})
        for f in review_question_hygiene(question):
            if f.severity in ("hard", "BLOCK"):
                hard.append({"gate": f.code, "reason": f.message[:48]})
        if hard:
            t_row["issues"] = [{"gate": h["gate"], "level": "hard",
                                "detail": str(h.get("reason", ""))[:60]} for h in hard]
            issue_rows.append(t_row)
            continue
        # 批内实质链去重：主链唯一（registry）+（定义侧前 40 字，消费侧前 40 字）
        # 二元组重复去重——同定义不同 B 侧规则为独立实质链（与 109168/109491
        # 批惯例一致：同术语定义多 B 链并存）；仅同定义+同消费段才判实质重复
        # （如同规则两个文档版本）。
        try:
            registry.register(ch)
        except ValueError:
            t_row["issues"] = [{"gate": "REGISTRY_CONFLICT", "level": "hard"}]
            issue_rows.append(t_row)
            continue
        yk = (ch.a_yields[:40], ch.b_consume[:40])
        if yk in seen_yields:
            t_row["issues"] = [{"gate": "INTRA_BATCH_SUBSTANCE_DUP", "level": "hard"}]
            issue_rows.append(t_row)
            continue
        seen_yields.add(yk)
        hop1_ev, hop2_ev = excerpt(a_text, ch.a_criterion), excerpt(b_text, ch.b_consume)
        prompt = build_qad3_gen_prompt(cid, ch.a_doc_id, hop1_ev, ch.b_doc_id, hop2_ev)
        est = math.ceil(len(prompt) / CHARS_PER_TOKEN)
        margin = max(1, math.ceil(est * MARGIN_RATIO))
        tasks_out.append({
            "task_id": None,  # 成批时编号（QAD3-0249 起，manifest 记录规则）
            "chain_id": cid, "question": question,
            "question_basis": "程序草案（a_yields 情形句+单问句模板；S3/人工可驳回）",
            "doc_a_id": ch.a_doc_id, "doc_b_id": ch.b_doc_id,
            "bridge_source": ch.bridge_source, "bridge_key": ch.bridge_key,
            "a_yields": ch.a_yields, "a_criterion": ch.a_criterion,
            "b_consume": ch.b_consume,
            "hop1_excerpt": hop1_ev, "hop2_excerpt": hop2_ev,
            "prompt_sha256": sha(prompt), "prompt_chars": len(prompt),
            "est_input_tokens": est, "margin_tokens": margin,
            "budget_total": est + MAX_TOKENS + margin,
            "gates": "消费门v2+P1/P1b消融+P2泄露+P3逐字+P4/P5/P6+支撑+卫生 全 pass"})

    n = len(tasks_out)
    plan = sum(t["budget_total"] for t in tasks_out)
    hard_cap = plan + 1
    ids = [c for c in scan_qad3_allocated_ids(GEN_RUN) if c.startswith("QAD3-")]
    reg_max = max(int(c.rsplit("-", 1)[1]) for c in ids) if ids else 0
    first = reg_max + 1
    for i, t in enumerate(tasks_out):
        t["task_id"] = f"D3R109562-T{i + 1:04d}"
        t["case_id_range"] = f"QAD3-{first + i:04d}"
    by_src = Counter(t["bridge_source"] for t in tasks_out)
    uniq_chains = {t["chain_id"] for t in tasks_out}
    manifest = {
        "schema_version": "qad3-109562-freeze/1", "demand": 109562,
        "pack_version": "deterministic-109562",
        "model_calls": 0,
        "basis": "109545 下一批池（1.3 门）→ 109562 v2 消费门重挖后的池为筛选基",
        "pool": {"explicit_reference": len(ref_chains),
                 "term_definition_gated_v2": len(def_chains),
                 "pool_total": len(pool), "consumed_109491": len(set(pool) & consumed),
                 "screened_new": len(pend)},
        "screen_gates": "①bridge_consumption_verdict v2（KEY_HYGIENE/ENUM_MENTION"
                        "/SELF_SCOPED_APPLY/HOMONYM_COMPOUND/TITLE_CITE/CRIME_NAME"
                        "/ROLE_LIST）②P1/P1b 两侧消融（单篇自足即拦）③P2+hop2 片段"
                        "泄露 ④a_yields←a_criterion 支撑+题面卫生硬门",
        "dedup": "RuleChainRegistry 批内主链唯一 + 已消耗 220 链 chain_id 排除（跨批）"
                 "+ a_yields 前 40 字批内去重；生成期 dedup_registry 为执行层最后防线",
        "final_tasks": n,
        "by_source": dict(by_src),
        "independent_chains": len(uniq_chains),
        "dropped": len(issue_rows),
        "drop_summary": Counter(
            i["gate"] for r in issue_rows for i in r.get("issues", [])).most_common(12),
        "issue_registry": issue_rows,
        "numbering": f"QAD3 复扫 gen_run max={reg_max:04d}；新号自 QAD3-{first:04d} 起"
                     f"（{n} 题连续；执行时 allocator 复扫确认）",
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": MAX_TOKENS,
                              "sdk_max_retries": 0,
                              "entry": "qad3.run_qad3_generation（每任务一次不补试）",
                              "authorization_id": "auth-qad3-109562-<n>-20261210（随授权轮定）"},
        "budget": {"formula": "est=ceil(prompt_chars/1.633)；margin=ceil(est×0.05)；"
                              "total=est+8192+margin",
                   "tasks": n, "budget_total_sum": plan,
                   "execution_cap_suggestion": f"硬上限 {hard_cap}（=Σbudget+1）"},
        "freeze_note": "等单独授权后 D3_EXEC 执行（沿用 batch_exec_d3_108836 入口"
                        "改绑本件：SHA 常量+authorization_id+账本 authorized=n）",
        "created_at": "2026-12-10T00:00:00+00:00",  # 静态常量：容器可复现（109562）
        "tasks": tasks_out}
    members = {
        "d3_batch_freeze_109562_manifest.json": json.dumps(
            manifest, ensure_ascii=False, indent=1),
        "d3_batch_freeze_109562_tasks_detail.json": json.dumps(
            {"count": n, "tasks": tasks_out}, ensure_ascii=False, indent=1)}
    OUT.write_bytes(b"")
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    with zipfile.ZipFile(OUT) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
        m2 = json.loads(zf.read("d3_batch_freeze_109562_manifest.json"))
        t2 = json.loads(zf.read("d3_batch_freeze_109562_tasks_detail.json"))
        assert m2["final_tasks"] == t2["count"] == n
        # 指纹抽验：前 5 题重渲染 == 冻结指纹
        for t in t2["tasks"][:5]:
            p = build_qad3_gen_prompt(t["chain_id"], t["doc_a_id"],
                                      t["hop1_excerpt"], t["doc_b_id"],
                                      t["hop2_excerpt"])
            assert sha(p) == t["prompt_sha256"], f"{t['chain_id']} 指纹不自洽"
        assert len({t["chain_id"] for t in t2["tasks"]}) == n
    full = sha_b(OUT.read_bytes())
    print(f"\n筛选：新线索 {len(pend)} → 通过 {n}｜淘汰 {len(issue_rows)}")
    print(f"按来源：{dict(by_src)}｜独立链 {len(uniq_chains)}")
    print(f"淘汰门分布：{manifest['drop_summary']}")
    print(f"\n冻结件：{OUT}")
    print(f"完整 SHA-256：{full}")
    print(f"Σbudget={plan:,}｜硬上限={hard_cap:,}｜新号 QAD3-{first:04d} 起（{n} 题连续）")
    print("验包：SUMS 全对｜题数一致｜指纹抽验 5/5 自洽｜chain_id 唯一")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())