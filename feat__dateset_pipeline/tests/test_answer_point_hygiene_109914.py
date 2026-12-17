# -*- coding: utf-8 -*-
"""109914 回归：要点卫生四规则（反例=v2 实测旧要点，正例=通过要点+修订新要点）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import (
    check_answer_point_hygiene)

EV_0014 = ("旅客遗失实名制车票的，铁路运输企业经核实旅客身份信息及购票"
           "信息后，应当免费为旅客挂失补办车票。")
EV_0109 = ("…应在交易规则实施前7日在网站醒目位置予以公开，涉及商业秘密"
           "的除外。")
EV_0092 = ("(5) Any other partnership, corporation, association, or public "
           "or private organization with a net worth of not more than $7 "
           "million and not more than 500 employees. (6) For purposes of "
           "receiving an award for fees and expenses for defending against "
           "an excessive Bureau demand, any small entity, as that term is "
           "defined under 5 U.S.C. 601(6).")
EV_0093 = ("The prediction is gotten through a GNN to aggregate neighbor "
           "information, an RNN to update the embeddings, and an MLP to get "
           "the final logit probability. If the network predicts a graph is "
           "k-colorable, the second stage is applied by clustering vertex "
           "embeddings using k-means, and nodes in the same cluster share "
           "the same color.")
EV_0086 = ("## 先决条件 - [Helm](https://helm.sh/) 3.1.0+ - "
           "[Kubernetes](https://kubernetes.io/) 1.12+ - PV 供应(需要基础"
           "设施支持)")
EV_0001 = "涵盖质子重离子（中国大陆）、硼中子俘获治疗（日本指定医院）…"
EV_0073 = ("考生弄虚作假经查实的，取消其当年高考报考资格；已入学者，由"
           "学校取消其入学资格。")


def _stage(tmp_path: Path, cid: str, points: list[str], spans: list[str],
           evidence_text: str | None = None) -> Path:
    d = tmp_path / cid
    d.mkdir(parents=True)
    (d / "candidate.json").write_text(json.dumps({
        "case_id": cid, "answer_points": points,
        "gold_spans": [{"doc_id": "d", "span": s} for s in spans]},
        ensure_ascii=False), encoding="utf-8")
    if evidence_text is not None:
        (d / "evidence_and_snapshot.json").write_text(json.dumps({
            "case_id": cid,
            "chunks": [{"chunk_id": "d#c1", "text": evidence_text}]},
            ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_counterexample_0014_paren_annotation(tmp_path):
    st = _stage(tmp_path, "QAD1-0014", [
        "铁路运输企业经核实旅客身份信息及购票信息后（前提条件）",
        "应当免费为旅客挂失补办车票（处理方式）"], [EV_0014])
    v = check_answer_point_hygiene(st)
    assert sum("要点括号注释不在证据原文" in x for x in v) == 2


def test_counterexample_0109_inference_modality(tmp_path):
    st = _stage(tmp_path, "QAD1-0109", [
        "网络零售第三方平台经营者应在交易规则实施前7日予以公开。",
        "涉及商业秘密的交易规则除外，可以不予公开。"], [EV_0109])
    v = check_answer_point_hygiene(st)
    assert any("要点含证据外推论措辞" in x for x in v)


def test_counterexample_0092_0093_multi_fact(tmp_path):
    st = _stage(tmp_path, "QAD1-0092", [
        "净资产不超过 7 百万美元且雇员不超过 500 人的任何其他合伙、公司、"
        "协会或公私组织；就抗辩本局过度求偿而言，还包括 5 U.S.C. 601(6) "
        "所定义的任何小型实体"], [EV_0092])
    assert any("要点多事实合并" in x
               for x in check_answer_point_hygiene(st))
    st2 = _stage(tmp_path, "QAD1-0093", [
        "预测通过 GNN 聚合邻居信息、RNN 更新嵌入以及 MLP 得到最终 logit "
        "概率；若预测图是 k-可着色，则用 k-means 对顶点嵌入聚类，同一簇"
        "节点共享相同颜色。"], [EV_0093])
    assert any("要点多事实合并" in x
               for x in check_answer_point_hygiene(st2))


def test_counterexample_0086_truncated_evidence(tmp_path):
    st = _stage(tmp_path, "QAD1-0086",
                ["先决条件要求安装 Helm 3.1.0 或更高版本（3.1.0+）"],
                ["如果你是在生产中使用… ## 先决条件 - [Helm]"
                 "(https://helm.sh/) 3.1."])
    assert any("证据边界截断疑似" in x
               for x in check_answer_point_hygiene(st))


def test_positive_fixed_and_passed_points(tmp_path):
    # 修订后新要点（0014 r4 / 0109 r2 / 0092 r2 拆分 / 0093 r2 拆分）
    _stage(tmp_path, "QAD1-0014", [
        "铁路运输企业经核实旅客身份信息及购票信息后",
        "应当免费为旅客挂失补办车票"], [EV_0014])
    _stage(tmp_path, "QAD1-0109", ["涉及商业秘密的除外"], [EV_0109])
    _stage(tmp_path, "QAD1-0092", [
        "净资产不超过 7 百万美元且雇员不超过 500 人的任何其他合伙、公司、"
        "协会或公私组织",
        "就抗辩本局过度求偿而言，还包括 5 U.S.C. 601(6) 所定义的任何小型"
        "实体"], [EV_0092])
    _stage(tmp_path, "QAD1-0093", [
        "预测通过 GNN 聚合邻居信息、RNN 更新嵌入以及 MLP 得到最终 logit 概率",
        "若预测图是 k-可着色，则用 k-means 对顶点嵌入聚类，同一簇节点共享"
        "相同颜色"], [EV_0093])
    # 通过正例：0001（括号内容在原文）/0073（原文式分号列举）/0086 补齐跨度
    _stage(tmp_path, "QAD1-0001",
           ["涵盖质子重离子（中国大陆）、硼中子俘获治疗（日本指定医院）、"
            "光免疫疗法（日本指定医院）"], [EV_0001])
    _stage(tmp_path, "QAD1-0073",
           ["考生弄虚作假经查实的，取消当年高考报考资格；已入学者取消入学"
            "资格"], [EV_0073])
    _stage(tmp_path, "QAD1-0086",
           ["先决条件要求安装 Helm 3.1.0 或更高版本"], [EV_0086])
    v = check_answer_point_hygiene(tmp_path)
    assert v == [], v


def test_positive_bindings_file_points(tmp_path):
    d = tmp_path / "QAD1-0107"
    d.mkdir()
    (d / "candidate.json").write_text(json.dumps({
        "case_id": "QAD1-0107",
        "gold_spans": [{"doc_id": "d", "span": "安全设施竣工后验收…"}]},
        ensure_ascii=False), encoding="utf-8")
    (d / "answer_points_with_bindings.json").write_text(json.dumps({
        "rows": [{"point": "安全设施竣工后由管理矿山企业的主管部门验收，"
                           "须有劳动行政主管部门参加"}]},
        ensure_ascii=False), encoding="utf-8")
    assert check_answer_point_hygiene(tmp_path) == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
