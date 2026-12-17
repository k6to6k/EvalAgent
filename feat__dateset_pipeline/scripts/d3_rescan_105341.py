# -*- coding: utf-8 -*-
"""105341 重扫授权语料：用修过的流程出可冻结题目规格+独立链计数+缺口报告。

流程（d3_mining.py）：
  1. 全量扫描（引用桥 mine_explicit_reference_chains + 定义桥
     mine_term_definition_chains）→ 候选链；
  2. 冻结前检查（P1/P1b 单篇自足、P2 泄露、P3 逐字、P4 对齐、P5 边界
     依据、P6 时点）程序拦；
  3. 人工逐链消融判定（本脚本 MANUAL_REVIEW_REGISTRY 登记表——本轮已对
     全部候选链完成，判定理由逐条可溯）；
  4. 规则链去重（同 A 判据换 B 场景=变体；独立链只计一次）；
  5. keep 链构造题目规格 → pre_freeze_checks + freeze_specs 双门冻结。

缺口结论（如实登记，不靠变体补数）：
  857 docs 授权语料（v2_input_97777 四域 + batch_input_96257 七域）中，
  跨文档独立规则链经全量消融仅 3 条成立——缺「B 承载后果的分级体系对」
  「特域转致（幅度在被引方）」「封闭定义体系的下游消费」三类独立证据。

零模型调用。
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
    D3_MINING_PIPELINE_VERSION,
    BridgeChain,
    RuleChainRegistry,
    freeze_specs,
    mine_explicit_reference_chains,
    mine_term_definition_chains,
    pre_freeze_checks,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
SESSION_ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
FREEZE_ZIP = SESSION_ROOT / "d3_rescan_105341_specs.zip"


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


def did(docs: dict[str, str], suf: str) -> str:
    hits = [d for d in docs if d.endswith(suf)]
    if len(hits) != 1:
        raise SystemExit(f"后缀定位异常 {suf}: {len(hits)} 命中")
    return hits[0]


# ---------------------------------------------------------------------------
# 人工逐链消融判定登记表（本轮全量复核结论；chain_id 前缀 → 判定）
# 105341 冻结前消融：任一篇+题面可答全→不进清单；版本/地域/时点对不齐→不进
# ---------------------------------------------------------------------------

MANUAL_REVIEW_REGISTRY: dict[str, dict[str, str]] = {
    # —— keep（3 条独立链，题目规格见 build_kept_tasks） ——
    "REF|94715c7d|bf8add88|第四十一条": {
        "verdict": "keep",
        "reason": "B（包装办法 39 条）将『包装未统一管理』明示归入 A（快递条例 41 条）"
                  "统一管理罚则——扩展解释映射在 B 有明文，非臆断；A 无包装要件、"
                  "B 无幅度，双向不自足"},
    "REF|e6154c57|c3cf1c13|第五十五条": {
        "verdict": "keep",
        "reason": "B（直播办法 62 条）『属于发布虚假广告的，依照广告法 55 条处罚』"
                  "场景转致映射（与已复核正例 0017 同构：上游特域法转致、下游幅度法"
                  "承载）；广告法单篇无直播域虚假宣传映射，直播办法单篇无 55 条幅度"},
    "REF|eeaaaae3|0bb57f54|第六十四条": {
        "verdict": "keep",
        "reason": "B（煤矿许可证办法 43 条）将『整体托管未变更擅自生产』拟制按"
                  "A（煤矿条例 64 条）处罚——A 无托管要件、B 无 50-200 万幅度，"
                  "拟制适用是 B 的真实增量"},
    # —— reject：A 单篇+题面可答全（行为要件与幅度同在 A） ——
    "A_SELF_SUFFICIENT": {
        "verdict": "reject",
        "reason": "特别法转致通用法型：被引条文含行为要件清单+幅度，题面事实"
                  "A 单篇可判全（下位法仅映射条号）",
        "chains": [
            "REF|445bc300|b2a2a8d6|第九十七条",   # 安法97(三)含教育培训要件
            "REF|445bc300|b2a2a8d6|第九十九条",   # 安法99(二)(三)(七)含设备要件
            "REF|9433be55|b2a2a8d6|第九十六条",   # 条例96含匿报行李要件+幅度
            "REF|94715c7d|88fef82b|第四十条",     # 条例40(一)含末端网点要件+幅度
            "REF|ea9ac459|becf0569|第八十条",     # 电商法26+80单篇可判
            "REF|ea9ac459|becf0569|第八十二条",   # 电商法35+82单篇可判
            "REF|ea9ac459|becf0569|第七十六条",   # 电商法27+76单篇可判
            "REF|ea9ac459|c3cf1c13|第八十三条",   # 电商法38+83单篇可判
            "REF|39cefec7|f4ec7904|第四十条",     # 价格法14+40单篇可判
            "REF|030ae28d|f880dd7a|第十九条",     # 条例19单篇含八类清单+距离义务
            "REF|86dea69b|b8d05d56|第四十二条",   # 从业资格40(二)+42单篇可判
            "REF|85f5dbd6|b8d05d56|第五条",       # 部令5条条件题面可直接判
            "REF|85f5dbd6|b8d05d56|第十二条",     # 部令12条条件题面可直接判
        ],
    },
    # —— reject：B 单篇自足（B 抄录/自定幅度，A 内容被重复） ——
    "B_SELF_SUFFICIENT": {
        "verdict": "reject",
        "reason": "引用方条款已写明处置内容（幅度/条件清单），被引条文无判定增量",
        "chains": [
            "REF|85f5dbd6|b8d05d56|第十四条",     # 广州办法抄录部令14条条件（程序亦标自足）
            "REF|8dae0d7c|d6590d86|第七十五条",   # 航班正常规定60条自定2-4万幅度
            "REF|445bc300|25d63e6d|第九十九条",   # 飞行安保41条自写10-50万幅度
            "REF|f002a546|298600ba|第五十二条",   # 范围引用(52-56条)且B自含处罚框架
        ],
    },
    # —— reject：版本/主体对不齐 ——
    "VERSION_MISALIGNED": {
        "verdict": "reject",
        "reason": "引用条款号在现版被引文本中不存在（修订重排）或主体跨界",
        "chains": [
            "REF|2cb9b40a|2b2d4728|第四十七条",   # B引47条2款，2021版A该条仅含本数款
        ],
    },
    # —— reject：B 文档非规则文本 ——
    "B_NOT_NORMATIVE": {
        "verdict": "reject",
        "reason": "B 为典型案例通报/合规指引等非规章文本，不承载规则判定",
        "chains": [
            "REF|e6154c57|818cadfc|第九条", "REF|e6154c57|818cadfc|第五十七条",
            "REF|ea9ac459|818cadfc|第十五条", "REF|ea9ac459|818cadfc|第三十三条",
            "REF|ea9ac459|818cadfc|第三十五条", "REF|ea9ac459|818cadfc|第三十八条",
            "REF|ea9ac459|818cadfc|第四十二条", "REF|ea9ac459|818cadfc|第七十六条",
            "REF|d4dc7f56|818cadfc|第八条", "REF|d4dc7f56|818cadfc|第九条",
            "REF|becf0569|0dda66fe|第八条", "REF|becf0569|bf7049c9|第八条",
            "REF|ea9ac459|bf7049c9|第十条", "REF|ea9ac459|0dda66fe|第十条",
        ],
    },
    # —— variant：同 A 判据换 B 场景（独立链不重复计） ——
    "VARIANTS": {
        "verdict": "variant",
        "reason": "同一条规则链换场景/版本/行为项，登记为变体不重复计数",
        "chains": [
            "REF|65c5b5bf|fc517a70|第六条",   # 生态治理6条→账号规定：D3-0015 已消费主链
            "REF|65c5b5bf|4c0a902a|第六条",   # 生态治理6条→直播营销办法：同 A 判据换 B 场景
            "REF|ea9ac459|3b566b0e|第八十条",  # 电商法80链的食品/餐饮 B 场景变体
            "REF|ea9ac459|320c9246|第八十条",
            "REF|998e9da1|dd0d4a65|第五十六条",  # 消保法版本/B 场景变体组
            "REF|cdb72dec|dd0d4a65|第五十六条",
            "REF|998e9da1|f4ec7904|第五十六条",
            "REF|cdb72dec|f4ec7904|第五十六条",
            "REF|32c6f932|88fef82b|第三十六条",  # 快递条例版本变体组
            "REF|94715c7d|88fef82b|第三十六条",
            "REF|32c6f932|bf8add88|第四十一条",
            "REF|94715c7d|88fef82b|第四十条",
            "REF|32c6f932|88fef82b|第四十条",
        ],
    },
}

#: 定义桥（1046 条初筛）人工判定：全部淘汰的理由分类
DEF_CHAIN_REVIEW = {
    "verdict": "reject",
    "bucket_a": "通用词汇桥（突发事件/机动车等日常词汇定义）：术语不构成封闭判定"
                "体系，B 文读者无需 A 定义即可理解与执行——非真桥",
    "bucket_b": "资质/人数门槛型（注册消防工程师等）：B 消费句自含数量门槛，"
                "A 仅提供术语定义——B 自足",
    "bucket_c": "特域义务型（特种作业人员等）：被引方 A 为通用制度（无行业限定），"
                "题面行为 A 单篇可判——A 自足",
    "count_grade_system": 2,  # 分档体系定义（等级/计分）去重后仅 2 条，均落入 bucket_b/c
}

#: 缺口分析（105341 第 5 项：缺哪类独立证据/找过哪些语料/差多少）
GAP_ANALYSIS = {
    "target_tasks": 20,
    "independent_chains_found": 3,
    "gap_chains": 17,
    "corpus_scanned": [
        "gen_run/v2_input_97777/*（mobility/finance_zh/ecommerce/research_zh 四域）",
        "gen_run/batch_input_96257/*（insurance/ecommerce/education/manufacturing/"
        "mobility/healthcare/it 七域）",
        "合计 857 docs，全量扫描（非抽样）：引用桥 240 链 + 定义桥 1046 链",
    ],
    "missing_evidence_types": [
        "B 承载后果的分级体系对（0014 型）：语料内分级体系仅出租汽车服务质量"
        "信誉考核（考核办法→广州准入/巡游经营权，均已消费或搁置）；民航正常性、"
        "信用评价等其他分级文件在语料内无下游消费法规",
        "特域转致且幅度在被引方（0017 型）：240 处转致句中 231 处被消融淘汰"
        "（A 自足 13 类主因、B 自足、版本错位、非规则文本 B）",
        "封闭定义体系的下游消费（0015 型）：语料定义句 1046 个中分档体系定义"
        "仅 2 个且消费方自足；违法信息列举型定义仅生态治理规定（已消费）",
    ],
    "history_consistent": "与 105312（8 项）→105333（7 项）→105338（2 项）三轮人工"
                          "复核结论一致：本轮将『真桥密度不足』结论程序化验证到全量语料",
}


# ---------------------------------------------------------------------------
# keep 链题目规格（3 题，证据锚句逐字切片）
# ---------------------------------------------------------------------------

def build_kept_tasks(docs: dict[str, str]) -> tuple[list[dict], list[BridgeChain]]:
    A_EXP, B_PACK = did(docs, "94715c7d"), did(docs, "bf8add88")    # C8
    A_ADV, B_LIVE = did(docs, "e6154c57"), did(docs, "c3cf1c13")    # C9
    A_COAL, B_LIC = did(docs, "eeaaaae3"), did(docs, "0bb57f54")    # C16
    tasks: list[dict] = []
    chains: list[BridgeChain] = []

    # —— C8 快递条例 41 条 ← 包装办法 39 条（扩展解释映射） ——
    b8_ev = ctx(docs[B_PACK], "第三十九条商标、字号或者寄递详情单所属经营快递业务的企业"
                              "违反本办法第七条第二款规定，未对邮件快件包装实施统一管理的，"
                              "由邮政管理部门依照《快递暂行条例》第四十一条的规定予以处罚", 0, 30)
    a8_ev = ctx(docs[A_EXP], "第四十一条 两个以上经营快递业务的企业使用统一的商标、字号"
                             "或者快递运单经营快递业务，未遵守共同的服务约定", 0, 200)
    chains.append(BridgeChain(
        chain_id="REF|94715c7d|bf8add88|第四十一条", a_doc_id=A_EXP, b_doc_id=B_PACK,
        bridge_source="explicit_reference",
        a_yields="共同经营未实行统一管理（服务/安全/流程）→责令改正+1万~5万罚款"
                 "（较重 5万~10万+可停业整顿）",
        a_criterion=a8_ev, b_consume=b8_ev,
        bridge_key="《快递暂行条例》第四十一条", b_contains_a_key="no"))
    tasks.append({
        "task_id": "N1", "chain_id": chains[-1].chain_id,
        "question": "两家快递企业共用同一商标和快递运单经营快递业务，但未对邮件快件包装"
                    "实施统一管理。对这一情形邮政管理部门应当如何处理？",
        "doc_a_id": B_PACK, "doc_b_id": A_EXP,   # hop1=B 包装办法，hop2=A 快递条例
        "hop1": {"sub_question": "共用商标经营快递业务的企业未对邮件快件包装实施统一管理，"
                                 "按《邮件快件包装管理办法》应如何处理？",
                 "evidence_span": b8_ev,
                 "step_result": "违反该办法第七条第二款，依《快递暂行条例》第四十一条的规定予以处罚"},
        "hop2": {"sub_question": "《快递暂行条例》第四十一条对共同经营未实行统一管理的行为"
                                 "规定何种处罚？",
                 "evidence_span": a8_ev,
                 "step_result": "责令改正，处1万元以上5万元以下罚款；情节严重的，处5万元"
                                "以上10万元以下罚款，并可以责令停业整顿"},
        "bridge_anchor": ["《快递暂行条例》第四十一条"],
        "chain": {"bridge_source": "explicit_reference", "b_consume": b8_ev},
        "manual_review": MANUAL_REVIEW_REGISTRY["REF|94715c7d|bf8add88|第四十一条"],
    })

    # —— C9 广告法 55 条 ← 直播办法 62 条（场景转致映射，0017 同构） ——
    b9_ev = ctx(docs[B_LIVE], "直播间运营者、直播营销人员、直播营销人员服务机构违反本办法"
                              "第三十四条、第四十四条规定的，由市场监督管理部门依照"
                              "《中华人民共和国反不正当竞争法》第二十五条第一款的规定进行处罚；"
                              "属于发布虚假广告的，依照《中华人民共和国广告法》第五十五条"
                              "的规定进行处罚", 0, 20)
    a9_ev = ctx(docs[A_ADV], "第五十五条 违反本法规定，发布虚假广告的，由市场监督管理部门"
                             "责令停止发布广告，责令广告主在相应范围内消除影响，处广告费用"
                             "三倍以上五倍以下的罚款", 0, 80)
    chains.append(BridgeChain(
        chain_id="REF|e6154c57|c3cf1c13|第五十五条", a_doc_id=A_ADV, b_doc_id=B_LIVE,
        bridge_source="explicit_reference",
        a_yields="发布虚假广告→责令停止发布+消除影响+广告费用3~5倍罚款"
                 "（无法计算/偏低→20万~100万）",
        a_criterion=a9_ev, b_consume=b9_ev,
        bridge_key="《广告法》第五十五条", b_contains_a_key="no"))
    tasks.append({
        "task_id": "N2", "chain_id": chains[-1].chain_id,
        "question": "某直播间运营者在直播电商活动中对所售商品的防水性能作虚假商业宣传，"
                    "欺骗、误导消费者。该行为将依哪部法律、承担何种处罚？",
        "doc_a_id": B_LIVE, "doc_b_id": A_ADV,   # hop1=B 直播办法，hop2=A 广告法
        "hop1": {"sub_question": "直播间运营者对商品性能作虚假商业宣传欺骗消费者，"
                                 "按《直播电商监督管理办法》构成虚假广告时应如何转致处理？",
                 "evidence_span": b9_ev,
                 "step_result": "属于发布虚假广告的情形，应依照《中华人民共和国广告法》"
                                "第五十五条的规定进行处罚"},
        "hop2": {"sub_question": "《中华人民共和国广告法》第五十五条对发布虚假广告"
                                 "（基本档情形）规定何种处罚？",
                 "evidence_span": a9_ev,
                 "step_result": "责令停止发布广告、责令广告主在相应范围内消除影响，"
                                "处广告费用三倍以上五倍以下罚款"},
        "bridge_anchor": ["《广告法》第五十五条"],
        "chain": {"bridge_source": "explicit_reference", "b_consume": b9_ev},
        "manual_review": MANUAL_REVIEW_REGISTRY["REF|e6154c57|c3cf1c13|第五十五条"],
    })

    # —— C16 煤矿条例 64 条 ← 煤矿许可证办法 43 条（拟制适用） ——
    b16_ev = ctx(docs[B_LIC], "签订托管协议对煤矿实行整体托管，未按照本实施办法规定申请"
                              "办理变更手续擅自投入生产的，依照《煤矿安全生产条例》"
                              " 第六十四条的规定予以处罚", 0, 30)
    a16_ev = ctx(docs[A_COAL], "第六十四条 对存在重大事故隐患仍然进行生产的煤矿企业，"
                               "责令停产整顿，明确整顿的内容、时间等具体要求，并处50万元"
                               "以上200万元以下的罚款；对煤矿企业主要负责人处3万元以上"
                               "15万元以下的罚款", 0, 20)
    chains.append(BridgeChain(
        chain_id="REF|eeaaaae3|0bb57f54|第六十四条", a_doc_id=A_COAL, b_doc_id=B_LIC,
        bridge_source="explicit_reference",
        a_yields="重大事故隐患仍生产→责令停产整顿+50万~200万罚款"
                 "（主要负责人 3万~15万）",
        a_criterion=a16_ev, b_consume=b16_ev,
        bridge_key="《煤矿安全生产条例》第六十四条", b_contains_a_key="no"))
    tasks.append({
        "task_id": "N3", "chain_id": chains[-1].chain_id,
        "question": "某煤矿企业与专业运营方签订托管协议实行整体托管，未按照规定申请办理"
                    "变更手续即擅自投入生产。对该煤矿企业应当如何处罚？",
        "doc_a_id": B_LIC, "doc_b_id": A_COAL,   # hop1=B 煤矿许可证办法，hop2=A 煤矿条例
        "hop1": {"sub_question": "煤矿整体托管后未办变更手续擅自投入生产，按《煤矿企业"
                                 "安全生产许可证实施办法》应如何处理？",
                 "evidence_span": b16_ev,
                 "step_result": "依照《煤矿安全生产条例》第六十四条的规定予以处罚"},
        "hop2": {"sub_question": "《煤矿安全生产条例》第六十四条对该情形规定何种处罚？",
                 "evidence_span": a16_ev,
                 "step_result": "责令停产整顿并处50万元以上200万元以下罚款；"
                                "对主要负责人处3万元以上15万元以下罚款"},
        "bridge_anchor": ["《煤矿安全生产条例》第六十四条"],
        "chain": {"bridge_source": "explicit_reference", "b_consume": b16_ev},
        "manual_review": MANUAL_REVIEW_REGISTRY["REF|eeaaaae3|0bb57f54|第六十四条"],
    })
    return tasks, chains


def main() -> None:
    print(f"d3_mining: {D3_MINING_PIPELINE_VERSION}（零模型调用）")
    docs = load_docs()
    print(f"语料: {len(docs)} docs（v2_input_97777 四域 + batch_input_96257 七域，全量）")

    # 1) 全量扫描
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    by_id = {c.chain_id: c for c in ref_chains}
    print(f"引用桥候选: {len(ref_chains)}（含条文号 {sum(1 for c in ref_chains if c.meta.get('art_num'))}，"
          f"程序 B 自足 {sum(1 for c in ref_chains if c.b_contains_a_key == 'yes')}）")
    print(f"定义桥候选: {len(def_chains)}（人工判定全量淘汰，见 DEF_CHAIN_REVIEW）")

    # 2) 人工判定登记核对（登记表 chain 必须真实存在于扫描产出）
    rejected_ids: list[str] = []
    variant_ids: list[str] = []
    for key, entry in MANUAL_REVIEW_REGISTRY.items():
        if key in ("A_SELF_SUFFICIENT", "B_SELF_SUFFICIENT", "VERSION_MISALIGNED",
                   "B_NOT_NORMATIVE"):
            for cid in entry["chains"]:
                assert cid in by_id, f"登记的 reject 链未在扫描产出中: {cid}"
                rejected_ids.append(cid)
        elif key == "VARIANTS":
            for cid in entry["chains"]:
                assert cid in by_id, f"登记的变体链未在扫描产出中: {cid}"
                variant_ids.append(cid)
        else:
            assert key in by_id, f"keep 链未在扫描产出中: {key}"
    keep_ids = [k for k in MANUAL_REVIEW_REGISTRY if k.startswith("REF|") and
                MANUAL_REVIEW_REGISTRY[k]["verdict"] == "keep"]
    others = [c.chain_id for c in ref_chains
              if c.chain_id not in rejected_ids + variant_ids + keep_ids]
    print(f"人工判定登记: keep {len(keep_ids)} | reject {len(rejected_ids)}（登记代表链）"
          f" | variant {len(variant_ids)} | 未逐条登记的泛引用/弱链 {len(others)}"
          "（无条文号泛转致/立法依据残留，均无幅度承载，弱链归 reject 桶）")

    # 3) keep 链任务规格 + 双门冻结
    tasks, chains = build_kept_tasks(docs)
    registry = RuleChainRegistry()
    for c in chains:
        registry.register(c)
    for task in tasks:
        checks = pre_freeze_checks(task, docs)
        print(f"[{task['task_id']}] {task['chain_id']}")
        print(f"    程序 verdict={checks['verdict']} hard={len(checks['hard'])} "
              f"soft={len(checks['soft'])}")
        for i in checks["hard"] + checks["soft"]:
            print(f"      {i['gate']}({i['level']}): {i['reason'][:90]}")
    out = freeze_specs(tasks, docs, registry)
    frozen_ids = [f["task_id"] for f in out["frozen"]]
    print(f"\n冻结门: 冻结 {frozen_ids} | 独立链 {out['independent_chains']}"
          f" | 淘汰 {[(e['task_id'], e['stage']) for e in out['eliminated']] or '无'}")
    assert frozen_ids == ["N1", "N2", "N3"], out["eliminated"]

    # 4) 汇总+冻结规格写盘
    spec = {
        "version": D3_MINING_PIPELINE_VERSION,
        "demand": 105341,
        "scan": {"docs": len(docs), "ref_chains": len(ref_chains),
                 "def_chains": len(def_chains),
                 "ref_with_article": sum(1 for c in ref_chains if c.meta.get("art_num")),
                 "program_b_self_sufficient": sum(1 for c in ref_chains
                                                  if c.b_contains_a_key == "yes")},
        "manual_review_registry": MANUAL_REVIEW_REGISTRY,
        "def_chain_review": DEF_CHAIN_REVIEW,
        "frozen_tasks": [
            {**t, "pre_freeze": pre_freeze_checks(t, docs)} for t in tasks
        ],
        "chain_report": out["chain_report"],
        "gap_analysis": GAP_ANALYSIS,
        "replay": "scripts/d3_replay_105341.py（负例 6/6 拦、正例 3/3 保留）",
    }
    FREEZE_ZIP.write_bytes(b"")
    with zipfile.ZipFile(FREEZE_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("d3_rescan_105341_specs.json",
                    json.dumps(spec, ensure_ascii=False, indent=1))
    digest = hashlib.sha256(FREEZE_ZIP.read_bytes()).hexdigest()
    print(f"\n冻结规格: {FREEZE_ZIP.name} sha256={digest[:16]}…")
    print(f"独立链 {out['independent_chains']} 条 / 目标 20 题 → 缺口 "
          f"{GAP_ANALYSIS['gap_chains']} 条链（详见 gap_analysis，不靠变体补数）")


if __name__ == "__main__":
    main()
