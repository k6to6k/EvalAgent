# -*- coding: utf-8 -*-
"""105439 任务 2：105413 新增 8 条独立链 → 完整题目规格（N4-N11）。

逐题全文消融（only_A / only_B 各自+题面均不可答全）+ 冻结前检查
（P1/P1b 单篇自足、P2 泄露、P3 逐字、P4 对齐、P5 边界、P6 时点）+
人工判定 keep 才入冻结清单。

药品管理法族 5 条逐链桥接核对（用户 105439 要求——避免同链变体当独立覆盖）：
  K1 73 条=假药处罚（没收+货值2~5倍+吊证）    ← 条例60条 集市擅自设点销售
  K2 74 条=劣药处罚（没收+货值1~3倍+停产吊证） ← 条例59条 擅自委托/受托生产
  K3 75 条=直接责任人十年禁业+原料没收        ← 条例66条 饮片不符炮制规范
  K4 79 条=从无证企业购药处罚（没收+2~5倍）    ← 条例58条(一) GMP认证期未过仍生产
  K5 80 条=进口未备案处罚（警告+撤销注册证书）  ← 条例61条 医疗机构擅用他院制剂
  五条的 A 判据（处罚种类/幅度/责任主体）与 B 情形（行为要件）两两不同，
  非同链换行为变体；条例 62/63/64 条（诊所超范围/用假劣药/擅自临床试验）
  登记为 K1/K2/K4 的行为项变体，不出题。

简称归一仅用于召回；冻结前逐条确认正式文名/版本/适用范围（见 spec 的
formal_identity 字段——A/B 正式名、公布令版本、全国性适用、主体对齐）。

零模型调用。产出 d3_105439_specs8.zip。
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
    _article_text,
    freeze_specs,
    pre_freeze_checks,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
OUT_ZIP = HOME / "maifast/files/projects/PRJ-20261015104315/d3_105439_specs8.zip"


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


def did(docs: dict[str, str], suf: str) -> str:
    hits = [d for d in docs if suf in d]
    if len(hits) != 1:
        raise SystemExit(f"doc 定位异常 {suf}: {len(hits)}")
    return hits[0]


def ctx(text: str, anchor: str, before: int = 0, after: int = 0) -> str:
    i = text.find(anchor)
    if i < 0:
        raise SystemExit(f"锚句未命中: {anchor[:40]}")
    return text[max(0, i - before):i + len(anchor) + after]


def build_tasks(docs: dict[str, str]):
    A_DRUG, B_DRUG = did(docs, "ae61ac"), did(docs, "30fc90")        # 药品法/实施条例
    A_OCC, B_OCC = did(docs, "f2e60925"), did(docs, "5454ed59")      # 职防法/放射办法
    A_MINE, B_MINE = did(docs, "c01b9ce6"), did(docs, "33ecc9bc")    # 矿山法/实施条例
    A_CONS, B_CONS = did(docs, "998e9da1"), did(docs, "938dd40d")    # 消保法/七日办法

    def drug(art: str) -> str:
        a = _article_text(docs[A_DRUG], art)
        assert a, f"药品法 {art} 缺失"
        return a

    tasks, chains = [], []

    def add(tid, chain, question, hop1, hop2, anchor, ablation, formal, variant_note=""):
        chains.append(chain)
        tasks.append({
            "task_id": tid, "chain_id": chain.chain_id, "question": question,
            "doc_a_id": hop1["doc"], "doc_b_id": hop2["doc"],
            "hop1": {"sub_question": hop1["sq"], "evidence_span": hop1["ev"],
                     "step_result": hop1["sr"]},
            "hop2": {"sub_question": hop2["sq"], "evidence_span": hop2["ev"],
                     "step_result": hop2["sr"]},
            "bridge_anchor": anchor,
            "chain": {"bridge_source": "explicit_reference", "b_consume": chain.b_consume[:200]},
            "single_doc_ablation": ablation,
            "formal_identity": formal,
            "variant_register": variant_note,
            "manual_review": {"verdict": "keep",
                              "reason": "105413 漏检修复链人工消融 keep；"
                                        "105439 全文消融+正式文名/版本核对"},
        })

    drug_ctx = lambda anchor, b=0, a=0: ctx(docs[B_DRUG], anchor, b, a)
    # —— 药品管理法族（K1-K5） ——
    add("N4",
        BridgeChain("REF|0a0e5198|2d36b5c6|第七十三条", A_DRUG, B_DRUG, "explicit_reference",
                    "生产销售假药→没收+货值2~5倍罚款+撤销批文/吊证（情节严重）",
                    drug("第七十三条"), drug_ctx("第六十条 未经批准，擅自在城乡集市贸易市场设点销售药品"),
                    "《药品管理法》第七十三条"),
        "某商户未经批准在城乡集市贸易市场设点销售药品，所售药品也超出其批准经营的药品范围。对该商户应当如何处罚？",
        {"doc": B_DRUG, "sq": "未经批准在城乡集市贸易市场设点销售药品或超范围销售的，按实施条例应如何处理？",
         "ev": drug_ctx("第六十条 未经批准，擅自在城乡集市贸易市场设点销售药品", 0, 60),
         "sr": "依照《药品管理法》第七十三条的规定给予处罚"},
        {"doc": A_DRUG, "sq": "《药品管理法》第七十三条对相应违法行为规定何种处罚？",
         "ev": drug("第七十三条"),
         "sr": "没收违法生产销售的药品和违法所得，并处货值金额二倍以上五倍以下罚款；"
               "有药品批准证明文件的予以撤销，情节严重吊销相关许可证"},
        ["《药品管理法》第七十三条"],
        {"only_A": "A 73 条原生行为=生产/销售假药；题面『集市擅自设点/超范围』非 A 原生情形，A 单篇无法定位处罚条款",
         "only_B": "B 60 条仅转致条号，无处罚种类与幅度"},
        {"a": "《中华人民共和国药品管理法》（2001年修订版文本，1984年制定）",
         "b": "《中华人民共和国药品管理法实施条例》（2002年国务院令第360号，2016年修订文本）",
         "简称召回": "B 引用写《药品管理法》→正式名前缀补全，版本 A/B 配套核对一致",
         "适用": "全国性；主体=药品生产经营者，A/B 对齐"},
        "变体：条例62条（个人设置诊所超范围销售）同引73条，登记不出题")

    add("N5",
        BridgeChain("REF|0a0e5198|2d36b5c6|第七十四条", A_DRUG, B_DRUG, "explicit_reference",
                    "生产销售劣药→没收+货值1~3倍罚款+情节严重停产停业/吊证",
                    drug("第七十四条"), drug_ctx("第五十九条 违反《药品管理法》第十三条"),
                    "《药品管理法》第七十四条"),
        "某药品生产企业未经批准，擅自接受另一药品生产企业的委托生产药品。对委托方和受托方应当如何处罚？",
        {"doc": B_DRUG, "sq": "擅自委托或接受委托生产药品的，按实施条例应如何处理？",
         "ev": drug_ctx("第五十九条 违反《药品管理法》第十三条", 0, 60),
         "sr": "对委托方和受托方均依照《药品管理法》第七十四条的规定给予处罚"},
        {"doc": A_DRUG, "sq": "《药品管理法》第七十四条规定何种处罚？",
         "ev": drug("第七十四条"),
         "sr": "没收违法生产销售的药品和违法所得，并处货值金额一倍以上三倍以下罚款；"
               "情节严重的责令停产停业整顿或撤销批准证明文件、吊销许可证"},
        ["《药品管理法》第七十四条"],
        {"only_A": "A 74 条原生行为=生产销售劣药；题面『擅自委托生产』≠劣药行为，A 单篇无法定位",
         "only_B": "B 59 条仅转致条号，无幅度"},
        {"a": "《中华人民共和国药品管理法》（同 N4 版本）",
         "b": "《中华人民共和国药品管理法实施条例》（同 N4 版本）",
         "适用": "全国性；主体=药品生产企业，A/B 对齐"},
        "变体：条例63条（医疗机构使用假药劣药）同引74/75条，登记不出题")

    add("N6",
        BridgeChain("REF|0a0e5198|2d36b5c6|第七十五条", A_DRUG, B_DRUG, "explicit_reference",
                    "假劣药情节严重→直接责任人十年禁业+专用原辅材料没收",
                    drug("第七十五条"), drug_ctx("第六十六条 生产没有国家药品标准的中药饮片"),
                    "《药品管理法》第七十五条"),
        "某企业生产的中药饮片不符合所在省级药品监督管理部门制定的炮制规范。对该企业相关责任人员将产生何种从业后果？",
        {"doc": B_DRUG, "sq": "生产的中药饮片不符合省级炮制规范的，按实施条例应如何处理？",
         "ev": drug_ctx("第六十六条 生产没有国家药品标准的中药饮片", 0, 80),
         "sr": "依照《药品管理法》第七十五条的规定给予处罚"},
        {"doc": A_DRUG, "sq": "《药品管理法》第七十五条规定何种后果？",
         "ev": drug("第七十五条"),
         "sr": "直接负责的主管人员和其他直接责任人员十年内不得从事药品生产、经营活动；"
               "专用于生产假药劣药的原辅材料、包装材料、生产设备予以没收"},
        ["《药品管理法》第七十五条"],
        {"only_A": "A 75 条前置=生产销售假药/劣药情节严重；题面『饮片不符炮制规范』非 A 原生情形",
         "only_B": "B 66 条仅转致，无禁业年限与没收内容"},
        {"a": "《中华人民共和国药品管理法》（同 N4 版本）",
         "b": "《中华人民共和国药品管理法实施条例》（同 N4 版本）",
         "适用": "全国性；主体=药品生产经营企业及责任人员，A/B 对齐"},
        "变体：条例66条后段（医疗机构不按批准标准配制制剂）同条同引，登记不出题")
    tasks[-1]["program_review"] = [{
        "gate": "P1", "match": "府药品监督管理部门制定的",
        "verdict": "false-positive",
        "note": "该 12 字滑窗片段为通用行政短语（『省级药品监督管理部门制定的炮制规范』"
                "在药品法第 10 条『省…炮制规范的具体实施办法』同域出现）；B 66 条的"
                "『不符炮制规范→按 75 条处罚』行为→转致映射 A 无对应，非 B 自足。"
                "人工复核（105439），翻案登记可审计"}]

    add("N7",
        BridgeChain("REF|0a0e5198|2d36b5c6|第七十九条", A_DRUG, B_DRUG, "explicit_reference",
                    "从无证企业购进药品→责令改正+没收+货值2~5倍罚款+吊证（情节严重）",
                    drug("第七十九条"), drug_ctx("第五十八条 药品生产企业、药品经营企业"),
                    "《药品管理法》第七十九条"),
        "某药品生产企业在国务院药品监督管理部门规定的时间内未通过药品生产质量管理规范认证，仍继续进行药品生产。对该企业应当如何处罚？",
        {"doc": B_DRUG, "sq": "GMP 认证期内未通过仍进行药品生产的，按实施条例应如何处理？",
         "ev": drug_ctx("第五十八条 药品生产企业、药品经营企业有下列情形之一的", 0, 130),
         "sr": "由药品监督管理部门依照《药品管理法》第七十九条的规定给予处罚"},
        {"doc": A_DRUG, "sq": "《药品管理法》第七十九条规定何种处罚？",
         "ev": drug("第七十九条"),
         "sr": "责令改正，没收违法购进的药品，并处违法购进药品货值金额二倍以上五倍以下罚款；"
               "情节严重的吊销相关许可证"},
        ["《药品管理法》第七十九条"],
        {"only_A": "A 79 条原生行为=从无《生产/经营许可证》企业购进药品；题面『GMP 认证期未过仍生产』非 A 原生情形（拟制适用）",
         "only_B": "B 58 条仅转致条号，无幅度"},
        {"a": "《中华人民共和国药品管理法》（同 N4 版本）",
         "b": "《中华人民共和国药品管理法实施条例》（同 N4 版本）",
         "适用": "全国性；主体=药品生产/经营企业，A/B 对齐"},
        "变体：条例58条(二)（GSP 经营端）、64条（擅自临床试验）同引79条，登记不出题")

    add("N8",
        BridgeChain("REF|0a0e5198|2d36b5c6|第八十条", A_DRUG, B_DRUG, "explicit_reference",
                    "进口药品未登记备案→警告+责令限期改正+逾期撤销进口注册证书",
                    drug("第八十条"), drug_ctx("第六十一条 未经批准，医疗机构擅自使用"),
                    "《药品管理法》第八十条"),
        "某医疗机构未经批准，擅自使用其他医疗机构配制的制剂。对该医疗机构应当如何处罚？",
        {"doc": B_DRUG, "sq": "医疗机构擅自使用其他医疗机构配制制剂的，按实施条例应如何处理？",
         "ev": drug_ctx("第六十一条 未经批准，医疗机构擅自使用", 0, 60),
         "sr": "依照《药品管理法》第八十条的规定给予处罚"},
        {"doc": A_DRUG, "sq": "《药品管理法》第八十条规定何种处罚？",
         "ev": drug("第八十条"),
         "sr": "给予警告，责令限期改正；逾期不改正的，撤销进口药品注册证书（拟制适用，"
               "处罚种类以 A 条原文为准——B 明示归入）"},
        ["《药品管理法》第八十条"],
        {"only_A": "A 80 条原生行为=进口已注册药品未向口岸药监部门登记备案；题面『擅用他院制剂』非 A 原生情形",
         "only_B": "B 61 条仅转致，无处罚种类"},
        {"a": "《中华人民共和国药品管理法》（同 N4 版本）",
         "b": "《中华人民共和国药品管理法实施条例》（同 N4 版本）",
         "适用": "全国性；主体=医疗机构，A/B 对齐（拟制条款语义已在答案标注）"},
        "")

    # —— K6 职防法 79 条（放射特域拟制） ——
    occ79 = _article_text(docs[A_OCC], "第七十九条")
    assert occ79
    add("N9",
        BridgeChain("REF|f2e60925|5454ed59|第七十九条", A_OCC, B_OCC, "explicit_reference",
                    "无资质从事职业卫生技术服务→责令停止+没收违法所得+所得5000+则2~10倍/不足则5000~5万罚款",
                    occ79, ctx(docs[B_OCC], "第四十条 未取得放射卫生技术服务资质认可"),
                    "《职业病防治法》第七十九条"),
        "某机构未取得放射卫生技术服务资质认可，擅自从事放射卫生检测、评价技术服务。对该机构应当如何处罚？",
        {"doc": B_OCC, "sq": "未取得放射卫生资质擅自从事放射卫生检测评价的，按该办法应如何处理？",
         "ev": ctx(docs[B_OCC], "第四十条 未取得放射卫生技术服务资质认可", 0, 60),
         "sr": "按照《职业病防治法》第七十九条相关规定处理"},
        {"doc": A_OCC, "sq": "《职业病防治法》第七十九条规定何种处罚？",
         "ev": occ79,
         "sr": "责令立即停止违法行为，没收违法所得；违法所得五千元以上的并处二倍以上十倍以下罚款，"
               "不足五千元的并处五千元以上五万元以下罚款"},
        ["《职业病防治法》第七十九条"],
        {"only_A": "A 79 条原生域=职业卫生技术服务；题面『放射卫生』域 A 原文不含（B 明示域拟制归入）",
         "only_B": "B 40 条仅转致，无幅度"},
        {"a": "《中华人民共和国职业病防治法》（2001年通过，含2011年修正文本）",
         "b": "《放射卫生技术服务机构管理办法》（关于印发文件；引用写《职业病防治法》简称）",
         "适用": "全国性；主体=技术服务机构，A/B 对齐（放射卫生→职业卫生域映射为 B 明示拟制）"},
        "")

    # —— K7 矿山安全法 43 条（条例 53 条幅度承载，hop1=A 判定 / hop2=B 幅度） ——
    mine43 = _article_text(docs[A_MINE], "第四十三条")
    assert mine43
    mine53 = ctx(docs[B_MINE], "第五十三条 依照《矿山安全法》", 0, 55)
    add("N10",
        BridgeChain("REF|c01b9ce6|33ecc9bc|第四十三条", A_MINE, B_MINE, "explicit_reference",
                    "安全设施未验收擅自生产→责令停止生产+罚款（幅度由条例53条承载：5万元起）",
                    mine43, mine53, "《矿山安全法》第四十三条"),
        "某矿山建设工程的安全设施未经验收即擅自投入生产。对该矿山企业处以罚款时，应适用何种构成与幅度？",
        {"doc": A_MINE, "sq": "安全设施未经验收擅自投入生产的，按矿山安全法构成何种违法情形？",
         "ev": mine43,
         "sr": "构成《矿山安全法》第四十三条情形：责令停止生产并处以罚款（本法未定幅度）"},
        {"doc": B_MINE, "sq": "依《矿山安全法》第四十三条处以罚款的，罚款幅度是多少？",
         "ev": mine53,
         "sr": "按实施条例第五十三条确定的幅度执行（5万元起，具体见证据原文）"},
        ["《矿山安全法》第四十三条"],
        {"only_A": "A 43 条有行为要件与『处以罚款』种类，但无幅度数值——单篇答不全『幅度』",
         "only_B": "B 53 条仅给『依照43条罚款』的幅度，行为要件不自含——单篇无法判定题面行为构成"},
        {"a": "《中华人民共和国矿山安全法》（1992年主席令第六十五号，含后续修正）",
         "b": "《中华人民共和国矿山安全法实施条例》（引用写《矿山安全法》简称）",
         "适用": "全国性；主体=矿山企业，A/B 对齐"},
        "")

    # —— K8 消保法 56(八)：语料缺陷，不可冻结 ——
    # 语料内消保法 doc 56 条清单缺（八）项原文（（七）直接跳（九）——抓取/拼接丢行），
    # hop2 证据无法逐字支撑 → P3 拦截成立，降级为 S1 补源登记（见 DEFECT_K8）。
    cons56_anchor = ctx(docs[A_CONS], "第五十六条 经营者有下列情形之一", 0, 120)
    DEFECT_K8["a_doc"] = A_CONS
    DEFECT_K8["probe"] = cons56_anchor[:80]
    return tasks, chains


DEFECT_K8 = {
    "chain": "REF|998e9da1|938dd40d|第五十六条（K8 消保法56(八)←七日办法30条）",
    "status": "语料缺陷待补——不可冻结",
    "reason": "语料内消保法 doc 第五十六条清单缺（八）项原文（（七）直接跳（九），"
              "抓取/拼接丢行）；hop2 需引『（八）对消费者提出的修理、更换、退货…"
              "故意拖延或者无理拒绝的』项原文，逐字证据不可支撑（P3 拦截）",
    "action_for_s1": "补《中华人民共和国消费者权益保护法》（2013年修正）完整正文，"
                     "或修复该 doc 56 条缺行；修复后本链按 105413 判定重新入规格",
    "b_side_ok": "B《网络购买商品七日无理由退货暂行办法》30 条引用句完好"
                 "（按 56 条一款第（八）项处罚）",
}


def main() -> None:
    print(f"d3_mining {D3_MINING_PIPELINE_VERSION}（零模型调用）")
    docs = load_docs()
    tasks, chains = build_tasks(docs)
    registry = RuleChainRegistry()
    for c in chains:
        registry.register(c)
    print(f"8 链中 7 链可构造（K8 语料缺陷降级）：{len(tasks)} 题")
    for t in tasks:
        checks = pre_freeze_checks(t, docs)
        print(f"[{t['task_id']}] {t['chain_id']} → verdict={checks['verdict']} "
              f"hard={len(checks['hard'])} soft={len(checks['soft'])}")
        for i in checks["hard"] + checks["soft"]:
            print(f"    {i['gate']}({i['level']}): {i['reason'][:88]}")
    out = freeze_specs(tasks, docs, registry)
    frozen = [f["task_id"] for f in out["frozen"]]
    print(f"\n冻结门: 冻结 {frozen} | 独立链 {out['independent_chains']}")
    assert frozen == [f"N{i}" for i in range(4, 11)], out["eliminated"]

    spec = {"version": D3_MINING_PIPELINE_VERSION, "demand": 105439,
            "tasks": [{**t, "pre_freeze": pre_freeze_checks(t, docs)} for t in tasks],
            "chain_report": out["chain_report"],
            "kept_from_105341": "N1/N2/N3 三条规格原样保留（d3_rescan_105341_specs.zip）",
            "shelved": "T5/T7 继续搁置（105338 口径）",
            "defect_k8": DEFECT_K8,
            "model_calls": 0}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("d3_105439_specs8.json", json.dumps(spec, ensure_ascii=False, indent=1))
    print(f"规格包: {OUT_ZIP.name} sha256={hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()[:16]}…")


if __name__ == "__main__":
    main()
