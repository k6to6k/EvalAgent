# -*- coding: utf-8 -*-
"""109914：D1 反向验证 v2 反馈处置（零模型调用）。

- 附件 v2 SHA 全等校验（fd677c5a…52edd）；
- 核对 5 题题号/现行修订版/证据锚定（版本账感知现行版）；
- 定向核修 0014（r3→r4）/0109/0092/0093/0086（r1→r2）：
  0014 去括号注释；0109 要点 3 收敛为原文字面「涉及商业秘密的除外」；
  0092/0093 拆分多事实要点并按现行版英文原文重锚 span；0086 依据受控
  原文补齐证据跨度（现行版含 3.1.0+ 完整字面）；
- 旧版一律保留：r4/r2 新件写入 revision_r4_109914/，另出 diff 与版本摘要；
- B/C/0105 处置台账 D1反向验证v2处置_109914.json（B 类 S3 归因、C 类
  人工判断、0105 单列 S3 确认、旧 1/58 撤回登记）。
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
C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
ZIP = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
           "/.mai_runtime/refs/files/13046_S3_反向验证回传S2_20261209(1).zip")
ZIP_SHA = ("fd677c5aa61c93be48f6817964f848630afba1ce290961120ead1e64fc45"
           "2edd")
GR = Path.home() / "maifast/private_corpora/registry_qad1/unified_registry/candidates.jsonl"
REV = C / "customer-private/revision_r4_109914"
R3 = C / "customer-private/revision_r3_97570/candidates_r3_97570.json"


def main() -> int:
    assert hashlib.sha256(ZIP.read_bytes()).hexdigest() == ZIP_SHA
    spec = iu.spec_from_file_location("d3_specs_109168",
                                       REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    reg = {}
    for line in GR.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            reg[r["case"]["case_id"]] = r["case"]
    r3 = {r["unit_id"]: r for r in json.loads(R3.read_text(encoding="utf-8"))}

    # —— 0086 新跨度：受控原文（现行版）含完整先决条件段 ——
    d86 = docs["insurance-8b6076cd584373366c1bd660"]
    a = d86.find("## 先决条件")
    b = d86.find("## 安装", a)
    span86 = d86[a:b].rstrip()
    assert "3.1.0+" in span86 and "1.12+" in span86

    # —— 0092/0093 现行版英文原文 span ——
    d92 = docs["insurance-4411267acd2b7613e5a2b1d6"]
    s92a = ("(5) Any other partnership, corporation, association, or public "
            "or private organization with a net worth of not more than $7 "
            "million and not more than 500 employees.")
    s92b = ("(6) For purposes of receiving an award for fees and expenses "
            "for defending against an excessive Bureau demand, any small "
            "entity, as that term is defined under 5 U.S.C. 601(6).")
    assert s92a in d92 and s92b in d92
    d93 = docs["insurance-71b9468dd20b1e91e1e68cf7"]
    s93a = ("The prediction is gotten through a GNN to aggregate neighbor "
            "information, an RNN to update the embeddings, and an MLP to "
            "get the final logit probability.")
    s93b = ("If the network predicts a graph is k-colorable, the second "
            "stage is applied by clustering vertex embeddings using "
            "k-means, and nodes in the same cluster share the same color.")
    assert s93a in d93 and s93b in d93

    revisions = [
        {"unit_id": "QAD1-0014", "prev_revision": "r3", "unit_revision": "r4",
         "question": reg["QAD1-0014"]["question"],
         "paraphrases": reg["QAD1-0014"]["paraphrases"],
         "old_facts": r3["QAD1-0014"]["new_facts"],
         "new_facts": [
             "铁路运输企业经核实旅客身份信息及购票信息后",
             "应当免费为旅客挂失补办车票"],
         "new_gold_spans": r3["QAD1-0014"]["new_gold_spans"],
         "gold_doc_ids": reg["QAD1-0014"]["gold_doc_ids"],
         "change": "A1：删除要点内「（前提条件）」「（处理方式）」证据外括号注释"},
        {"unit_id": "QAD1-0109", "prev_revision": "r1", "unit_revision": "r2",
         "question": reg["QAD1-0109"]["question"],
         "paraphrases": reg["QAD1-0109"]["paraphrases"],
         "old_facts": [
             "网络零售第三方平台经营者应在交易规则实施前7日予以公开。",
             "公开的位置为网站醒目位置。",
             "涉及商业秘密的交易规则除外，可以不予公开。"],
         "new_facts": [
             "网络零售第三方平台经营者应在交易规则实施前7日予以公开。",
             "公开的位置为网站醒目位置。",
             "涉及商业秘密的除外"],
         "new_gold_spans": [g["span"] for g in reg["QAD1-0109"]["gold_spans"]],
         "gold_doc_ids": reg["QAD1-0109"]["gold_doc_ids"],
         "change": "A2：要点 3 删除证据外推论「可以不予公开」，收敛为原文"
                   "字面「涉及商业秘密的除外」"},
        {"unit_id": "QAD1-0092", "prev_revision": "r1", "unit_revision": "r2",
         "question": reg["QAD1-0092"]["question"],
         "paraphrases": reg["QAD1-0092"]["paraphrases"],
         "old_facts": [
             "净资产不超过 2 百万美元的个人",
             "非公司制企业的唯一所有人，其净资产（含个人与企业权益合计）不超过 7 百万美元且雇员不超过 500 人",
             "雇员不超过 500 人、属《国内税收法典》第 501(c)(3) 条所述的慈善或其他免税组织；以及雇员不超过 500 人、属《农产品销售法》第 15(a) 条所述的组织",
             "净资产不超过 7 百万美元且雇员不超过 500 人的任何其他合伙、公司、协会或公私组织；就抗辩本局过度求偿而言，还包括 5 U.S.C. 601(6) 所定义的任何小型实体"],
         "new_facts": [
             "净资产不超过 2 百万美元的个人",
             "非公司制企业的唯一所有人，其净资产（含个人与企业权益合计）不超过 7 百万美元且雇员不超过 500 人",
             "雇员不超过 500 人、属《国内税收法典》第 501(c)(3) 条所述的慈善或其他免税组织；以及雇员不超过 500 人、属《农产品销售法》第 15(a) 条所述的组织",
             "净资产不超过 7 百万美元且雇员不超过 500 人的任何其他合伙、公司、协会或公私组织",
             "就抗辩本局过度求偿而言，还包括 5 U.S.C. 601(6) 所定义的任何小型实体"],
         "new_gold_spans": [g["span"] for g in reg["QAD1-0092"]["gold_spans"]
                            if g["span"] in docs["insurance-4411267acd2b7613e5a2b1d6"]]
         + [s92a, s92b],
         "gold_doc_ids": reg["QAD1-0092"]["gold_doc_ids"],
         "change": "A3：原要点 4 拆为两条单事实要点（其他组织/小型实体）；"
                   "现行版证据为英文原文，新增英文逐字 span 重锚（旧中文 "
                   "span 为翻译版漂移，保留原样待下一版全量重锚）",
         "cross_language_note": "现行版证据为英文原文，中文要点需 S3 premise "
                                "策略支持跨语言（同 B2 类局限）"},
        {"unit_id": "QAD1-0093", "prev_revision": "r1", "unit_revision": "r2",
         "question": reg["QAD1-0093"]["question"],
         "paraphrases": reg["QAD1-0093"]["paraphrases"],
         "old_facts": [
             "GNN-GCP 通过学习图是否为 k-可着色的过程生成颜色嵌入和节点嵌入。",
             "训练数据为 2^15 个正样本和 2^15 个负样本 GCP 实例，其真值由一个 GCP 求解器给出。",
             "该神经网络使用二元交叉熵作为损失函数来学习真值与预测之间的差异。",
             "预测通过 GNN 聚合邻居信息、RNN 更新嵌入以及 MLP 得到最终 logit 概率；若预测图是 k-可着色，则用 k-means 对顶点嵌入聚类，同一簇节点共享相同颜色。"],
         "new_facts": [
             "GNN-GCP 通过学习图是否为 k-可着色的过程生成颜色嵌入和节点嵌入。",
             "训练数据为 2^15 个正样本和 2^15 个负样本 GCP 实例，其真值由一个 GCP 求解器给出。",
             "该神经网络使用二元交叉熵作为损失函数来学习真值与预测之间的差异。",
             "预测通过 GNN 聚合邻居信息、RNN 更新嵌入以及 MLP 得到最终 logit 概率",
             "若预测图是 k-可着色，则用 k-means 对顶点嵌入聚类，同一簇节点共享相同颜色"],
         "new_gold_spans": [g["span"] for g in reg["QAD1-0093"]["gold_spans"]
                            if g["span"] in docs["insurance-71b9468dd20b1e91e1e68cf7"]]
         + [s93a, s93b],
         "gold_doc_ids": reg["QAD1-0093"]["gold_doc_ids"],
         "change": "A4：原要点 4 拆为「预测链路」「第二阶段聚类」两条；现行版"
                   "证据为英文原文，新增英文逐字 span 重锚",
         "cross_language_note": "同 QAD1-0092 跨语言注释"},
        {"unit_id": "QAD1-0086", "prev_revision": "r1", "unit_revision": "r2",
         "question": reg["QAD1-0086"]["question"],
         "paraphrases": reg["QAD1-0086"]["paraphrases"],
         "old_facts": ["先决条件要求安装 Helm 3.1.0 或更高版本（3.1.0+）"],
         "new_facts": ["先决条件要求安装 Helm 3.1.0 或更高版本"],
         "new_gold_spans": [span86],
         "gold_doc_ids": reg["QAD1-0086"]["gold_doc_ids"],
         "change": "A5：受控原文核查——现行版含完整先决条件段（3.1.0+/"
                   "Kubernetes 1.12+ 字面在案）；证据跨度补齐为整段（修 "
                   "chunk#56 尾部截断），要点去「（3.1.0+）」注释",
         "source_supply": "无需补源：现行版受控原文已含完整表述；chunk#56 "
                          "边界截断作为数据侧问题登记（交切块维护方）"},
    ]
    # 落盘前自检：新 span 全部逐字锚定现行版
    for r in revisions:
        doc = r["gold_doc_ids"][0]
        for s in r["new_gold_spans"]:
            assert s in docs[doc], f"{r['unit_id']} span 未锚定: {s[:40]}"
    REV.mkdir(parents=True, exist_ok=True)
    (REV / "candidates_r4_109914.json").write_text(
        json.dumps([{k: v for k, v in r.items() if k != "old_facts"}
                    for r in revisions], ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    diff = [{"unit_id": r["unit_id"],
             "revision": f"{r['prev_revision']} → {r['unit_revision']}",
             "change": r["change"],
             "facts_diff": {
                 "removed": [f for f in r["old_facts"] if f not in r["new_facts"]],
                 "added": [f for f in r["new_facts"] if f not in r["old_facts"]],
                 "kept": [f for f in r["old_facts"] if f in r["new_facts"]]},
             "spans_added": [s for s in r["new_gold_spans"]
                             if s not in [g["span"] for g in reg[r["unit_id"]]["gold_spans"]]]}
            for r in revisions]
    (REV / "diff_r4_109914.json").write_text(
        json.dumps(diff, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    (REV / "version_summary_109914.md").write_text(
        "# 109914 版本摘要（D1 反向验证 v2 反馈处置）\n\n"
        "- 旧版全部保留：r3（97570）与 r1 运行侧原样在案；本目录仅新增版。\n"
        "- QAD1-0014：r3→r4（A1 去注释）。\n"
        "- QAD1-0109：r1→r2（A2 收敛字面）。\n"
        "- QAD1-0092：r1→r2（A3 拆分+英文 span 重锚，跨语言注记）。\n"
        "- QAD1-0093：r1→r2（A4 拆分+英文 span 重锚，跨语言注记）。\n"
        "- QAD1-0086：r1→r2（A5 跨度补齐自受控原文，chunk 截断登记数据侧）。\n"
        "- 锚定自检：全部新 span 逐字命中现行版原文。\n",
        encoding="utf-8", newline="\n")
    print(f"核修完成：5 题｜{REV.name}/（candidates/diff/version_summary）")
    for r in revisions:
        print(f"  {r['unit_id']} {r['prev_revision']}→{r['unit_revision']}"
              f"｜{r['change'][:44]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
