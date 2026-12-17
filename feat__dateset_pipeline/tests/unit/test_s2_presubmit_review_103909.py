"""103909：送审前逐项核对（presubmit_review）规则回归——零模型调用。

每条规则一触发一通过；正确概括与合法短引文（数字锚被证据覆盖）不拦截。
规则锚定 S3 离线复核 15 题意见形态（scripts/verify_presubmit_103909.py 全量验证）。
"""
from __future__ import annotations

from openkb_eval.datasets.builder.s2_generate.presubmit_review import (
    SEVERITY_BLOCK,
    review_case,
)


def _rv(question, facts, spans, paraphrases=None):
    spans = [{"doc_id": "d1", "span": s} for s in spans]
    return review_case(case_id="QAD1-T000", question=question,
                       paraphrases=paraphrases, facts=facts, gold_spans=spans)


def _codes(rv):
    return [f.code for f in rv.findings]


# R1 缺产品名
def test_r1_missing_product_blocked():
    rv = _rv("该保险的重大疾病保险金设有哪几个档位？",
             ["重大疾病保险金设置低档50,000元、中档100,000元、高档200,000元三个档位"],
             ["可选一：重大疾病保险金 | 低档 50,000元 | 中档 100,000元 | 高档 200,000元"])
    assert "QUESTION_CONTEXT_MISSING_PRODUCT" in _codes(rv)
    assert rv.disposition == SEVERITY_BLOCK


def test_r1_named_product_passes():
    rv = _rv("全民星·中端医疗（2026互联网升级版）的重大疾病保险金设有哪几个档位？",
             ["重大疾病保险金设置低档50,000元、中档100,000元、高档200,000元三个档位"],
             ["可选一：重大疾病保险金 | 低档 50,000元 | 中档 100,000元 | 高档 200,000元"])
    assert rv.disposition == "PASS"


# R2 比较题反向覆盖（维度+对象）
def test_r2_missing_dimension_blocked():
    rv = _rv("计划一与计划二在适用人群、健康告知、等待期、费率及可选责任上有什么区别？",
             ["适用人群：计划一首次投保；计划二转保客户", "等待期：计划一30天"],
             ["| 适用人群 | 首次投保 | 转保客户 | | 等待期 | 30天 | 无 |"])
    codes = _codes(rv)
    assert "ANSWER_SCOPE_INCOMPLETE" in codes
    assert any("可选责任" in f.message for f in rv.findings)


def test_r2_covered_dimensions_pass():
    rv = _rv("计划一与计划二在适用人群、等待期及可选责任上有什么区别？",
             ["适用人群：计划一首次投保；计划二转保客户",
              "等待期：计划一30天；计划二无等待期",
              "可选门急诊（可选责任）：计划一不涵盖；计划二可选（20,000元/年）"],
             ["| 适用人群 | 首次投保 | 转保客户 | | 等待期 | 30天 | 无 |"
              " | 可选门急诊 | 不涵盖 | 可选（20,000元/年） |"])
    assert rv.disposition == "PASS"


def test_r2_single_version_not_compared_no_false_positive():
    # 单对象题（仅一个版本词）不进入比较核对，避免误报
    rv = _rv("计划二包含哪些专属服务？各服务的使用限制是什么？",
             ["特需直付服务：超200家医疗机构直接结算——原文未规定使用次数/限额",
              "预留高端病房：协助安排VIP/特需/国际部病房，每年限1次"],
             ["| 特需直付服务 | 超200家医疗机构直接结算 | | 预留高端病房 | 每年限1次 |"])
    assert rv.disposition == "PASS"


# R3 证据覆盖（数字锚/公共子串）
def test_r3_unanchored_fact_blocked():
    rv = _rv("二次重疾与二次恶性肿瘤理赔后的重新投保规则有何区别？",
             ["二次恶性肿瘤理赔后：本责任终止；若未购二次重疾或二次重疾已理赔，合同终止；否则接受二次重疾重新投保"],
             ["| 二次重疾 | 本责任终止。若未购二次恶性肿瘤或二次恶性肿瘤已理赔，合同终止；"
              "否则接受二次恶性肿瘤重新投保（需有一次确诊为恶性肿瘤-重度）。|"])
    assert "EVIDENCE_COVERAGE_INCOMPLETE" in _codes(rv)
    assert rv.disposition == SEVERITY_BLOCK


def test_r3_anchored_fact_passes():
    # 合法短引文/正确概括：数字锚被证据覆盖（含千分位与万↔元换算）
    rv = _rv("可选重疾保险金有哪些档位？",
             ["可选重疾保险金：计划一可选（低档50,000元/中档100,000元/高档200,000元）"],
             ["| 可选重疾保险金 | **可选**（5万/10万/20万） |"])
    assert rv.disposition == "PASS"


def test_r3_coverage_map_records_fact_span_mapping():
    rv = _rv("计划一的等待期是多久？", ["等待期：计划一为一般住院30天"],
             ["| 等待期 | 一般住院30天 / 重疾90天 |"])
    assert rv.coverage_map and rv.coverage_map[0]["supported"] is True


# R4 穷举压缩
def test_r4_collapsed_list_blocked():
    rv = _rv("昂贵医院名单（选项一不涵盖）包括哪些医疗机构？",
             ["昂贵医院包括北京和睦家医院（将台路院区）等和睦家机构、上海东方国际医疗中心"],
             ["北京和睦家医院（将台路院区）、天津和睦家医院、青岛和睦家医院"])
    assert "EXHAUSTIVE_LIST_COLLAPSED" in _codes(rv)


def test_r4_full_list_passes():
    rv = _rv("昂贵医院名单（选项一不涵盖）包括哪些医疗机构？",
             ["昂贵医院包括北京和睦家医院（将台路院区）、天津和睦家医院、青岛和睦家医院"],
             ["北京和睦家医院（将台路院区）、天津和睦家医院、青岛和睦家医院"])
    assert rv.disposition == "PASS"


# R5 字段丢失
def test_r5_token_loss_blocked():
    rv = _rv("年交版与月交版的重新投保窗口期分别是多久？",
             ["年交版开放90天窗口", "版开放60天窗口"],
             ["年交版开放 90 天窗口（期满前60天+期满后30天）版开放 60 天窗口"])
    assert "SOURCE_OR_EXPORT_TOKEN_LOSS" in _codes(rv)


# R6 区间端点重叠
def test_r6_boundary_overlap_blocked():
    spans = ["| 0-3次 | 0% | | 4-10次 | 标准涨幅 | | 10次以上 | 标准涨幅+12% |"]
    rv = _rv("按年度门诊理赔次数如何分档确定续保涨幅？",
             ["0-3次：0%", "4-10次：标准涨幅", "10次以上：标准涨幅+12%"], spans)
    assert "BOUNDARY_OVERLAP" in _codes(rv)
    assert rv.disposition == SEVERITY_BLOCK


def test_r6_explicit_inclusive_passes():
    spans = ["| 0-3次 | 0% | | 4-10次 | 标准涨幅 | | 10次及以上（含10次） | +12% |"]
    rv = _rv("按年度门诊理赔次数如何分档确定续保涨幅？",
             ["0-3次：0%", "4-10次：标准涨幅", "10次及以上（含10次）：+12%"], spans)
    assert rv.disposition == "PASS"


def test_r6_complementary_age_band_not_flagged():
    # 互补年龄表述（"15岁以下"+"15-75岁"+"75岁以上"）不判重叠
    spans = ["年龄15岁以下或75岁以上→标准版（免健告版仅15-75岁）"]
    rv = _rv("标准版与免健告版分别适合什么人群？",
             ["标准版适合健康状况好人群", "免健告版仅15-75岁"], spans)
    assert "BOUNDARY_OVERLAP" not in _codes(rv)


# R7 未规定次数显式化（S2 待核）
def test_r7_unstated_limit_s2_review():
    rv = _rv("计划二包含哪些专属服务？各服务的使用限制是什么？",
             ["特需直付服务：超200家医疗机构，特定疾病就医费用直接结算"],
             ["| 特需直付服务 | 超200家医疗机构直接结算 |"])
    assert "UNSTATED_LIMIT_NOT_EXPLICIT" in _codes(rv)
    assert rv.disposition == "S2_REVIEW"


def test_r7_explicit_limit_passes():
    rv = _rv("计划二包含哪些专属服务？各服务的使用限制是什么？",
             ["特需直付服务：超200家医疗机构直接结算——原文未规定使用次数/限额"],
             ["| 特需直付服务 | 超200家医疗机构直接结算 |"])
    assert rv.disposition == "PASS"


# R8 题面连读/错字（S2 待核）
def test_r8_wording_ambiguous_s2_review():
    rv = _rv("全民星诊中的『诊中』阶段包含哪些增值服务？",
             ["住院陪诊：不限疾病，1次/年"],
             ["| 住院陪诊 | 不限疾病 | 1次/年 |"])
    assert "QUESTION_WORDING_AMBIGUOUS" in _codes(rv)


# R9 原文语序歧义（S2 待核）
def test_r9_wording_redundancy_s2_review():
    rv = _rv("新婚加保的申请时限和起保日期规则是什么？",
             ["新婚加保超出时限则需于下一个保险年度前生效前进行申请"],
             ["超出时限则需于下一个保险年度前生效前进行申请"])
    assert "SOURCE_WORDING_AMBIGUOUS" in _codes(rv)


# R10 比例可疑（S2 待核）
def test_r10_ratio_anomaly_s2_review():
    rv = _rv("特定药品费用保险金包含哪三类费用？",
             ["第一类为恶性肿瘤院外特药及基因检测费用"],
             ["基因检测费用：指定机构内100%赔付，非指定机构100%赔付（上限2万元）"])
    assert "SOURCE_RATIO_ANOMALY" in _codes(rv)


# R11 题外要点（S2 待核）
def test_r11_fact_overreach_s2_review():
    rv = _rv("特定药品费用医疗保险金（300万）包含哪三类费用？",
             ["包含三类费用：恶性肿瘤特药及基因检测、罕见病特药、进口药",
              "社保目录内药品社保报销后100%赔付；目录外100%赔付"],
             ["包含三类费用：恶性肿瘤特药及基因检测、罕见病特药、进口药。"
              "社保目录内药品社保报销后100%赔付；目录外100%赔付"])
    assert "FACT_OVERREACH" in _codes(rv)
    assert rv.disposition == "S2_REVIEW"
