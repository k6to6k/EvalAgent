# -*- coding: utf-8 -*-
"""109727：D3 替补择优 6 题冻结（零模型调用）。

依据：6 道失败离线复验全部维持失败（回收 0），净缺口 6
（100 − 76 复筛 − 13 早期 − 5 本批 accepted）。
择优：11 道替补（全部明确引用链）按冻结序过离线门——
锚定（S1 定版）/指纹重渲染/桥接消费门/题面卫生硬门/泄露/
支撑判定/链级+题级去重——门内取前 6。
编号：0249..0252/0257/0259 失败号视为已烧毁不回填，
新号自 QAD3-0260 起（与 109616 替补规格号段一致）。
"""
from __future__ import annotations

import hashlib
import importlib.util as iu
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    bridge_consumption_verdict, _key_fragments)
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported, review_question_hygiene)
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt, scan_qad3_allocated_ids)
from openkb_eval.datasets.builder.s2_generate.generate import (  # noqa: E402
    build_dedup_registry)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN_RUN = C / "customer-private/gen_run"
FILL_MAN = C / "d3_fill_freeze_109616.zip"
POOL = C / "d3_batch_freeze_109562.zip"
PACK = C / "d3_fill2_freeze_109727.zip"
NEED = 6
BURNED = {"0249", "0250", "0251", "0252", "0257", "0259"}
FIXED_DT = (2026, 12, 10, 0, 0, 0)


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def norm_q(t: str) -> str:
    return re.sub(r"[\s　，。？！、；：""''（）()\[\]【】]+", "", t)


def main() -> int:
    spec = iu.spec_from_file_location("d3_specs_109168",
                                       REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    assert len(docs) == 1023

    with zipfile.ZipFile(FILL_MAN) as zf:
        subs = json.loads(zf.read(
            "d3_fill_freeze_109616_manifest.json"))["substitutes_spec_only"]["specs"]
        exec_ver = json.loads(zf.read(
            "d3_fill_freeze_109616_manifest.json"))["execution_version"]
    assert len(subs) == 11
    with zipfile.ZipFile(POOL) as zf:
        pool_rows = json.loads(zf.read(
            "d3_batch_freeze_109562_tasks_detail.json"))["tasks"]
    pool_by = {r["chain_id"]: r for r in pool_rows}

    # 去重基线：全部已分配 QAD3 号 + 已产候选题面归一化
    existing_ids = [c for c in scan_qad3_allocated_ids(GEN_RUN)
                    if c.startswith("QAD3-")]
    # 烧毁号经 summary.json 登记占用（防回填机制）——应在 existing 内
    burned_ids = {f"QAD3-{n}" for n in BURNED}
    assert burned_ids <= set(existing_ids), "烧毁号未登记（异常）"
    seen_q = {norm_q(r["case"].get("question", ""))
              for r in _iter_candidates()}
    dedup_reg = build_dedup_registry(GEN_RUN)

    kept, culled = [], []
    for s in subs:
        p = pool_by[s["chain_id"]]
        reasons: list[str] = []
        if p["hop1_excerpt"] not in docs.get(p["doc_a_id"], "") \
                or p["hop2_excerpt"] not in docs.get(p["doc_b_id"], ""):
            reasons.append("EVIDENCE_ANCHOR")
        if sha(build_qad3_gen_prompt(s["chain_id"], p["doc_a_id"],
                                     p["hop1_excerpt"], p["doc_b_id"],
                                     p["hop2_excerpt"])) != s["prompt_sha256"]:
            reasons.append("PROMPT_FINGERPRINT")
        reasons += bridge_consumption_verdict(
            s["bridge_key"], p["a_criterion"],
            p["b_consume"])["reasons"]
        for f in review_question_hygiene(p["question"]):
            if f.severity in ("hard", "BLOCK"):
                reasons.append(f.code)
        for frag in _key_fragments(p["b_consume"]):
            if frag and frag in p["question"]:
                reasons.append("HOP2_FRAGMENT_LEAK")
                break
        sup = clause_supported(p["a_yields"], p["a_criterion"],
                                re.sub(r"[\s\*|#>`]+", "", p["a_criterion"]))
        if not sup["supported"]:
            reasons.append("HOP1_CONCLUSION_UNSUPPORTED")
        if norm_q(p["question"]) in seen_q:
            reasons.append("QUESTION_DUP_EXISTING")
        (kept if not reasons else culled).append(
            {**{k: s[k] for k in ("task_id", "case_id_range", "chain_id",
                                  "bridge_key", "doc_a_id", "doc_b_id",
                                  "prompt_sha256", "budget_total")},
             "reasons": reasons})
    picked = kept[:NEED]
    assert len(picked) == NEED, f"门内替补不足：{len(picked)}/{NEED}"
    start_no = max(int(c.rsplit("-", 1)[1]) for c in existing_ids) + 1
    assert start_no == 260, start_no
    sel = []
    for i, s in enumerate(picked):
        sel.append({**s, "case_id": f"QAD3-{start_no + i:04d}",
                    "question": pool_by[s["chain_id"]]["question"],
                    "hop1_excerpt": pool_by[s["chain_id"]]["hop1_excerpt"],
                    "hop2_excerpt": pool_by[s["chain_id"]]["hop2_excerpt"],
                    "a_criterion": pool_by[s["chain_id"]]["a_criterion"],
                    "b_consume": pool_by[s["chain_id"]]["b_consume"]})
    plan = sum(s["budget_total"] for s in sel)
    man = {
        "schema_version": "d3-fill2-freeze/1", "demand": 109727,
        "model_calls": 0,
        "basis": "109727 复验 6 道失败全部维持（0 回收）→ 净缺口 6；"
                 "11 替补按冻结序过离线门择优前 6",
        "gap_basis": "100 − 76（109545 复筛）− 13（早期核清）− 5（109631 "
                     "accepted）= 6",
        "final_tasks": NEED, "tasks": sel,
        "numbering": {"start": "QAD3-0260", "rule": "失败号不回填："
                     "0249..0252/0257/0259 已烧毁；0253..0256/0258 已占"
                     "（accepted）；新号自 0260 顺延"},
        "substitutes_remaining_spec_only": {
            "note": "6 题择优后替补余量（0 门内淘汰+5 未启用），"
                    "仍按 109562 冻结序，须重新冻结授权后启用",
            "specs": [s for s in kept[NEED:]]
            + [{**s, "reasons": s["reasons"]} for s in culled]},
        "execution_version": exec_ver,
        "budget": {"planned": plan, "hard_cap": plan + 1,
                   "note": "est=ceil(prompt_chars/1.633)；budget=est+8192"
                           "+margin 5%（与 109631 口径一致）"},
        "offline_gates": "锚定/指纹/桥接门/卫生硬门/泄露/支撑/题面去重"
                         "（与 109545 复筛同口径）",
        "freeze_note": "确定性打包（FIXED_DT）；执行等单独授权"
                       "（建议 auth-qad3-109727-6-20261210）",
        "created_at": "2026-12-10T00:00:00+00:00",
    }
    members = {"d3_fill2_freeze_109727_manifest.json":
               json.dumps(man, ensure_ascii=False, indent=1) + "\n"}
    PACK.write_bytes(b"")
    with zipfile.ZipFile(PACK, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    with zipfile.ZipFile(PACK) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    print(f"替补择优：11 → 门内 {len(kept)}｜取 {len(picked)}｜"
          f"淘汰 {len(culled)}（{[c['case_id_range'] + c['reasons'] for c in culled]}）")
    print(f"编号：{sel[0]['case_id']}..{sel[-1]['case_id']}｜Σbudget={plan:,}"
          f" 硬上限 {plan + 1:,}")
    for s in sel:
        print(f"  {s['case_id']} {s['chain_id']} budget={s['budget_total']:,}")
    print(f"冻结件：{PACK.name}｜SHA-256 {sha_b(PACK.read_bytes())}")
    return 0


def _iter_candidates():
    for f in GEN_RUN.glob("**/candidates.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield json.loads(line)


if __name__ == "__main__":
    sys.exit(main())