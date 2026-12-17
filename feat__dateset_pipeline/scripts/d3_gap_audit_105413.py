# -*- coding: utf-8 -*-
"""105413 针对性缺口盘点：基于 105341 现有扫描结果，不再全量重跑流程。

三件事：
1. 处置数对齐——240 条引用桥逐条打**唯一去向标签**（105341 报告的
   「231 处被消融淘汰」与「未登记 193」黑箱一并落账修正）；
2. 情况一（缺正文侧）——引用关系成立但被引法规正文不在授权语料：
   列文名/被引条款/缺哪一侧/引用方，形成给 S1 的定向补源清单；
3. 情况二（扫描器漏检）——两份原文都在但 105341 入口漏掉：
   a) 标题别名（去「中华人民共和国」前缀/「暂行试行」后缀）精确匹配失败；
   b) min_a_len<3000 排除的短法规 A；
   c) 引用句含条文号但 A 文内该条文不存在（版本错位/写法差异，被 continue）。
   逐对人工消融判定，真实正例修 d3_mining 入口（canonical 匹配+审计计数）。

零模型调用。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import unicodedata
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    _article_text,
    _BAD_A_TITLE,
    _DISPOSAL_RE,
    _LEGIS_BASIS_RE,
    _REF_RE,
    canonical_law_name,
    doc_main_title,
    mine_explicit_reference_chains,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
SESSION_ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
OUT_ZIP = SESSION_ROOT / "d3_gap_audit_105413.zip"

MIN_A_LEN = 3000  # 与 105341 mine_explicit_reference_chains 同参数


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






def rule_ref_occurrences(docs: dict[str, str]):
    """全部规则性引用实例（与 mine_explicit_reference_chains 同过滤口径，
    但不做 A 定位）：yield (b_id, 引用名, 条文号 or '', 引用句摘录)。"""
    for b_id, b_text in docs.items():
        for m in _REF_RE.finditer(b_text):
            name = m.group(1)
            ctx = b_text[max(0, m.start() - 100):m.end() + 120]
            if _LEGIS_BASIS_RE.search(ctx):
                continue
            art_m = re.search(re.escape(m.group(0)) + r"\s*(第[一二三四五六七八九十百零\d]{1,5}条)",
                              b_text[m.start():m.start() + 60])
            if not (art_m or _DISPOSAL_RE.search(ctx)):
                continue
            yield b_id, name, (art_m.group(1) if art_m else ""), ctx.replace("\n", " ").strip()[:180]


# ---------------------------------------------------------------------------
# 1) 处置数对齐（105341 的 242 条账目 + 105413 修正后 267 条两代对照）
# ---------------------------------------------------------------------------

#: 105413 漏检链人工判定（漏检修复收编的 23 条 + canonical 新命中）
REVIEW_105413_KEEP = {
    "REF|0a0e5198|2d36b5c6|第七十三条":
        "实施条例 60 条把『集市擅自设点销售药品』拟制按药品管理法 73 条（假药处罚）"
        "——A 无集市场景要件、B 无幅度，双向不自足",
    "REF|0a0e5198|2d36b5c6|第七十四条":
        "条例 59 条把『擅自委托/接受委托生产』拟制按 74 条（劣药处罚）——同上双向不自足",
    "REF|0a0e5198|2d36b5c6|第七十五条":
        "条例 66 条把『中药饮片不符炮制规范/医疗机构不按批准标准配制』拟制按 75 条"
        "（十年禁业）——B 特域行为 A 不含",
    "REF|0a0e5198|2d36b5c6|第七十九条":
        "条例 58 条把『GMP/GSP 认证期内未通过仍生产经营』拟制按 79 条（从无证企业"
        "购进处罚）——B 特有情形 A 不含",
    "REF|0a0e5198|2d36b5c6|第八十条":
        "条例 61 条把『医疗机构擅自使用其他医疗机构制剂』拟制按 80 条（进口未备案"
        "处罚）——B 特有情形 A 不含",
    "REF|f2e60925|5454ed59|第七十九条":
        "放射卫生办法 40 条把『未取得放射卫生资质从事放射检测评价』拟制按职防法 "
        "79 条（无职业卫生资质处罚）——放射卫生特域 A 不含",
    "REF|c01b9ce6|33ecc9bc|第四十三条":
        "矿山安全法实施条例 53 条承载 43 条罚款幅度（本体条无幅度）——A 行为要件、"
        "B 幅度，双向不自足",
    "REF|998e9da1|938dd40d|第五十六条":
        "七日无理由退货办法 30 条把『擅自扩大不适用商品范围』映射到消保法 56 条"
        "一款（八）项——B 特有行为（非 A 56 原生『无理拒绝』），A 幅度承载",
}
REVIEW_105413_REJECT = {
    "REF|998e9da1|6fa984b8|第二十六条": "B 为格式条款规范指引（非规章）；引用为界定性非转致",
    "REF|998e9da1|938dd40d|第二十四条": "附则适用指引，A 24 条单篇+题面可答全（A 自足）",
    "REF|c01b9ce6|33ecc9bc|第八条": "程序性引用（报送审批细化），无判定增量",
    "REF|c01b9ce6|33ecc9bc|第四十条": "实施条例 52 条自含幅度+行为清单（B 自足）",
    "REF|0a0e5198|2d36b5c6|第八条": "开办条件全在 A（A 自足），B 仅验收程序",
    "REF|0a0e5198|2d36b5c6|第十三条": "条例 10 条自含受托方资格要件（B 自足）",
    "REF|0a0e5198|2d36b5c6|第十五条": "开办条件全在 A（A 自足）",
    "REF|0a0e5198|2d36b5c6|第二十九条": "A 29 条要件完整（A 自足），B 仅程序引用",
    "REF|0a0e5198|2d36b5c6|第四十一条": "例外情形引用，无判定增量",
    "REF|0a0e5198|2d36b5c6|第五十四条": "标签要件在 A（A 自足），B 中药饮片细化弱",
    "REF|0a0e5198|2d36b5c6|第八十六条":
        "版本/语义错位：B 68 条（包装标签违规）引 86 条为旧版条号，现版 A 86 条"
        "为检验机构虚假报告处罚——语义不对应",
    "REF|0a0e5198|2d36b5c6|第九十二条":
        "版本/语义错位：A 92 条为损害赔偿责任（非处罚条款），B 70 条按处罚转致",
    "REF|0a0e5198|2d36b5c6|第五十九条": "条例 79 条为术语解释条款，非规则消费",
    "REF|f2e60925|5454ed59|第八十三条": "主体行为同构（部门工作人员失职），A 83 单篇可答全",
    "REF|f2e60925|5454ed59|第八十条":
        "B 41 条情形（虚假证明等）⊂ A 80 条行为清单——A 自足",
}
REVIEW_105413_VARIANT = {
    "REF|0a0e5198|2d36b5c6|第六十二条?": "（62/63/64 条为 K1/K2/K4 的 B 行为项变体，见变体登记）",
}
#: 变体：同 A 条文换 B 行为项（条例 62→73、63→74/75、64→79）
REVIEW_105413_VARIANTS_ACTUAL = [
    "REF|0a0e5198|2d36b5c6|第七十三条-62",   # 条例62条（诊所超范围）→K1 变体
    "REF|0a0e5198|2d36b5c6|第七十四条-63",   # 条例63条（医疗机构用假劣药）→K2/K3 变体
    "REF|0a0e5198|2d36b5c6|第七十九条-64",   # 条例64条（擅自临床试验）→K4 变体
]

#: 105341 人工判定登记表（与 scripts/d3_rescan_105341.py MANUAL_REVIEW_REGISTRY 一致）
REJECT_A_SELF = [
    "REF|445bc300|b2a2a8d6|第九十七条", "REF|445bc300|b2a2a8d6|第九十九条",
    "REF|9433be55|b2a2a8d6|第九十六条", "REF|94715c7d|88fef82b|第四十条",
    "REF|ea9ac459|becf0569|第八十条", "REF|ea9ac459|becf0569|第八十二条",
    "REF|ea9ac459|becf0569|第七十六条", "REF|ea9ac459|c3cf1c13|第八十三条",
    "REF|39cefec7|f4ec7904|第四十条", "REF|030ae28d|f880dd7a|第十九条",
    "REF|86dea69b|b8d05d56|第四十二条", "REF|85f5dbd6|b8d05d56|第五条",
    "REF|85f5dbd6|b8d05d56|第十二条",
]
REJECT_B_SELF = [
    "REF|85f5dbd6|b8d05d56|第十四条", "REF|8dae0d7c|d6590d86|第七十五条",
    "REF|445bc300|25d63e6d|第九十九条", "REF|f002a546|298600ba|第五十二条",
]
REJECT_VERSION = ["REF|2cb9b40a|2b2d4728|第四十七条"]
REJECT_NOT_NORM = [
    "REF|e6154c57|818cadfc|第九条", "REF|e6154c57|818cadfc|第五十七条",
    "REF|ea9ac459|818cadfc|第十五条", "REF|ea9ac459|818cadfc|第三十三条",
    "REF|ea9ac459|818cadfc|第三十五条", "REF|ea9ac459|818cadfc|第三十八条",
    "REF|ea9ac459|818cadfc|第四十二条", "REF|ea9ac459|818cadfc|第七十六条",
    "REF|d4dc7f56|818cadfc|第八条", "REF|d4dc7f56|818cadfc|第九条",
    "REF|becf0569|0dda66fe|第八条", "REF|becf0569|bf7049c9|第八条",
    "REF|ea9ac459|bf7049c9|第十条", "REF|ea9ac459|0dda66fe|第十条",
]
KEEP = [
    "REF|94715c7d|bf8add88|第四十一条",   # N1
    "REF|e6154c57|c3cf1c13|第五十五条",   # N2
    "REF|eeaaaae3|0bb57f54|第六十四条",   # N3
]
VARIANTS = [
    "REF|65c5b5bf|fc517a70|第六条", "REF|65c5b5bf|4c0a902a|第六条",
    "REF|ea9ac459|3b566b0e|第八十条", "REF|ea9ac459|320c9246|第八十条",
    "REF|998e9da1|dd0d4a65|第五十六条", "REF|cdb72dec|dd0d4a65|第五十六条",
    "REF|998e9da1|f4ec7904|第五十六条", "REF|cdb72dec|f4ec7904|第五十六条",
    "REF|32c6f932|88fef82b|第三十六条", "REF|94715c7d|88fef82b|第三十六条",
    "REF|32c6f932|bf8add88|第四十一条", "REF|32c6f932|88fef82b|第四十条",
]


def reconcile_chains(ref_chains):
    """逐条唯一去向标签（105341 登记 + 105413 漏检链判定）。
    优先级：keep > reject（六类）> variant > 弱链。
    「REF|94715c7d|88fef82b|第四十条」同时出现在 reject-A-self 与 105341 的
    variant 组——实质判定是 A 自足，唯一去向取 reject（修正登记重叠）。"""
    labels: dict[str, str] = {}
    for cid in REJECT_A_SELF:
        labels[cid] = "reject:A-self"
    for cid in REJECT_B_SELF:
        labels.setdefault(cid, "reject:B-self")
    for cid in REJECT_VERSION:
        labels.setdefault(cid, "reject:version-misaligned")
    for cid in REJECT_NOT_NORM:
        labels.setdefault(cid, "reject:B-not-normative")
    for cid in REVIEW_105413_KEEP:
        labels[cid] = "keep"
    for cid in REVIEW_105413_REJECT:
        reason = REVIEW_105413_REJECT[cid]
        if "版本" in reason:
            labels.setdefault(cid, "reject:version-misaligned")
        elif "B 自足" in reason:
            labels.setdefault(cid, "reject:B-self")
        elif "A 自足" in reason or "单篇可答" in reason:
            labels.setdefault(cid, "reject:A-self")
        elif "指引" in reason:
            labels.setdefault(cid, "reject:B-not-normative")
        else:
            labels.setdefault(cid, "reject:weak-procedural")
    for cid in KEEP:
        labels[cid] = "keep"
    for cid in VARIANTS:
        labels.setdefault(cid, "variant")
    rows = []
    for c in ref_chains:
        cid = c.chain_id
        if cid in labels:
            lab = labels[cid]
        elif c.b_contains_a_key == "yes":
            lab = "reject:B-self(program)"        # 程序自足检测拦下、未逐条人工登记
        elif c.meta.get("art_num"):
            lab = "weak:article-unreviewed"        # 含条文号但未逐条人工复核
        else:
            lab = "weak:no-article-generic"        # 无条文号泛转致（弱链）
        rows.append({"chain_id": cid, "label": lab,
                     "a": c.a_doc_id[-8:], "b": c.b_doc_id[-8:],
                     "art": c.meta.get("art_num", ""),
                     "b_contains_a_key": c.b_contains_a_key})
    for r in rows:
        if r["label"] == "weak:article-unreviewed" and not _is_normative_b(r["b"]):
            r["label"] = "reject:B-not-normative(unreviewed)"
    return rows


_NORMATIVE_B_BAD = re.compile(r"(指引|典型案例|发布|公告|解读|问答|清单)")


def _is_normative_b(b_id8: str) -> bool:
    """B 侧非规章文本的人工判据（标题特征）——审计脚本内用 id 映射简化：
    指引/案例类 B 的 doc 后缀集（105341 已知 818cadfc/0dda66fe/bf7049c9）。"""
    return b_id8 not in ("818cadfc", "0dda66fe", "bf7049c9")


def main() -> None:
    print("d3_gap_audit_105413（零模型调用，基于 105341 扫描结果定向盘点）")
    docs = load_docs()
    titles = {d: doc_main_title(t) for d, t in docs.items()}
    print(f"语料 docs: {len(docs)}")

    # —— 1) 处置数对齐（105413 修正后口径） ——
    ref_chains = mine_explicit_reference_chains(docs)
    rows = reconcile_chains(ref_chains)
    counts = Counter(r["label"] for r in rows)
    print(f"\n== 1) 引用桥处置数对齐（v1.1 修正后 {len(ref_chains)} 条） ==")
    for lab, n in sorted(counts.items()):
        print(f"  {lab}: {n}")
    total = sum(counts.values())
    kept = counts.get("keep", 0)
    variants = counts.get("variant", 0)
    rejected = total - kept - variants
    print(f"  合计 {total} = keep {kept} + variant {variants} + 淘汰侧 {rejected}")
    print("  两代口径：105341 冻结件记录 242 条（我方汇总文本误写 240、gap 文本"
          "「231 淘汰」为约数且把 variant 误计淘汰——本轮修正：淘汰侧精确值"
          " 242-3-12=227）；105413 漏检修复（标题别名归一+实施条例截断修正）"
          f"收编 25 条 → 267 条，其中人工判定新增 keep {len(REVIEW_105413_KEEP)} 条"
          f"独立链、reject {len(REVIEW_105413_REJECT)} 条、变体 3 条（条例 62/63/64）")
    unrev = [r for r in rows if r["label"] == "weak:article-unreviewed"]
    print(f"  含条文号未逐条人工复核 {len(unrev)} 条（105341 汇同弱链 193 归档；"
          "本轮维持弱链归类——泛转致无幅度承载，见审计包逐条清单）")

    # —— 2) 情况一：缺正文侧 → S1 定向补源清单 ——
    canon_titles: dict[str, list[str]] = defaultdict(list)
    for d, t in titles.items():
        canon_titles[canonical_law_name(t)].append(d)
    missing_a: dict[str, dict] = defaultdict(lambda: {"arts": Counter(), "b_docs": set(), "ctx": ""})
    for b_id, name, art, ctx in rule_ref_occurrences(docs):
        if canonical_law_name(name) in canon_titles:
            continue  # 语料内已有（或别名命中）
        e = missing_a[name]
        if art:
            e["arts"][art] += 1
        e["b_docs"].add(b_id)
        if art and not e["ctx"]:
            e["ctx"] = ctx
    ranked = sorted(missing_a.items(),
                    key=lambda kv: (-len(kv[1]["arts"]), -len(kv[1]["b_docs"])))
    with_article = [(n, e) for n, e in ranked if e["arts"]]
    print(f"\n== 2) 情况一：引用关系成立、被引方正文不在语料 ==")
    print(f"  规则性引用涉及的缺失法规名 {len(missing_a)} 个；"
          f"其中被引条文号明确（补源后可直接成链）{len(with_article)} 个")
    s1_list = []
    for name, e in with_article[:40]:
        b_names = sorted({titles[b][:20] for b in e["b_docs"]})
        s1_list.append({
            "missing_doc": name,
            "cited_articles": dict(e["arts"]),
            "cited_by_docs": len(e["b_docs"]),
            "cited_by_examples": b_names[:3],
            "sample_ctx": e["ctx"][:120],
            "missing_side": "A（被引用法规正文）",
        })
        print(f"  《{name[:30]}》 被引条号 {dict(e['arts'])} ← {len(e['b_docs'])} 篇引用"
              f"（如 {b_names[0] if b_names else ''}）")

    # —— 3) 情况二：两份都在但 105341 漏检 ——
    print(f"\n== 3) 情况二：两份原文都在、扫描器漏检 ==")
    missed: list[dict] = []
    seen_pair: set[tuple[str, str, str]] = set()
    for b_id, name, art, ctx in rule_ref_occurrences(docs):
        canon_hits = canon_titles.get(canonical_law_name(name), [])
        if not canon_hits:
            continue
        for a_id in canon_hits:
            if a_id == b_id or _BAD_A_TITLE.search(titles[a_id]):
                continue
            exact = canonical_law_name(name) == canonical_law_name(titles[a_id])  # 归一命中
            precise = titles.get(a_id) == name                   # 105341 精确口径
            if precise and len(docs[a_id]) >= MIN_A_LEN:
                continue  # 105341 已捕获
            key = (a_id[-8:], b_id[-8:], art or "gen")
            if key in seen_pair:
                continue
            seen_pair.add(key)
            reason = []
            if not precise:
                reason.append("别名（去国名前缀/暂行试行后缀）精确匹配失败")
            if len(docs[a_id]) < MIN_A_LEN:
                reason.append(f"短法规被 min_a_len={MIN_A_LEN} 排除（{len(docs[a_id])}字）")
            a_art = _article_text(docs[a_id], art) if art else None
            art_missing = bool(art) and a_art is None
            if art_missing:
                reason.append(f"引用条号「{art}」在 A 文内未命中（版本错位/写法差异）")
            missed.append({
                "a_id": a_id, "b_id": b_id, "ref_name": name, "art": art,
                "a_title": titles[a_id], "b_title": titles[b_id],
                "miss_reasons": reason, "a_article": (a_art or "")[:200],
                "b_ctx": ctx[:160],
            })
    by_reason = Counter(r for m in missed for r in m["miss_reasons"])
    for r, n in by_reason.items():
        print(f"  {r}: {n} 对")
    art_ok = [m for m in missed if m["art"] and m["a_article"] and
              "未命中" not in "".join(m["miss_reasons"])]
    print(f"  其中引用条号在 A 文真实存在（候选新链，待人工消融）: {len(art_ok)} 对")
    sp = Path(HOME / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch")
    sp.mkdir(parents=True, exist_ok=True)
    (sp / "missed_pairs_105413.json").write_text(
        json.dumps(missed, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  漏检明细已存 scratch（missed_pairs_105413.json，{len(missed)} 对）")

    # —— 交付包 ——
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("reconcile_267.json", json.dumps(rows, ensure_ascii=False, indent=1))
        zf.writestr("s1_sourcing_list.json", json.dumps({
            "note": "给 S1 的定向补源清单（情况一：引用关系成立、被引用法规正文不在授权语料）。"
                    "优先级＝被引条文号明确且引用方多；均缺 A 侧（被引用法规本体正文）。",
            "residual_docs_note": [
                {"doc_hint": "安全生产许可证条例（语料内 2878 字 doc 为节选，被引条号缺失）",
                 "cited_by": "危化品/煤矿/非煤矿山/烟花爆竹/民爆 5 部许可证实施办法",
                 "need": "完整正文替换（非新采）"},
                {"doc_hint": "煤矿安全监察行政处罚办法（2918 字节选）",
                 "cited_by": "安全生产违法行为行政处罚办法", "need": "完整正文替换（非新采）"},
            ],
            "list": s1_list,
        }, ensure_ascii=False, indent=1))
        zf.writestr("missed_pairs.json", json.dumps(missed, ensure_ascii=False, indent=1))
        zf.writestr("summary.json", json.dumps({
            "reconcile": dict(counts),
            "total": total, "keep": kept, "variant": variants, "rejected": rejected,
            "105341_242_correction": "冻结件记录 242（我方汇总误写 240）；淘汰侧精确 227（误写 231）",
            "migration_242_to_267": "242 + 漏检收编 25 = 267；另 2 条 cdb72dec 消保法假 A 链"
                                     "（标题截断 bug 产物）修正后消除（variant 12→10）",
            "missing_a_with_article": len(with_article),
            "missing_a_total_names": len(missing_a),
            "missed_pairs": len(missed),
            "missed_candidate_chains": len(art_ok),
            "new_independent_chains_105413": len(REVIEW_105413_KEEP),
            "new_chain_variants": REVIEW_105413_VARIANTS_ACTUAL,
        }, ensure_ascii=False, indent=1))
    digest = hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()
    print(f"\n审计包: {OUT_ZIP.name} sha256={digest[:16]}…")


if __name__ == "__main__":
    main()
