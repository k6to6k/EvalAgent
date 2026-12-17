# -*- coding: utf-8 -*-
"""105312：QA-D3 多跳题离线准备（零模型调用——不发请求，等确认后执行）。

复用现有 D3 入口（qad3.build_qad3_gen_prompt 渲染 / MultiHopCase 结构），
从 857-doc 语料严格筛选跨文档真桥，构造完整任务（题面/逐跳原文/桥接事实/
单篇消融），过 105312 三条剔除标准后按实际数量冻结。

剔除标准（105312）：
  R1 两问拼接（题面须单一问句、hop2 实际消费 hop1 结论）；
  R2 题面直接给出桥接结论（等级/档位值不得出现在题面）；
  R3 证据需改写才能命中（evidence_span 须逐字存在于 hop doc 原文）；
  另含单篇消融锚（A 无 hop2 规则关键对 / B 无 hop1 阈值口径——全文级断言）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad3 import build_qad3_gen_prompt  # noqa: E402

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
SESSION_ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
OUT_DIR = Path(HOME / "maifast/ai_dev_temp") / "SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d3_105312"
FREEZE_ZIP = SESSION_ROOT / "d3_105312_prep_freeze.zip"

# 99433 已验证预算口径（D3 批：cpt=1.633 / margin 5% / max_tokens 8192）
CHARS_PER_TOKEN = 1.633
MARGIN_RATIO = 0.05
MAX_TOKENS = 8192

DOC = {
    "飞行安保": None, "安保规则": None, "考核办法": None,
    "广州网约车": None, "航班正常": None, "民航运输": None,
}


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

#: 逐字锚句（hop 证据 span 的定位起点；脚本从全文切片并断言逐字命中）
EV = {
    "扰乱清单_斗殴": "（二）打架斗殴、寻衅滋事的；",
    "扰乱清单_手机": "（三）违规使用手机或其他禁止使用的电子设备的；",
    "扰乱清单_吸烟": "（五）吸烟（含电子香烟）、使用火种的；",
    "扰乱清单_强占": "（一）强占座位、行李架的；",
    "扰乱清单_表头": "航空器上的扰乱行为主要包括：",
    "九十八条": "第九十八条 发生以下情况之一，公共航空运输企业应当立即报告民航地区管理局：",
    "九十九条": "第九十九条 公共航空运输企业应当每月向民航地区管理局报告以下情况：",
    "九十九条二": "（二）非法干扰行为、扰乱行为以及其他违规行为情况；",
    "驾驶员档位四": "（四）考核周期内综合得分为0～3分的，考核等级为Ｂ级。",
    "驾驶员档位三": "（三）考核周期内综合得分为4～10分的，考核等级为Ａ级；",
    "驾驶员封顶": "出租汽车驾驶员在考核周期内注册在岗时间少于6个月的，其服务质量信誉考核等级最高为AA级。",
    "驾驶员基准": "出租汽车驾驶员服务质量信誉考核实行基准分值为20分的计分制，另外加分分值为10分。",
    "广州个人条件": "（二）车辆所有者为个人的，已取得本市网约车驾驶员从业资格，名下无尚在经营使用期内的网约车，且近3年不存在网约车驾驶员服务质量信誉考核结果A级以下等级的情形。",
    "延误定义": "（二）“航班延误”是指航班实际到港挡轮挡时间晚于计划到港时间超过15分钟的情况。",
    "退票免费": "第二十三条 航班取消、提前、延误、航程改变或承运人不能提供原定座位时，旅客要求退票，始发站应退还全部票款，经停地应退还未使用航段的全部票款，均不收取退票费。",
}


def context_around(text: str, anchor: str, before: int, after: int) -> str:
    i = text.find(anchor)
    if i < 0:
        raise SystemExit(f"锚句未命中: {anchor[:30]}")
    return text[max(0, i - before):i + len(anchor) + after]


def build_tasks(docs: dict[str, str], ids: dict[str, str]) -> list[dict]:
    """docs: {名称: doc全文}；ids: {名称: 完整 doc_id}（main 按 SUF 后缀解析）。"""
    D = ids
    T = docs["飞行安保"]
    B = docs["安保规则"]
    K = docs["考核办法"]
    G = docs["广州网约车"]
    F = docs["航班正常"]
    M = docs["民航运输"]

    def kl(key, text, before, after):
        return context_around(text, EV[key], before, after)

    tasks = []

    # ===== 出租族：驾驶员扣分档位（考核办法）→ 广州网约车个人准入（A级以下） =====
    common_hop2_ev = kl("广州个人条件", G, 60, 20)
    # 105333 复核：『A级以下』按含本级理解（依据：同域深圳网约车办法第六十条
    # 『“以上”“以下”均含本数』明示口径+立法技术惯例；广州办法无相反限缩）——
    # Ｂ级与Ａ级均属『A级以下等级』（判定不依赖边界取舍），AA 级不在其中。
    GRADE_SCOPE_NOTE = ("『A级以下等级』含本级：依据同域深圳市网络预约出租汽车经营服务管理"
                        "暂行办法第六十条『本办法所称“以上”“以下”均含本数』之明示口径及立法"
                        "技术惯例（广州办法未另作限缩）——S3 复核重点标记")
    for tid, deduct, grade_ev, grade, step1, blocked in (
        ("T5", 18, EV["驾驶员档位四"], "Ｂ级",
         "综合得分=20-18=2分，落入0～3分档，考核等级为Ｂ级", True),
    ):
        tasks.append({
            "task_id": tid,
            "hops": 2,
            "seed_id": f"D3-{tid}-TAXI-DRIVER-GRADE",
            "doc_a_id": D["考核办法"], "doc_b_id": D["广州网约车"],
            "question": ("某驾驶员已取得本市网约车驾驶员从业资格，名下无尚在经营使用期内的网约车"
                         f"（其余申请条件均已核实合规），上一年度考核周期全程注册在岗、基准分20分且无加分，"
                         f"因服务质量问题被累计扣{deduct}分。就第九条（二）项关于服务质量信誉考核记录的"
                         "条件而言，其以个人名义申请网络预约出租汽车运输证是否满足该项条件？"),
            "hop1": {
                "doc": "A 出租汽车服务质量信誉考核办法·第十三条",
                "sub_question": f"该驾驶员上一年度服务质量信誉考核综合得分为{20 - deduct}分，考核等级应评定为哪一级？",
                "evidence_span": kl("驾驶员基准", K, 0, 60) if False else context_around(K, grade_ev, 40, 20),
                "step_result": step1,
            },
            "hop2": {
                "doc": "B 广州市网络预约出租汽车经营服务管理暂行办法·第九条（二）",
                "sub_question": f"考核等级为{grade}是否属于『近3年不存在网约车驾驶员服务质量信誉考核结果A级以下等级』禁止情形？",
                "evidence_span": common_hop2_ev,
                "step_result": (f"{grade}属于『A级以下等级』（含本级），近3年存在该情形，该项条件不满足"
                                if blocked else "AA级不属于『A级以下等级』，近3年不存在该情形，该项条件满足"),
            },
            "hop2_consumption": f"hop2 子问题以 hop1 结论『考核等级={grade}』为判定键进入 B 第九条（二）『A级以下等级』判定（含本级口径，见 scope_note）：{grade}被涵盖，近3年存在该情形，该项条件不满足。",
            "grade_scope_note": GRADE_SCOPE_NOTE,
            "final_answer": (f"综合得分{20 - deduct}分→{grade}；{grade}属于『A级以下等级』（含本级）→近3年存在该情形→第九条（二）项条件不满足，不能以个人名义取得运输证"
                             if blocked else
                             "等级不在『A级以下等级』内→近3年不存在该情形，第九条（二）项条件满足（其余条件已合规）"),
            "single_doc_ablation": {
                "only_A": "A（考核办法）可评定等级，但全文无网络预约出租汽车运输证申请条件——准入判定无答案。",
                "only_B": "B（广州办法）有『A级以下等级』准入条件，但全文无驾驶员考核计分档位（0～3分→Ｂ级等阈值）——从扣分事实无法得出考核结果等级，判定无据。",
            },
            "synthetic_premises": [f"合成测试前提：累计扣{deduct}分、无加分（语料无该驾驶员实体）",
                                   "限定单一路径：不叠加在岗不足/其他扣分情形",
                                   "限定判定范围：仅核第九条（二）项考核记录条件（题面声明其余条件已合规）",
                                   GRADE_SCOPE_NOTE],
            "bridge_anchor": [grade, "A级以下"],
        })

    # T7：在岗<6个月封顶 AA（考核办法十三后段）→ 准入判定
    tasks.append({
        "task_id": "T7",
        "hops": 2,
        "seed_id": "D3-T7-TAXI-CAP-AA",
        "doc_a_id": D["考核办法"], "doc_b_id": D["广州网约车"],
        "question": ("某驾驶员已取得本市网约车驾驶员从业资格，名下无尚在经营使用期内的网约车"
                     "（其余申请条件均已核实合规），上一年度8月初首次注册在岗至年底（在岗不足6个月），"
                     "考核无扣分、无加分（基准分20分）。就第九条（二）项关于服务质量信誉考核记录的"
                     "条件而言，其以个人名义申请网络预约出租汽车运输证是否满足该项条件？"),
        "hop1": {
            "doc": "A 出租汽车服务质量信誉考核办法·第十三条后段（等级上限条款）",
            "sub_question": "在岗时间不足6个月且无扣分无加分的驾驶员，其本周期考核等级如何评定（上限如何约束）？",
            "evidence_span": context_around(K, EV["驾驶员封顶"], 30, 10),
            "evidence_secondary_grade1": context_around(K, "（一）考核周期内综合得分为20分及以上的，考核等级为AAA级；", 10, 10),
            "step_result": ("两段推导（同doc双条款）：①满分20分无扣分→按第十三条（一）『综合得分为20分及以上的，"
                            "考核等级为AAA级』本应为AAA级；②注册在岗少于6个月→封顶条款『最高为AA级』约束→"
                            "本周期实际评定为AA级（封顶句单句仅证上限≤AA——实际=AA 须档位（一）+封顶双锚合成）"),
        },
        "hop2": {
            "doc": "B 广州市网络预约出租汽车经营服务管理暂行办法·第九条（二）",
            "sub_question": "考核等级封顶为AA级是否属于『近3年不存在网约车驾驶员服务质量信誉考核结果A级以下等级』情形？",
            "evidence_span": common_hop2_ev,
            "step_result": "AA级不属于『A级以下等级』（含本级口径下亦不在——AA优于A级），近3年不存在该情形，该项条件满足",
        },
        "hop2_consumption": "hop2 子问题以 hop1 结论『实际评定=AA级（上限生效）』为判定键进入 B 第九条（二）判定：AA级不在『A级以下等级』内（个人准入门槛=近3年无A级及以下记录——本案AA级，通过）。",
        "grade_scope_note": GRADE_SCOPE_NOTE,
        "final_answer": "在岗不足6个月，等级上限条款生效，本周期实际评定为AA级；AA级不属于『A级以下等级』→近3年不存在该情形，第九条（二）项条件满足（其余条件已合规）。",
        "single_doc_ablation": {
            "only_A": "A 可得出封顶AA级结论，但无网约车运输证申请条件——准入判定无答案。",
            "only_B": "B 有准入条件，但无『在岗不足6个月等级封顶』规则——封顶等级无据，边界判定悬空。",
        },
        "synthetic_premises": ["合成测试前提：在岗不足6个月、满分无扣分（语料无该驾驶员实体）",
                               "限定单一路径：不涉及加分与扣分情形",
                               "限定判定范围：仅核第九条（二）项考核记录条件（题面声明其余条件已合规）",
                               GRADE_SCOPE_NOTE],
        "bridge_anchor": ["AA级", "A级以下"],
    })

    return tasks


# ===== 105312 质量检查器（R1 两问拼接 / R2 题面给桥接 / R3 证据改写 + 消融锚） =====
QMARK = re.compile(r"[？?]")
DOUBLE_Q = re.compile(r"(以及|另外|分别说明|同时说明|各自)")


def check_task(t: dict, docs: dict[str, str]) -> list[str]:
    issues: list[str] = []
    q = t["question"]
    # R1 两问拼接：单一问句 + 无双问连词
    if len(QMARK.findall(q)) != 1:
        issues.append(f"R1 题面非单一问句（问号 {len(QMARK.findall(q))} 个）")
    if DOUBLE_Q.search(q):
        issues.append("R1 题面含双问连词（疑似两问拼接）")
    # R1 链式：hop2 子问题须消费 hop1 结论（bridge_anchor 命中 hop2 子问题或 hop2_consumption）
    h1, h2 = t["hop1"], t["hop2"]
    consumed = h2["sub_question"] + t["hop2_consumption"]
    if not all(a in consumed for a in t["bridge_anchor"]):
        issues.append("R1 hop2 未实际消费 hop1 结论（bridge_anchor 未全部命中）")
    if not any(a in h2["sub_question"] for a in t["bridge_anchor"]):
        issues.append("R1 hop2 子问题未引用 hop1 结论锚")
    # R2 题面不得给出桥接结论（等级词/档位词/结论关键值）
    leak_words = ["Ｂ级", "Ａ级", "B级", "AA级", "AAA级", "A级以下", "扰乱行为", "非法干扰",
                  "每月报告", "立即报告", "免费", "不收取退票费"]
    if any(w in q for w in leak_words):
        issues.append("R2 题面直接给出桥接结论/等级值")
    # R3 证据逐字（两 doc 全文回锚）
    for hop, doc_id in ((h1, t["doc_a_id"]), (h2, t["doc_b_id"])):
        if hop["evidence_span"] not in docs[doc_id]:
            issues.append(f"R3 hop 证据非逐字命中 {doc_id}")
    # 单篇消融锚（全文级断言）
    a_text, b_text = docs[t["doc_a_id"]], docs[t["doc_b_id"]]
    if t["task_id"] in ("T5", "T6", "T7"):
        if "网络预约出租汽车运输证" in a_text and "A级以下" in a_text:
            issues.append("消融失败：A 含网约车准入条件")
        for kw in ("0～3分", "4～10分", "少于6个月"):
            if kw.replace("～", "～") in b_text:
                issues.append(f"消融失败：B 含档位阈值 {kw}")
    return issues


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    docs_full = load_docs()
    id_of = {n: next(d for d in docs_full if d.endswith(s)) for n, s in SUF.items()}
    tasks = build_tasks({n: docs_full[d] for n, d in id_of.items()}, id_of)

    report = {"demand": 105312, "model_calls": 0, "checks": [], "rejected": []}
    passed = []
    for t in tasks:
        issues = check_task(t, docs_full)
        if issues:
            report["rejected"].append({"task_id": t["task_id"], "issues": issues})
        else:
            passed.append(t)
        report["checks"].append({"task_id": t["task_id"], "pass": not issues,
                                 "issues": issues})
    if report["rejected"]:
        raise SystemExit(f"构造项未过检查器: {json.dumps(report['rejected'], ensure_ascii=False)}")

    # —— 渲染冻结（复用 D3 入口渲染；零调用）——
    freeze_tasks = []
    for t in passed:
        a_ctx = context_around(docs_full[t["doc_a_id"]], t["hop1"]["evidence_span"][:30], 200, 400)
        b_ctx = context_around(docs_full[t["doc_b_id"]], t["hop2"]["evidence_span"][:30], 200, 400)
        prompt = build_qad3_gen_prompt(t["seed_id"], t["doc_a_id"], a_ctx,
                                       t["doc_b_id"], b_ctx)
        est = int(-(-len(prompt) // CHARS_PER_TOKEN))
        margin = int(-(-est * MARGIN_RATIO // 1))
        freeze_tasks.append({
            **{k: v for k, v in t.items()},
            "kept_context": {"a": a_ctx, "b": b_ctx},
            "prompt_chars": len(prompt),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "est_input_tokens": est,
            "margin_tokens": margin,
            "budget_total_per_task": est + margin + MAX_TOKENS,
        })
    sum_est = sum(x["est_input_tokens"] for x in freeze_tasks)
    sum_margin = sum(x["margin_tokens"] for x in freeze_tasks)
    output_reserve = MAX_TOKENS * len(freeze_tasks)
    plan = sum_est + sum_margin + output_reserve
    freeze = {
        "schema_version": "d3-prep-freeze-105312/1",
        "demand": 105312,
        "model_calls": 0,
        "purpose": "QA-D3 多跳题离线准备（零模型调用；不发请求，等确认后执行）",
        "entry": "qad3.build_qad3_gen_prompt / run_qad3_generation（复用现有 D3 入口）",
        "quality_rules": {"R1": "单一问句+hop2 实际消费 hop1 结论（bridge_anchor 断言）",
                          "R2": "题面不含桥接结论/等级值（泄露词表断言）",
                          "R3": "evidence_span 逐字命中 hop doc 全文",
                          "ablation": "A/B 单篇全文级缺失锚（规则关键对/阈值口径不在对侧）"},
        "config": {"chars_per_token": CHARS_PER_TOKEN, "margin_ratio": MARGIN_RATIO,
                   "request_max_tokens": MAX_TOKENS},
        "review_105333": {
            "scope": "定向离线复核：后一跳条文能否使用前一跳结论（零模型调用）",
            "civil_aviation": {
                "verdict": "民航 4 项（T1/T3/T4/T4b）保留+收窄",
                "报告主体": "公共航空运输企业→民航地区管理局（98/99 条一致；98 条处理完毕后 15 个工作日内书面报告）",
                "触发条件": "机上扰乱行为（飞行安保清单项：斗殴/手机/吸烟/强占座位）",
                "判断依据": "不在 98 条立即报告五项（（一）非法干扰事件——hop1 定性排除；（二）安保原因安全事故；（三）重要威胁信息；（四）重大空防安全隐患；（五）其他紧急事件——合成限定显式排除兜底项）→落入 99 条（二）月报",
                "收窄内容": "题面补未升级限定（未致伤亡/未危及安全/被及时制止/未引发升级）；premises 增 EXCLUDE_98；hop2 增 evidence_exclusion_98（98 条完整五项清单锚）；hop2_consumption 列逐项排除",
            },
            "taxi": {
                "verdict": "T5/T6/T7 保留（T6 结论翻转改写；三题题面收窄至第九条（二）项考核记录条件）",
                "A级以下口径": "含本级——依据：同域深圳网约车办法（0ff24b98）第六十条『本办法所称“以上”“以下”均含本数』明示+立法技术惯例；广州办法自身无相反限缩（附则/解释条款均无）——S3 复核重点标记",
                "概念区分": "实际等级（T5=Ｂ级/T6=Ａ级：档位条款实际评定）≠等级上限（T7：在岗<6个月最高AA级——上限条款约束本案满分场景，实际评定=AA级）≠个人准入门槛（广州办法九（二）：近3年无A级及以下记录）",
                "T6翻转": "原按『不含本级→通过』构造有误；含本级口径下Ａ级属『A级以下』→该项条件不满足（已改写）",
                "T7稳健": "AA级优于A级，含本级口径下亦不在『A级以下』内——判定不依赖边界取舍",
            },
            "delay_T8": {
                "verdict": "退回（暂缓）——缺同一事件与时点的连接依据",
                "依据": "『航班延误』定义（航班正常管理规定（二））为到港挡轮挡口径（航后统计时点）；6c7b1d71 二十三条『始发站退票』时点在出行前，彼时到港挡轮挡尚未发生，无法以该口径判定；航班正常管理规定第二十七条自身以『航班出港延误或者取消』连接退票办理——出港口径下两跳必要性塌缩（定义与退票办理义务同doc），语料无『出港延误→免收退票费』跨文档独立链",
                "恢复条件": "未来语料补入以出港/取消口径连接免费退票费的独立规则文档时重评",
            },
            "counts": {"候选任务数": 7, "独立规则链数": 2,
                       "链1": "机上扰乱行为清单（飞行安保）→98/99 条报告分流（安保规则）——4 任务共享",
                       "链2": "驾驶员考核档位/等级上限（考核办法）→广州办法九（二）A级以下准入判定——3 任务共享"},
        },
        "review_105338": {
            "scope": "调用前三项定向核对（零模型调用）",
            "T6_boundary_pending": {
                "verdict": "留作边界待审，移出本批调用清单",
                "检索结论": "语料内无适用于广州办法该条款的『以下是否含本级』依据：广州办法自身无含本数/解释条款（附则均无）；上位部令（网络预约出租汽车经营服务管理暂行办法）无附则无含本数条款；广州办法全文『以上/以下』其余用法均为数值区间（1万元以上3万元以下罚款/3年以上驾驶经历/二级甲等以上）或列举引词（以下条件/材料），数值区间惯例不能直接推出等级序列『A级以下』含本级；考核办法无『以下』用法",
                "参考保留": "深圳办法第六十条『以上/以下均含本数』保留为参考（非适用依据）",
                "恢复条件": "获得广州办法适用层级的明示解释（立法解释/规章制定说明/S3 裁定）后重评",
            },
            "T7_narrowed": {
                "verdict": "保留+收窄（hop1 补档位（一）双锚）",
                "核对结论": "封顶句单句只能证明等级上限（≤AA）；推出『实际评为AA』须档位（一）（20分及以上→AAA）+封顶双条款合成——hop1 增 evidence_secondary_grade1 锚，step_result 改两段推导",
            },
            "civil_aviation_bridge_check": {
                "verdict": "T1/T3/T4/T4b 全部退回",
                "检查方法": "拿掉第一跳行为定性，只看题面与报告规则（B doc）",
                "依据": "B（安保规则）定义段自足以涵摄题面行为：『扰乱行为，是指在民用机场或在航空器上不遵守规定，或不听从机场工作人员或机组人员指示，从而扰乱机场或航空器上良好秩序的行为』——4 个题面均写明不听机组劝阻/提示/制止/调整（T1 推搡冲突不听劝阻/T3 提示后仍不关闭/T4 被机组及时发现制止/T4b 拒绝机组调整安排），直接落入『不听从机组人员指示扰乱秩序』→定性+98/99 分流均在 B 内可完成→仍能直接判定月报→伪多跳",
            },
            "counts_final": {"候选任务数": 2, "独立规则链数": 1,
                             "链2_出租准入": "考核办法档位/等级上限→广州办法九（二）A级以下准入判定——T5/T7 共享（T5 档位（四）锚、T7 档位（一）+封顶双锚）"},
        },
        "elimination_register": {
            "伪桥（字面撞词）": "research/insurance 批 25 条（如『三类PLM分类×三类客运班线』『NYHA四级×工伤四级』）",
            "单文档自足": "4 类：公路建筑控制区（粤条例距离+禁止但书俱全）、易制毒品种目录（分类表与管理规则同doc）、麻醉/精神药品品种（语料无第二doc）、航班取消退票（B规则自足的T2散播虚假信息定性）",
            "桥接弱/算术桥": "民航膳宿×机上延误处置、收费清单对比、轨交客流分级（处置链不构成必要先后依赖）",
            "assign句式缺失": "全语料『实体属于第X类/级』事实句仅4条且不成桥",
        },
        "tasks": freeze_tasks,
        "totals": {"tasks": len(freeze_tasks), "requests": len(freeze_tasks),
                   "sum_est_input_tokens": sum_est, "output_reserve": output_reserve,
                   "margin": sum_margin, "plan_tokens": plan, "hard_cap": plan + 1},
        "execution_note": "确认后执行：每项一次调用（补试 0）；执行授权与账本另批；题号由统一登记根扫描分配",
    }
    jf = OUT_DIR / "d3_task_freeze_105312.json"
    jf.write_text(json.dumps(freeze, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if FREEZE_ZIP.exists():
        FREEZE_ZIP.unlink()
    with zipfile.ZipFile(FREEZE_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(jf, "d3_task_freeze_105312.json")
        spec = OUT_DIR / "d3_task_spec_105312.json"
        spec.write_text(json.dumps(
            {"schema_version": "d3-prep-spec-105312/1", "tasks": [
                {k: v for k, v in t.items() if k != "kept_context"} for t in freeze_tasks]},
            ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        zf.write(spec, "d3_task_spec_105312.json")
    print(json.dumps({
        "ready_tasks": len(freeze_tasks),
        "zip": str(FREEZE_ZIP),
        "zip_sha256": hashlib.sha256(FREEZE_ZIP.read_bytes()).hexdigest(),
        "budget": {"sum_est": sum_est, "margin": sum_margin,
                   "output_reserve": output_reserve, "plan_tokens": plan, "hard_cap": plan + 1},
        "elimination": freeze["elimination_register"],
        "model_calls": 0,
    }, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
