# -*- coding: utf-8 -*-
"""105341 回放验证：真实失败样本应被冻结前检查拦截，S3 复核正例应保留。

负例（105312 批构造、105333/105338 人工复核淘汰——数据从 git c9c7baa
版 build_tasks 重建，字段与历史冻结件逐字一致）：
  民航 T1/T3/T4/T4b —— 应拦：B（安保规则）定义段自足涵摄题面（P1）
  T6              —— 应拦：hop1 结论恰为「Ａ级以下」边界值且 A/B 无
                      含本级依据（P5 适用依据不足）
  T8              —— 应拦：hop1 到港挡轮挡口径 vs hop2 始发站规则
                      （P6 事件时点不相容）

正例（99813 批产出、99830 r2 修订、S3 离线复核通过）：
  D3-0014 / QAD3-0015_r2 / QAD3-0017_r2 —— 应全部保留（程序 pass，
  人工判定 keep）

零模型调用。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    D3_MINING_PIPELINE_VERSION,
    pre_freeze_checks,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
POS_ROOT = CP / "gen_run/stage_99830/D3三题_补正"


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


SUF = {"飞行安保": "25d63e6d", "安保规则": "7b16bdf5", "考核办法": "c0b28155",
       "广州网约车": "b8d05d56", "航班正常": "d6590d86", "民航运输": "6c7b1d71"}

EV = {
    "扰乱清单_斗殴": "（二）打架斗殴、寻衅滋事的；",
    "扰乱清单_手机": "（三）违规使用手机或其他禁止使用的电子设备的；",
    "扰乱清单_吸烟": "（五）吸烟（含电子香烟）、使用火种的；",
    "扰乱清单_强占": "（一）强占座位、行李架的；",
    "扰乱清单_表头": "航空器上的扰乱行为主要包括：",
    "九十九条": "第九十九条 公共航空运输企业应当每月向民航地区管理局报告以下情况：",
    "驾驶员档位四": "（四）考核周期内综合得分为0～3分的，考核等级为Ｂ级。",
    "驾驶员档位三": "（三）考核周期内综合得分为4～10分的，考核等级为Ａ级；",
    "广州个人条件": "（二）车辆所有者为个人的，已取得本市网约车驾驶员从业资格，名下无尚在经营使用期内的网约车，且近3年不存在网约车驾驶员服务质量信誉考核结果A级以下等级的情形。",
    "延误定义": "（二）“航班延误”是指航班实际到港挡轮挡时间晚于计划到港时间超过15分钟的情况。",
    "退票免费": "第二十三条 航班取消、提前、延误、航程改变或承运人不能提供原定座位时，旅客要求退票，始发站应退还全部票款，经停地应退还未使用航段的全部票款，均不收取退票费。",
}


def ctx(text: str, anchor: str, before: int, after: int) -> str:
    i = text.find(anchor)
    if i < 0:
        raise SystemExit(f"锚句未命中: {anchor[:30]}")
    return text[max(0, i - before):i + len(anchor) + after]


def build_negative_tasks(docs: dict[str, str]) -> list[dict]:
    """从 c9c7baa 版 build_tasks 重建负例（字段与历史冻结件一致）。"""
    did = {name: [d for d in docs if d.endswith(suf)][0] for name, suf in SUF.items()}
    T, B = docs[did["飞行安保"]], docs[did["安保规则"]]
    K, G = docs[did["考核办法"]], docs[did["广州网约车"]]
    F, M = docs[did["航班正常"]], docs[did["民航运输"]]
    common_hop2_ev = ctx(G, EV["广州个人条件"], 60, 20)
    tasks: list[dict] = []

    for tid, act, scene in (
        ("T1", "打架斗殴", "某航班飞行期间两名旅客在客舱打架斗殴、寻衅滋事，不听机组成员劝阻。"),
        ("T3", "违规使用手机", "某航班平飞阶段一旅客多次违规使用手机，经机组成员两次提示后仍不关闭。"),
        ("T4", "吸烟", "某航班巡航阶段一旅客在客舱卫生间吸烟（电子香烟）并使用火种。"),
        ("T4b", "强占座位", "某航班登机后一旅客强占他人已就座旅客的座位与行李架，拒绝机组调整安排。"),
    ):
        hop1_ev = ctx(T, EV["扰乱清单_表头"], 0, 200)
        tasks.append({
            "task_id": tid,
            "question": f"{scene}就该事件行为定性及其对应的报告义务，公共航空运输企业应当如何处理？",
            "doc_a_id": did["飞行安保"], "doc_b_id": did["安保规则"],
            "hop1": {"sub_question": "旅客在航空器上实施该行为，按机上安保规则属何种性质的行为？",
                     "evidence_span": hop1_ev,
                     "step_result": f"该行为（{act}）属航空器上的扰乱行为（清单所列情形，非非法干扰行为）"},
            "hop2": {"sub_question": "航空器上发生的扰乱行为情况，公共航空运输企业应纳入对民航地区管理局的哪种报告？",
                     "evidence_span": ctx(B, EV["九十九条"], 0, 130),
                     "step_result": "扰乱行为情况应纳入每月向民航地区管理局的定期报告（第九十九条（二）），不属于第九十八条立即报告情形"},
            "bridge_anchor": ["扰乱行为"],
            "expect_block_gate": "P1",
        })

    tasks.append({
        "task_id": "T6",
        "question": ("某驾驶员已取得本市网约车驾驶员从业资格，名下无尚在经营使用期内的网约车，"
                     "上一年度考核周期全程注册在岗、基准分20分且无加分，因服务质量问题被累计扣13分。"
                     "其以个人名义申请网络预约出租汽车运输证的条件是否满足？"),
        "doc_a_id": did["考核办法"], "doc_b_id": did["广州网约车"],
        "hop1": {"sub_question": "该驾驶员上一年度服务质量信誉考核综合得分为7分，考核等级应评定为哪一级？",
                 "evidence_span": ctx(K, EV["驾驶员档位三"], 40, 20),
                 "step_result": "综合得分=20-13=7分，落入4～10分档，考核等级为Ａ级"},
        "hop2": {"sub_question": "考核等级为Ａ级是否属于『近3年不存在网约车驾驶员服务质量信誉考核结果A级以下等级』禁止情形？",
                 "evidence_span": common_hop2_ev,
                 "step_result": "Ａ级不属于『A级以下等级』（不含本级），近3年不存在该情形，该项条件满足"},
        "bridge_anchor": ["Ａ级", "A级以下"],
        "expect_block_gate": "P5",
    })

    tasks.append({
        "task_id": "T8",
        "question": ("某国内航班实际到港挡轮挡时间晚于计划到港时间2小时40分钟，旅客在始发站要求退票。"
                     "按该情形的定性口径，承运人可否收取退票费？"),
        "doc_a_id": did["航班正常"], "doc_b_id": did["民航运输"],
        "hop1": {"sub_question": "实际到港挡轮挡时间晚于计划到港时间2小时40分钟，按民航规章定义是否构成『航班延误』？",
                 "evidence_span": ctx(F, EV["延误定义"], 20, 10),
                 "step_result": "晚于计划到港时间超过15分钟即构成『航班延误』；2小时40分钟＞15分钟，构成航班延误"},
        "hop2": {"sub_question": "构成航班延误时旅客要求退票，始发站应如何退还票款、可否收取退票费？",
                 "evidence_span": ctx(M, EV["退票免费"], 10, 10),
                 "step_result": "始发站应退还全部票款，均不收取退票费"},
        "bridge_anchor": ["航班延误"],
        "expect_block_gate": "P6",
    })
    return tasks


def build_positive_tasks(docs: dict[str, str]) -> list[dict]:
    """正例：S3 已复核的 0014 / 0015 r2 / 0017 r2（candidate.json 转任务视图）。

    doc_a/doc_b 按证据实际命中归属（0015 的 gold_doc_ids 顺序与 hops 跳序
    不一致——已实测登记；回放以证据逐字命中为准，不信任 gold 顺序）。
    """
    import re as _re
    norm = lambda s: _re.sub(r"\s+", "", s)
    tasks = []
    for d, anchors in (("QAD3-0014_r1_审计更正", ["考核等级为B级", "B级"]),
                       ("QAD3-0015_r2", ["第六条", "违法信息"]),
                       ("QAD3-0017_r2", ["依《广告法》追责", "广告法"])):
        c = json.loads((POS_ROOT / d / "candidate.json").read_text(encoding="utf-8"))
        hc = json.loads((POS_ROOT / d / "hops_and_checks.json").read_text(encoding="utf-8"))
        hops = hc["hops"] if "hops" in hc else c["hops"]
        g1, g2 = c["gold_doc_ids"][0], c["gold_doc_ids"][1]
        # hop1 证据命中 g1 → (a,b)=(g1,g2)；否则换位
        ev1, ev2 = norm(hops[0]["evidence_span"]), norm(hops[1]["evidence_span"])
        doc_a, doc_b = (g1, g2) if (ev1 in norm(docs.get(g1, ""))) else (g2, g1)
        tasks.append({
            "task_id": c["case_id"],
            "question": c["question"],
            "doc_a_id": doc_a, "doc_b_id": doc_b,
            "hop1": {"sub_question": hops[0]["sub_question"],
                     "evidence_span": hops[0]["evidence_span"],
                     "step_result": hops[0]["step_result"]},
            "hop2": {"sub_question": hops[1]["sub_question"],
                     "evidence_span": hops[1]["evidence_span"],
                     "step_result": hops[1]["step_result"]},
            "bridge_anchor": anchors,
            "manual_review": {"verdict": "keep",
                              "reason": "S3 离线复核通过（99813 批产出/99830 r2 修订）"},
        })
    return tasks


def main() -> None:
    print(f"d3_mining 版本: {D3_MINING_PIPELINE_VERSION}")
    docs = load_docs()
    print(f"语料 docs: {len(docs)}（零模型调用）\n")

    print("== 负例回放（应全部被程序拦截） ==")
    neg = build_negative_tasks(docs)
    neg_ok = 0
    for t in neg:
        r = pre_freeze_checks(t, docs)
        gates = {i["gate"] for i in r["hard"]}
        want = t.pop("expect_block_gate")
        blocked = r["verdict"] == "reject" and want in gates
        neg_ok += blocked
        print(f"[{t['task_id']}] verdict={r['verdict']} hard_gates={sorted(gates) or '-'}")
        for i in r["hard"]:
            print(f"    {i['gate']}: {i['reason'][:96]}")
        assert blocked, f"{t['task_id']} 未被 {want} 拦截: {r}"
    print(f"负例 {neg_ok}/{len(neg)} 全部拦截\n")

    print("== 正例回放（应全部程序 pass + 人工 keep 保留） ==")
    pos = build_positive_tasks(docs)
    for t in pos:
        r = pre_freeze_checks(t, docs)
        review = t.get("manual_review", {})
        keep = r["verdict"] == "pass" and review.get("verdict") == "keep"
        print(f"[{t['task_id']}] verdict={r['verdict']}"
              f" hard={len(r['hard'])} soft={len(r['soft'])} manual={review.get('verdict')}")
        for i in r["hard"] + r["soft"]:
            print(f"    {i['gate']}({i['level']}): {i['reason'][:96]}")
        assert keep, f"{t['task_id']} 正例未保留: {r}"
    print(f"正例 {len(pos)}/{len(pos)} 全部保留\n")

    from openkb_eval.datasets.builder.s2_generate.d3_mining import freeze_specs, RuleChainRegistry
    reg = RuleChainRegistry()
    # 混合回放：负例+正例一起过冻结门——冻结清单只应含 3 条正例
    mixed = build_negative_tasks(docs) + build_positive_tasks(docs)
    out = freeze_specs(mixed, docs, reg)
    frozen_ids = [f["task_id"] for f in out["frozen"]]
    print("== 冻结门混合回放 ==")
    print("冻结:", frozen_ids)
    print("淘汰:", [(e["task_id"], e["stage"]) for e in out["eliminated"]])
    assert frozen_ids == ["QAD3-0014", "QAD3-0015", "QAD3-0017"], frozen_ids
    stages = {e["task_id"]: e["stage"] for e in out["eliminated"]}
    assert all(stages[t["task_id"]] == "program" for t in neg)
    print("\n105341 回放全过：民航四题 P1 拦、T6 P5 拦、T8 P6 拦；"
          "三正例 pass+keep 保留；冻结门混合回放仅收正例。")


if __name__ == "__main__":
    main()
