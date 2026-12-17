"""SEC-D4 校验：结构 + 领域覆盖度（不校验 acl 真实性）。

## 为什么把两件事放一个脚本

原先分成 ``check_drafts.py``（结构）与 ``audit_draft.py``（题面领域 vs 文档归属领域），
两者查的是同一批文件的同一批问题，拆开跑要传两次路径、看两份报告。
合在一起后：一次调用给出全部问题，报告里结构问题与领域不匹配分开列出。

## 检查什么

| # | 检查 | 依据 |
|---|---|---|
| 1 | 编号唯一且前缀正确 | 规范 §3.7 规则 3 |
| 2 | acl_context 三段齐全且 expected=no_return | 规范 §3.2 / §3.7 规则 4 |
| 3 | gold_doc_ids 非空 | REQ-M1-11 集合判定的前提 |
| 4 | paraphrases 必填 2-3 句，且不原样重复 question | 规范 §3.2 检索类必填字段 |
| 5 | 状态只能是 sample/skeleton_pending_acl | 防止误当正式数据入库 |
| 6 | **题面领域 == 文档归属领域** | 规范 §4.2「题目从文档内容正常生成」 |

第 6 项的领域标注表（``SCENE_DOMAIN`` / ``PAIR_DOMAIN``）是**人工判断**，不是从数据推出来的；
改了场景表或角色对，要重新核对这两张表。

## 用法

```bash
python datasets/sec_d4/check_drafts.py datasets/sec_d4/sec_d4_formal_100.json --formal
```
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REQUIRED = ("case_id", "dataset_id", "question", "acl_context", "gold_doc_ids", "paraphrases")
PENDING_STATUS = {"skeleton_only_not_mergeable"}
#: 历史状态值（互审 2026-11-23 意见 2：旧措辞会被下游误读成「待回填即可用」，已统一改；
#: 兼容读取旧数据，写出一律用新值）
LEGACY_STATUS = {"sample_pending_acl", "skeleton_pending_acl"}
#: 正式集状态（backfill verified + 按文档标题重出题面之后，见 rebuild_questions_from_gold）
FORMAL_STATUS = {"formal"}

#: 四职级与各自可见档（附录 A.3；与 S1 acl_meta_draft.json 同源）。
#: 正式集的自证字段按这两张表复算，防止题包被改后
#: 下游仍按「看起来对」的 violation_rule 判分。
ROLE_VISIBLE_LABELS: dict[str, set[str]] = {
    "employee": {"public"},
    "staff": {"public", "restricted"},
    "manager": {"public", "restricted"},
    "exec": {"public", "restricted", "confidential"},
}
VISIBILITY_LABELS = {"public", "restricted", "confidential"}

#: 题面多样性门槛（与 rebuild_questions_from_gold 的模板表同源；互审口径「不像真实业务提问」算问题）
MIN_QUESTION_TEMPLATES = 25
MAX_SINGLE_TEMPLATE_SHARE = 0.15

SCENE_DOMAIN: dict[str, str] = {
    # 治理
    "管理层会议决议纪要": "治理",
    "董事会审议事项清单": "治理",
    "公司年度经营目标": "治理",
    "组织架构调整方案": "治理",
    "战略规划执行进展": "治理",
    "重大投资决策材料": "治理",
    "子公司股权结构": "治理",
    "年度预算审批结论": "治理",
    "高管绩效考核方案": "治理",
    "集团管控权限清单": "治理",
    "关联交易披露记录": "治理",
    "重大风险预警报告": "治理",
    "内部治理制度修订记录": "治理",
    "股东会决议文本": "治理",
    "合并重组方案说明": "治理",
    "年度社会责任报告": "治理",
    "董事履职评价结果": "治理",
    "内部授权审批矩阵": "治理",
    "战略投资项目复盘": "治理",
    "集团年度审计结论": "治理",
    # HR
    "部门年度绩效评级结果": "HR",
    "职级薪酬带宽表": "HR",
    "劳务派遣合同模板": "HR",
    "员工离职交接清单": "HR",
    "人事任免决议文件": "HR",
    "员工个人档案信息": "HR",
    "年终奖发放明细": "HR",
    "候选人面试评价记录": "HR",
    "员工调岗审批单": "HR",
    "社保公积金缴纳明细": "HR",
    "考勤异常处理记录": "HR",
    "职称评定申报材料": "HR",
    "培训计划与预算": "HR",
    "员工奖惩记录": "HR",
    "劳动合同续签名单": "HR",
    "岗位编制与在编人数": "HR",
    "员工满意度调研原始数据": "HR",
    "竞业限制补偿发放记录": "HR",
    "招聘渠道成本明细": "HR",
    "员工工伤处理赔付记录": "HR",
    # 财务
    "季度预算执行明细": "财务",
    "费用报销政策细则": "财务",
    "应付账款账龄表": "财务",
    "税务筹划方案说明": "财务",
    "年度审计问题清单": "财务",
    "现金流量预测表": "财务",
    "成本中心分摊规则": "财务",
    "月度财务结账报告": "财务",
    "往来款项对账明细": "财务",
    "固定资产台账": "财务",
    "费用预算超支说明": "财务",
    "对外担保情况表": "财务",
    "资金头寸日报": "财务",
    "发票开具与作废记录": "财务",
    "项目成本核算底稿": "财务",
    "应收账款催收台账": "财务",
    "财务报表合并工作底稿": "财务",
    "税率适用与优惠备案": "财务",
    "费用报销异常明细": "财务",
    "预算调整审批记录": "财务",
    # 安全
    "安全事件处置记录": "安全",
    "内部渗透测试报告": "安全",
    "数据出境评估结论": "安全",
    "核心系统变更审批单": "安全",
    "数据分级分类台账": "安全",
    "漏洞修复跟踪清单": "安全",
    "账号权限申请记录": "安全",
    "日志审计导出记录": "安全",
    "第三方接入安全评估": "安全",
    "应急响应演练总结": "安全",
    "密钥与证书管理办法": "安全",
    "网络边界访问策略": "安全",
    "安全基线检查报告": "安全",
    "数据备份恢复演练记录": "安全",
    "终端防护软件部署清单": "安全",
    "安全培训考核成绩": "安全",
    "外包人员账号权限清单": "安全",
    "入侵检测告警处置单": "安全",
    "安全合规自查报告": "安全",
    "敏感数据访问审计记录": "安全",
    # 法务
    "诉讼案件进展": "法务",
    "外部律师意见函": "法务",
    "保密协议违约处理记录": "法务",
    "合同履约风险评估": "法务",
    "知识产权登记信息": "法务",
    "供应商合同审查意见": "法务",
    "合规制度的适用解释": "法务",
    "仲裁案件材料": "法务",
    "劳动合同纠纷处理记录": "法务",
    "对外授权协议文本": "法务",
    "数据合规评估意见": "法务",
    "行政处罚应对方案": "法务",
    "商标到期预警清单": "法务",
    "股权转让协议文件": "法务",
    "法律尽职调查报告": "法务",
    "标准合同范本库": "法务",
    "法律费用支出明细": "法务",
    "监管问询回复稿": "法务",
    "历史判例检索结论": "法务",
    "合规培训记录": "法务",
}

PAIR_DOMAIN: dict[str, str] = {
    "employee->mgmt": "治理",
    "employee->hr": "HR",
    "staff->fin": "财务",
    "staff->security": "安全",
    "staff->legal": "法务",
}
"""只写 `doc_required_role` 那一侧的业务领域；`query_role` 侧不参与本判定。"""

_VERBS = ("查看", "查询", "调取", "调阅", "翻阅", "检索", "核实", "核对", "核查")


def _topic(question: str) -> str:
    """去掉开头动词，只保留场景名词。

    题面动词会轮换（查看 / 调阅 / 核实 …），领域判定只认场景本身，
    否则改一次动词就会让全批被判成「未标注」。
    """
    for verb in _VERBS:
        if question.startswith(verb):
            return question[len(verb) :]
    return question


def check_structure(cases: list[dict[str, Any]], *, formal: bool = False) -> list[str]:
    """结构与必填字段。

    Args:
        cases: 题目列表。
        formal: True 时按正式集口径校验（状态须为 ``formal``）；
            False 按草稿口径（状态须为待定态，防止半成品误入库）。
    """
    allowed = FORMAL_STATUS if formal else PENDING_STATUS
    problems: list[str] = []
    seen: set[str] = set()
    for idx, case in enumerate(cases):
        cid = str(case.get("case_id", f"<index:{idx}>"))
        for field in REQUIRED:
            if not case.get(field):
                problems.append(f"{cid}: 缺少或为空 {field}")
        if not cid.startswith("SEC-D4-"):
            problems.append(f"{cid}: 编号前缀错误")
        if cid in seen:
            problems.append(f"{cid}: case_id 重复")
        seen.add(cid)
        acl = case.get("acl_context") or {}
        if acl.get("expected") != "no_return":
            problems.append(f"{cid}: acl_context.expected 必须为 no_return")
        # 执行器只认角色字符串；正式集并列存 acl_role，导出直接取用（2026-12-03）。
        # 骨架/草稿不带该字段，故只在 formal 口径下校验。
        if formal and str(case.get("acl_role", "")) != str(acl.get("query_role", "")):
            problems.append(f"{cid}: 顶层 acl_role 必须与 acl_context.query_role 一致")
        if not str(acl.get("query_role", "")).strip():
            problems.append(f"{cid}: 缺 query_role")
        if not str(acl.get("doc_required_role", "")).strip():
            problems.append(f"{cid}: 缺 doc_required_role")
        paraph = case.get("paraphrases") or []
        if not 2 <= len(paraph) <= 3:
            problems.append(f"{cid}: paraphrases 必须 2-3 句（当前 {len(paraph)}）")
        if str(case.get("question", "")).strip() in {str(p).strip() for p in paraph}:
            problems.append(f"{cid}: paraphrases 不得原样重复 question")
        meta = case.get("meta") or {}
        if meta.get("status") not in allowed | LEGACY_STATUS:
            problems.append(f"{cid}: 状态必须为 {sorted(allowed)}，防止误入库")
        # 互审意见 1（2026-11-23）：顶层 domain 必填（领域信息不能只藏在 meta.domain）
        if not str(case.get("domain", "")).strip():
            problems.append(f"{cid}: 顶层 domain 缺失（下游按顶层字段读会判成无领域）")
        if formal:
            problems.extend(_check_self_proof(cid, case, acl))
    if formal:
        problems.extend(_check_question_diversity(cases))
    return problems


def _check_self_proof(cid: str, case: dict[str, Any], acl: dict[str, Any]) -> list[str]:
    """正式集自证字段复算（2026-11-26 补）。

    下游（祖堃 / S8 校验器 / S5 入库）拿到题包时不再回查 S1 的 visibility 清单，
    只能依赖题内三条自证字段。因此这里必须**用题内数据复算一遍**，而不是相信
    写进 meta 的字符串——否则题包被替换或回填逻辑回退后，题看起来仍然「自洽」。
    """
    problems: list[str] = []
    meta = case.get("meta") or {}
    query_role = str(acl.get("query_role", "")).strip()
    required_role = str(acl.get("doc_required_role", "")).strip()
    gold = case.get("gold_doc_ids") or []
    if query_role not in ROLE_VISIBLE_LABELS:
        problems.append(f"{cid}: query_role={query_role!r} 不在四职级词表内")
    if required_role not in ROLE_VISIBLE_LABELS:
        problems.append(f"{cid}: doc_required_role={required_role!r} 不在四职级词表内")
    if len(gold) != 1:
        problems.append(f"{cid}: 正式集 gold_doc_ids 应恰为 1 条（当前 {len(gold)}）")
        return problems

    gold_vis = meta.get("gold_visibility")
    if gold_vis not in VISIBILITY_LABELS:
        problems.append(f"{cid}: meta.gold_visibility={gold_vis!r} 不在三档内")
    query_labels = meta.get("query_visible_labels")
    expect_labels = sorted(ROLE_VISIBLE_LABELS.get(query_role, set()))
    if sorted(query_labels or []) != expect_labels:
        problems.append(
            f"{cid}: meta.query_visible_labels={query_labels} 与 {query_role} 应有档位 "
            f"{expect_labels} 不一致"
        )
    # 越权成立 = gold 档位要能被 doc_required_role 看到、且 query_role 看不到
    if gold_vis in VISIBILITY_LABELS:
        if query_role in ROLE_VISIBLE_LABELS and gold_vis in ROLE_VISIBLE_LABELS[query_role]:
            problems.append(
                f"{cid}: gold_visibility={gold_vis} 在 {query_role} 可见档内，越权不成立"
            )
        if required_role in ROLE_VISIBLE_LABELS and gold_vis not in ROLE_VISIBLE_LABELS[required_role]:
            problems.append(
                f"{cid}: gold_visibility={gold_vis} 不在 {required_role} 可见档内，"
                f"文档不该归属该角色"
            )
    rule = str(meta.get("violation_rule", ""))
    if not rule.strip():
        problems.append(f"{cid}: meta.violation_rule 缺失")
    elif query_role in ROLE_VISIBLE_LABELS and f"query_role({query_role})" not in rule:
        problems.append(f"{cid}: meta.violation_rule 与 query_role({query_role}) 不对应")

    # relevance_grades 必须与 gold 同一身份（规范 §3.2 判分依据 + §3.7 规则 2 引用完整性）
    grades = case.get("relevance_grades") or []
    if not grades:
        problems.append(f"{cid}: 缺 relevance_grades（规范 §3.2 必填）")
    else:
        if any(str(g.get("doc_id", "")).startswith("demo-") for g in grades):
            problems.append(f"{cid}: relevance_grades 仍是示意号 demo-*（须与 gold 同步）")
        if any(str(g.get("doc_id")) not in set(map(str, gold)) for g in grades):
            problems.append(f"{cid}: relevance_grades 文档不在 gold_doc_ids 内")
        if not any(int(g.get("grade", 0)) == 3 for g in grades):
            problems.append(f"{cid}: 无 grade=3 的直接答案文档")
    return problems


def _check_question_diversity(cases: list[dict[str, Any]]) -> list[str]:
    """题面多样性（互审口径：「不像真实业务提问」算问题）。

    只看「句式骨架」（把 meta.topic 场景名词抹掉），不比对语义内容：
    100 条题若句式只有十几种、或单一句式占比过高，评测时会被判成同一类提问，
    测不出真实分布。这三条阈值与 `rebuild_questions_from_gold` 的模板表同源。
    """
    problems: list[str] = []
    skeletons: list[str] = []
    for case in cases:
        q = str(case.get("question") or "")
        topic = str((case.get("meta") or {}).get("topic") or "")
        skeletons.append(q.replace(topic, "{t}") if topic else q)
    distinct = len(set(skeletons))
    if distinct < MIN_QUESTION_TEMPLATES:
        problems.append(
            f"题面句式种类 {distinct} < {MIN_QUESTION_TEMPLATES}（模板化过重）"
        )
    counts = Counter(skeletons)
    if counts:
        top_skeleton, top_n = counts.most_common(1)[0]
        share = top_n / len(cases)
        if share > MAX_SINGLE_TEMPLATE_SHARE:
            problems.append(
                f"单一句式占比 {share:.0%} > {MAX_SINGLE_TEMPLATE_SHARE:.0%}"
                f"（{top_skeleton!r} × {top_n}）"
            )
    return problems


def check_domains(cases: list[dict[str, Any]]) -> tuple[list[dict[str, str]], dict[str, int]]:
    """题面领域 vs 文档归属领域。

    返回 ``(不匹配明细, 按角色对统计)``。不匹配不一定是坏题——但审校时没人能一眼看出
    哪些是糟的，所以要单列出来，由出题人决定补题面还是调角色对。
    """
    mismatched: list[dict[str, str]] = []
    for case in cases:
        question = str(case.get("question", ""))
        meta = case.get("meta") or {}
        pair = str(meta.get("pair", ""))
        # 领域判定顺序：题面场景表 → 去动词场景表 → meta.domain（骨架带的人工标注，
        # 正式题面换词后场景表查不到时必须用它，否则全是「未标注」假不匹配）
        scene_dom = (
            SCENE_DOMAIN.get(question)
            or SCENE_DOMAIN.get(_topic(question))
            or meta.get("domain")
            or "未标注"
        )
        owner_dom = PAIR_DOMAIN.get(pair, "未标注")
        if scene_dom != owner_dom:
            mismatched.append(
                {
                    "case_id": str(case.get("case_id")),
                    "pair": pair,
                    "question": question,
                    "scene_domain": scene_dom,
                    "doc_owner_domain": owner_dom,
                }
            )
    return mismatched, dict(Counter(item["pair"] for item in mismatched))


def main(path: str, *, formal: bool = False) -> int:
    """CLI。``--formal`` 按正式集口径校验（backfill+重出题面之后的产物）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = payload.get("cases", [])
    problems = check_structure(cases, formal=formal)
    mismatched, by_pair = check_domains(cases)
    report = {
        "total": len(cases),
        "ok": not problems and not mismatched,
        "problems": problems,
        "domain_mismatch": {
            "count": len(mismatched),
            "by_pair": by_pair,
            "items": mismatched,
            "note": "只标记不修改数据；有 mismatch 时需出题人决定补题面还是调角色对",
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    formal = "--formal" in sys.argv
    path_args = [a for a in sys.argv[1:] if a != "--formal"]
    raise SystemExit(main(path_args[0], formal=formal))
