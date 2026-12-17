# -*- coding: utf-8 -*-
"""105446 批次收口：D3 默认入口验证 20 道目标（全程离线，零模型调用）。

三种未充分覆盖找法的验证结论（857 篇现有语料）：
1) 复核尚未人工判定的明确引用（weak:article-unreviewed 12 条）——逐条
   人工消融：keep 1（非银条例 49←银行卡清算办法 52/43）、pending 1
   （消保条例 50←直播 55：50 条一款为封闭列举 10-21 条，直播 18 条行为
   不在列举内，B 引用属扩展适用——效力待确认，不冻结）、reject 10
   （B 自足 2 / A 自足 6 / 弱承载 1 / 同前判 1）；
2) 定义与后果配对（封闭列举/分档启发式再筛 1046→7）——keep 1（尾矿库
   定义→高铁防护 18 条溃坝冲击范围），reject 6（B 自足 3 / 跨省地域 1 /
   B 半自足 1 / 正则误匹配 1）；
3) 同一业务对象或版本对齐（同域档位×后果探查）——增量 0：语料内等级
   体系仅出租汽车考核族，其下游链已消费或搁置。

规格基线：105439 十题（N1-N10）原样保留；本轮新增 N11（非银条例 49）、
N12（尾矿库）。验收走 run_qad3_pipeline 默认门（找链+独立链先行+冻结前
检查+双门+待审集中+ZIP 复验默认生效）。
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    mine_explicit_reference_chains,
    mine_term_definition_chains,
)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    ChainReviewCache,
    per_doc_fingerprints,
    run_qad3_pipeline,
    verify_zip_sha256sums,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
RUN_DIR = CP / "gen_run/d3_pipeline_105440"
CACHE_PATH = RUN_DIR / "chain_cache_v1.json"
OUT_ZIP = ROOT / "d3_batch_105446_specs.zip"

#: 105446 人工消融判定（12 条未复核引用 + 定义桥再筛 7 条）
VERDICTS_105446 = {
    # —— 12 条 weak:article-unreviewed ——
    "REF|445bc300|25d63e6d|第九十条": ("reject", "B 抄录处置（责令改正/资金/停产）——B 自足"),
    "REF|445bc300|25d63e6d|第九十四条": ("reject", "B 写全幅度（五万以下/五万-十万）——B 自足"),
    "REF|85f5dbd6|b8d05d56|第六条": ("reject", "材料清单在 A，题面可直接判——A 自足（同 5/12 条口径）"),
    "REF|8dae0d7c|a7d129de|第二十一条": ("reject", "行为要件弱承载（幅度与行为映射由 66 条链承载）"),
    "REF|8dae0d7c|a7d129de|第六十六条": ("reject", "A 66 条含行为+幅度，题面事实 A 单篇可判——A 自足"),
    "REF|ea9ac459|c3cf1c13|第八十条": ("reject", "电商法 26+80 单篇可判（直播间≈平台内经营者）——A 自足"),
    "REF|cdb72dec|c3cf1c13|第五十条": ("pending",
        "A 50 条一款为封闭列举（条例 10-21 条），直播办法 18 条提供信息义务不在列举内；"
        "B 55 条属扩展适用——规章扩展条例封闭列举的效力待确认，不冻结"),
    "REF|ea9ac459|c3cf1c13|第七十六条": ("reject", "电商法 27+76 单篇可判——A 自足"),
    "REF|ea9ac459|becf0569|第七十七条": ("reject", "网监 17 条搭售提醒≈电商法 19 条，A 19+77 单篇可判——A 自足"),
    "REF|a8b8b74f|22d04312|第四十九条": ("keep",
        "B（银行卡清算机构管理办法）43 条特有义务『境内非银支付机构不得协助境外机构"
        "超范围经营』→52 条依条例 49 条处罚；A 49 条清单不含该行为、B 无幅度——"
        "双向不自足；主体对齐（两文均含非银行支付机构义务条款）"),
    "REF|06dc0cbc|22d04312|第四十九条": ("variant", "同上链 A 另一版本 doc（版本对）"),
    "REF|030ae28d|255bd0bb|第十九条": ("reject", "同 105341 f880dd7a 判定：19 条单篇含八类清单——A 自足"),
}
DEF_VERDICTS = {
    "尾矿库|高铁": ("keep",
        "A《非煤矿矿山企业安全生产许可证实施办法》定义尾矿库（筑坝拦截谷口/围地贮存"
        "选别后尾矿）；B《高速铁路安全防护管理办法》18 条以『尾矿库溃坝冲击范围』为"
        "保护判定前提且不含定义——定义→适用判定桥，双向不自足"),
    "食用农产品|跨省": ("reject", "福建省条例定义×天津市条例适用——跨省地域不对齐（P4 型）"),
    "采掘施工企业": ("reject", "B 25 条『为矿山企业提供采掘工程服务的采掘施工企业』自含语义——B 半自足"),
}

TARGET_N = 20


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


def ctx(text: str, anchor: str, before: int = 0, after: int = 0) -> str:
    i = text.find(anchor)
    if i < 0:
        raise SystemExit(f"锚句未命中: {anchor[:40]}")
    return text[max(0, i - before):i + len(anchor) + after]


def span_between(text: str, start_anchor: str, end_anchor: str) -> str:
    """起止锚精确切片（避免溢出到相邻条款）。"""
    i = text.find(start_anchor)
    j = text.find(end_anchor, i)
    if i < 0 or j < 0:
        raise SystemExit(f"起止锚未命中: {start_anchor[:30]} / {end_anchor[:30]}")
    return text[i:j + len(end_anchor)]


def update_cache(docs: dict[str, str]) -> ChainReviewCache:
    """105446 判定入缓存（引用链 12 条 + 定义/对齐新 keep 2 条）。"""
    cache = ChainReviewCache(CACHE_PATH)
    doc_fps = per_doc_fingerprints(docs)
    ref_chains = {c.chain_id: c for c in mine_explicit_reference_chains(docs)}
    for cid, (verdict, reason) in VERDICTS_105446.items():
        chain = ref_chains.get(cid)
        if chain is None:
            raise SystemExit(f"判定链不在扫描产出: {cid}")
        cache.put(chain, doc_fps, verdict, [reason], reviewed_at="105446")
    # 尾矿库定义链（term_definition 产物中定位）
    tail = None
    for c in mine_term_definition_chains(docs):
        if c.bridge_key == "尾矿库" and "e35a3953" in c.b_doc_id:
            tail = c
            break
    if tail is None:
        raise SystemExit("尾矿库定义链未在扫描产出")
    cache.put(tail, doc_fps, "keep", [DEF_VERDICTS["尾矿库|高铁"][1]], reviewed_at="105446")
    cache.save()
    return cache, tail


def build_new_specs(docs: dict[str, str], tail_chain):
    A_PAY = next(d for d in docs if "a8b8b74f" in d)
    B_PAY = next(d for d in docs if "22d04312" in d)
    A_TAIL = tail_chain.a_doc_id
    B_RAIL = tail_chain.b_doc_id
    specs = []
    # —— N11 非银条例 49 ← 银行卡清算办法 52/43（特有义务→幅度） ——
    b52 = ctx(docs[B_PAY], "非银行支付机构违反本办法第四十三条规定的,中国人民银行依照"
                           "《非银行支付机构监督管理条例》第四十九条规定给予处罚。", 0, 0)
    a49 = span_between(docs[A_PAY],
                       "第四十九条 非银行支付机构违反本条例规定，有下列情形之一的",
                       "未按照规定设立分支机构。")
    specs.append({
        "task_id": "N11", "chain_id": "REF|a8b8b74f|22d04312|第四十九条",
        "question": "某非银行支付机构协助境外机构超范围从事人民币银行卡清算业务。"
                    "中国人民银行应当如何处罚？",
        "doc_a_id": B_PAY, "doc_b_id": A_PAY,
        "hop1": {"sub_question": "非银行支付机构协助境外机构超范围经营的，按该办法应如何处理？",
                 "evidence_span": b52,
                 "step_result": "违反本办法第四十三条规定，依照《非银行支付机构监督管理条例》"
                                "第四十九条规定给予处罚"},
        "hop2": {"sub_question": "《非银行支付机构监督管理条例》第四十九条规定何种处罚？",
                 "evidence_span": a49,
                 "step_result": "责令限期改正，给予警告、通报批评，没收违法所得；违法所得 10 万元"
                                "以上的可并处 1~5 倍罚款，不足 10 万元的并处 50 万元以下罚款；"
                                "情节严重或逾期不改正的限制部分支付业务或责令停业整顿"},
        "bridge_anchor": ["《非银行支付机构监督管理条例》第四十九条"],
        "chain": {"bridge_source": "explicit_reference", "b_consume": b52[:200]},
        "single_doc_ablation": {
            "only_A": "A 49 条清单为条例自身义务（未用『支付』字样/备案等），不含『协助境外机构"
                      "超范围经营』（B 43 条特有义务）——A 单篇无法定位",
            "only_B": "B 52 条仅转致条号，无警告/没收/罚款幅度"},
        "formal_identity": {
            "a": "《非银行支付机构监督管理条例》（语料 a8b8b74f 版本；06dc0cbc 为同法规另一版本，登记变体）",
            "b": "《银行卡清算机构管理办法》（央行/金监总局令〔2025〕第2号）",
            "适用": "全国性；主体=非银行支付机构（B 43 条明文含其义务，A 处罚对象同）——对齐"},
        "variant_register": "REF|06dc0cbc|22d04312|第四十九条（A 版本对）",
        "manual_review": {"verdict": "keep",
                          "reason": "105446 复核 keep（12 条未复核引用链人工消融）"},
    })
    # —— N12 尾矿库定义 → 高铁防护（定义→适用判定） ——
    a_def = span_between(docs[A_TAIL], "尾矿库，是指筑坝拦截谷口或者围地构成的",
                         "不包括核工业矿山尾矿库及电厂灰渣库。")
    b18 = span_between(docs[B_RAIL], "新建高速铁路用地与探矿权人的矿产资源勘查范围",
                       "确保矿山生产经营单位安全生产条件符合相关规定。")
    specs.append({
        "task_id": "N12", "chain_id": tail_chain.chain_id,
        "question": "某选矿企业筑坝拦截谷口形成一处场所，用于贮存金属矿石选别后排出的尾矿。"
                    "新建高速铁路线路用地拟跨越该场所的溃坝冲击范围。铁路建设单位应当如何处理？",
        "doc_a_id": A_TAIL, "doc_b_id": B_RAIL,
        "hop1": {"sub_question": "该筑坝贮存选别后尾矿的场所，按非煤矿山规章定义是否构成尾矿库？",
                 "evidence_span": a_def,
                 "step_result": "该场所构成尾矿库（筑坝拦截谷口贮存金属非金属矿石选别后尾矿的场所）"},
        "hop2": {"sub_question": "新建高速铁路用地与尾矿库溃坝冲击范围发生重叠或跨越的，"
                                 "铁路建设单位应如何处理？",
                 "evidence_span": b18,
                 "step_result": "应当与有关权利主体协商一致，签订安全协议，共同制定安全保障措施，"
                                "按照国家有关规定处理"},
        "bridge_anchor": ["尾矿库"],
        "chain": {"bridge_source": "term_definition", "b_consume": b18[:200]},
        "single_doc_ablation": {
            "only_A": "A 仅定义尾矿库，无高速铁路保护要求——处理规则无答案",
            "only_B": "B 以『尾矿库溃坝冲击范围』为判定前提且全文无尾矿库定义——"
                      "题面『筑坝贮存选别后尾矿的场所』未经定义无法确认为尾矿库"},
        "formal_identity": {
            "a": "《非煤矿矿山企业安全生产许可证实施办法》（定义条款）",
            "b": "《高速铁路安全防护管理办法》（第十八条）",
            "适用": "全国性；对象对齐（矿山安全设施×铁路防护，B 18 条明文以尾矿库为对象）"},
        "variant_register": "",
        "manual_review": {"verdict": "keep",
                          "reason": "105446 定义与后果配对再筛 keep（封闭列举版启发式）"},
    })
    return specs


def load_baseline_specs() -> list[dict]:
    specs = []
    with zipfile.ZipFile(ROOT / "d3_rescan_105341_specs.zip") as zf:
        specs.extend(json.loads(zf.read("d3_rescan_105341_specs.json"))["frozen_tasks"])
    with zipfile.ZipFile(ROOT / "d3_105439_specs8.zip") as zf:
        specs.extend(json.loads(zf.read("d3_105439_specs8.json"))["tasks"])
    assert len(specs) == 10
    return specs


def main() -> None:
    docs = load_docs()
    cache, tail_chain = update_cache(docs)
    counts = {}
    for e in cache.entries.values():
        counts[e.verdict] = counts.get(e.verdict, 0) + 1
    print(f"缓存更新后: {counts}")

    specs = load_baseline_specs() + build_new_specs(docs, tail_chain)

    def provider(kept_chains):
        kept_ids = {c.chain_id for c in kept_chains}
        return [s for s in specs if s.get("chain_id") in kept_ids]

    report = run_qad3_pipeline(docs, target_n=TARGET_N, budget=20573, mode="offline",
                               cache_path=CACHE_PATH, out_zip=OUT_ZIP,
                               specs_provider=provider)
    frozen_ids = [f["task_id"] for f in report["frozen"]["frozen"]]
    new_specs = [s for s in specs if s["task_id"] in ("N11", "N12")]
    ind = report["selection"]["independent_chains"]
    print(f"\n日常批次入口验收: 冻结 {frozen_ids}")
    print(f"可冻结题数 {len(frozen_ids)} | 独立规则链 {ind} | 距 {TARGET_N} 缺 "
          f"{report['selection']['shortfall']}")
    assert frozen_ids == [f"N{i}" for i in range(1, 13)], frozen_ids
    assert report["zip"]["verify_issues"] == []
    pending = report["manual_queue"]
    pend_ids = [p["chain_id"] for p in pending["unreviewed_chains"]
                if "无人工判定" not in p["why"]]
    print(f"集中待审（程序无法判断）: 缓存 pending {sum(1 for e in cache.entries.values() if e.verdict == 'pending')}"
          f" 条（K8 消保56(八)语料缺陷、消保条例50 封闭列举扩展效力）")

    summary = {
        "version": "s2-qad3-pipeline/1.0.0-105440 @105446 收口",
        "freezable_tasks": len(frozen_ids), "independent_chains": ind,
        "gap_to_20": report["selection"]["shortfall"],
        "baseline_kept": "N1-N10（105439 十题原样保留）",
        "new_this_round": {"N11": "非银条例49←银行卡清算办法52/43（明确引用复核 keep）",
                            "N12": "尾矿库定义→高铁防护18条（定义与后果配对 keep）"},
        "method_coverage": {
            "explicit_reference": "12 条未复核全部判定完毕（keep1/pending1/reject10）——引用桥人工复核闭环",
            "term_definition": "封闭列举/分档再筛 1046→7（keep1/reject6）——定义桥榨干",
            "scope_alignment": "同域档位×后果探查增量 0——语料内等级体系仅出租考核族（已消费/搁置）",
        },
        "must_source_gaps": [
            "反恐法 86/88/91、邮政法 52/53/73、消防法 59/65/69、食品安全法 122-132（S1 首批缺正文）",
            "消保法 56 条(八)项语料缺行（K8 已就绪，修复即 +1）",
            "消保条例 50 条封闭列举扩展效力确认（K9 pending）",
        ],
        "not_started": "生成未启动（D3 调用继续搁置）；账本不记回放运行（105440 口径）",
    }
    # 交付包：管线验收报告 + 新增两题规格全文 + 摘要（SUMS 重算复验）
    with zipfile.ZipFile(OUT_ZIP) as zf:
        pipeline_report = zf.read("pipeline_report.json")
    members = {"pipeline_report.json": pipeline_report.decode("utf-8"),
               "new_specs_105446.json": json.dumps(
                   {"version": "s2-qad3-pipeline/1.0.0-105440 @105446",
                    "note": "本轮新增两题规格（基线 N1-N10 原样保留于 105341/105439 规格包）",
                    "tasks": new_specs}, ensure_ascii=False, indent=1)}
    summary["zip_sha256"] = ""
    members["batch_summary_105446.json"] = json.dumps(summary, ensure_ascii=False, indent=1)
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    issues = verify_zip_sha256sums(OUT_ZIP)
    assert issues == [], issues
    zip_sha = hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()
    print(f"\n交付包 {OUT_ZIP.name}: 成员 {list(members)} | sha256={zip_sha[:16]}… | SUMS 复验零问题")
    print("未启动生成；零模型调用。")


if __name__ == "__main__":
    main()
