"""送审前逐项核对：题面 / verification_facts / gold_spans 三方一致性检查（需求 103909）。

定位：`build_s3_intake` 的组装检查（文件五件套指纹/计数对账）之上补一层**内容级**
检查——零模型、确定性规则：

- 每条检查记录标明问题点对应哪些答案要点（fact 索引）与原文证据（span 索引+摘录）；
- 反向检查：题面枚举的维度/比较对象逐项核对 facts 覆盖；
- 可确定缺陷（证据覆盖不全/穷举压缩/字段丢失/区间重叠/缺产品名/漏对照项）→ BLOCK；
- 无法可靠自动判定的语义项（原文语序歧义/比例可疑/适用对象语义/未规定次数显式化/
  题面疑似错字/题外要点）→ S2_REVIEW（人工处理后再送审），不硬拦；
- 正确概括与合法短引文（数字锚被证据覆盖、对象均衡）不触发拦截。

验证锚：本模块规则以 103493 批次 S3 离线复核 15 题意见为回归集
（scripts/verify_presubmit_103909.py 逐题记录旧版触发与修订版处理）。
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 检查分级：BLOCK=拦截禁止送审；S2_REVIEW=待核（人工处理后再送审）
SEVERITY_BLOCK = "BLOCK"
SEVERITY_S2_REVIEW = "S2_REVIEW"

#: 产品名特征（题面含其一即视为已给产品名）：中点全名/年份版次/条款括注
_PRODUCT_NAME_HINTS = (
    "·",
    "（互联网专属）",
    "(互联网专属)",
    "（免健告版）",
    "(免健告版)",
    "中端医疗（2026",
    "2024精选个人",
    "2025版",
    "2026版",
    "2026互联网升级版",
)
#: 指代模式：题面用指代词且无产品名特征 → 缺产品名（S3: 0135/0153/0156/0160/0175）
_REFERENCE_PATTERNS = re.compile(r"该保险|该产品|这款产品|这款孕产妇医疗险|该款产品|本款产品")

#: 比较对象版本词（比较题反向覆盖核对；S3: 0138/0157）
_COMPARE_VERSION_WORDS = (
    "计划一",
    "计划二",
    "选项一",
    "选项二",
    "标准健告版",
    "标准版",
    "免健告版",
    "年交版",
    "月交版",
)

#: 题面枚举维度词（比较题顿号/及/分别结构中的必答维度；S3: 0138 漏"可选责任"）。
#: 仅在比较语境（题面出现≥2 个版本词）下检查；泛词（名单/服务/保障/次数/限额）
#: 不入表——分别由穷举压缩、未规定次数与数字锚规则专管。
_DIMENSION_WORDS = (
    "可选责任",
    "可选门急诊",
    "可选重疾",
    "适用人群",
    "健康告知",
    "健告",
    "等待期",
    "犹豫期",
    "费率",
    "保费",
    "赔付",
    "免赔额",
    "比例",
    "适合人群",
    "窗口期",
    "转换",
    "方向",
)

#: 穷举意图（题面要求完整名单；S3: 0143）
_EXHAUSTIVE_INTENT = re.compile(r"名单|完整列出|逐项列?出|分别有哪些|有哪些(机构|医院|诊所|中心|疾病|药品|项目|服务)")
#: facts 压缩模式：以"等+类词"收尾的列表（S3: 0143"等和睦家机构"）
_COLLAPSED_LIST = re.compile(r"等.{0,10}(机构|医院|诊所|中心|疾病|药品|项目|服务|系列|品牌)")

#: 字段丢失模式：受控原件/导出层丢词（S3: 0165"版开放60天""版可重新投保至版"）
_TOKEN_LOSS = re.compile(r"(?<![月年交\w])版\s*(开放|可|仅|费)|（\s*版\s*）|\(\s*版\s*\)|年交\s*/\s*（|月交\s*/\s*（")

#: 区间端点重叠（S3: 0173"4-10次"与"10次以上"）：闭区间含端点 + "N次以上"共享端点
_RANGE_CLOSED = re.compile(r"(\d+)\s*[-—~至]\s*(\d+)\s*(次|岁|天|日|元|万|%|人|年)")
_RANGE_OPEN_ABOVE = re.compile(r"(\d+)\s*(次|岁|天|日|元|万|%|人|年)\s*以上")
_EXPLICIT_INCLUSIVE = ("及以上", "含第", "（含", "(含", "包含本数")

#: 使用次数询问（S3: 0166 未规定次数须显式）
_LIMIT_INTENT = re.compile(r"使用限制|次数限制|次数是怎样|几次|多久一次|限额如何|限制条款")
#: facts 条目含次数数字或"原文未规定"类显式标记
_HAS_EXPLICIT_LIMIT = re.compile(r"\d+\s*次|每年限|每年\s*\d|限\s*\d+|累计限|原文未规定|未载明|未规定次数|表中为|不限次|最长\s*\d+|\d+\s*天|\d+\s*小时")

#: 产品词+阶段词连读（S3: 0164"全民星诊中的『诊中』"）
_STAGE_WORDS = ("诊前", "诊中", "诊后")
_KNOWN_PRODUCTS = (
    "全民星",
    "尊享e生",
    "众民保",
    "平安人生",
    "好孕保",
    "欣享人生",
    "精选个人",
    "住院保",
    "全明星",
    "孝欣保",
    "宝贝无忧",
    "黎明五福保",
)

#: 原文语序歧义（S3: 0185"下一个保险年度前生效前"叠用）
_WORDING_REDUNDANCY = re.compile(r"(年度|期间|日|年)前生效前")

#: 比例可疑（S3: 0189"指定机构内100%赔付，非指定机构100%赔付（上限2万元）"）
_RATIO_ANOMALY = re.compile(r"100%\s*赔付.{0,40}?非.{0,12}?100%|内\s*100%.{0,40}?外\s*100%")

#: 题面枚举型（问类别清单）而 facts 带题外比例细则（S3: 0189）
_ENUM_QUESTION = re.compile(r"哪三类|哪几类|包含哪些|有哪些类型|分哪三类|下设的")

#: 数字锚抽取（事实↔证据支撑判定）：数值（含千分位逗号）+单位类别（"周岁"归一为"岁"）
_NUM_ANCHOR = re.compile(
    r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(万亿|亿元|万元|亿元|亿|万|元|%|折|天|日|次|周岁|岁|人|条|种|个|项|家|款|年|月|周|页|分)?"
)
_UNIT_SCALE = {"万亿": 1e12, "亿元": 1e8, "亿": 1e8, "万元": 1e4, "万": 1e4}
_UNIT_ALIAS = {"周岁": "岁", "元": "yuan", "万元": "yuan"}
_YEAR_LIKE = re.compile(r"^20\d{2}$")

#: 子句切分（fact 内部以；/。/, 分隔，逐子句判支撑）
_CLAUSE_SPLIT = re.compile(r"[；;。]\s*")

#: 引号实体段（103965）：『』/「」/“” 内为实质断言（列名/字段名/条目名）
_QUOTED_ENTITY = re.compile(r"[『「“]([^』」”]{2,24})[』」”]")
#: 括注重述段（103965）：圆括号内的等价重述（如「（归属自身免疫性疾病）」）
_PAREN_ENTITY = re.compile(r"（([^（）]{6,48})）")

# ---------------------------------------------------------------- 文本卫生门
# 109168（S3 四包复核反馈类型化）：题面层的确定性缺陷——异常标点连用、
# 邻接重词（地址池地址池）、括号重述（攻击（攻击））、长段整段重复
# （workList 整段重复）、代码围栏、繁体/同形字残字（Kubernetes 变体）、
# 内部字段名串入题面（shortLabel/workList/bubble）。
# 仅作用于题面文本（question+paraphrases）——facts/证据原文合法重复法规
# 引文不触发；尾串稿属语义项不自判（由 S2_REVIEW 人工层承接）。

#: 异常标点连用：？。/。？/？？/。。/！？ 等成对误用（S3: D3-0006「？。」）
_HYGIENE_PUNCT = re.compile(r"[？?]。|。[？?]|[？?]{2,}|。{2,}|[！!][？?]|[？?][！!]")
#: 邻接重词：2-8 字汉字段紧跟自身（S3: D3-0006「地址池地址池」）
_HYGIENE_ADJ_DUP = re.compile(r"([一-鿿]{2,8})\1")
#: 括号重述：X（X）——与邻接重词同源（S3: D3-0005「攻击（攻击）」）
_HYGIENE_PAREN_DUP = re.compile(r"([一-鿿A-Za-z0-9]{2,8})[（(]\1[）)]")
#: 代码围栏（S3: D3-0015 prompt 含围栏代码块——题面侧硬拦）
_HYGIENE_FENCE = "```"
#: 繁体/同形残字：常见繁体字与 Kubernetes 同形/缺尾变体（S3: D3-0010）
_HYGIENE_TRADITIONAL = re.compile(
    r"[艙壓碼網絡節點龍齡員額導師務類別發長門閉]|"
    r"[Kk]ubernete(?!s)[A-Za-zａ-ｚＡ-Ｚ]?")
#: 内部字段名串入题面（S3: D3-0005 shortLabel / D3-0009 workList / D3-0015 bubble）
_HYGIENE_FIELD_LABELS = (
    "shortLabel", "short_label", "workList", "work_list",
    "bubble.innerHTML", "gold_answer", "evidence_span", "key_facts",
)
#: 整段重复检测：plain 视图 ≥20 字连续段出现 ≥2 次（S3: D3-0009 workList 整段）
_HYGIENE_SEG_MIN = 20


def _hygiene_repeat_segments(plain: str) -> list[str]:
    """plain 视图中出现≥2 次的 ≥20 字连续段（滑窗步长 4，非重叠计数）。"""
    hits: list[str] = []
    seen: dict[str, int] = {}
    for i in range(0, max(1, len(plain) - _HYGIENE_SEG_MIN), 4):
        seg = plain[i:i + _HYGIENE_SEG_MIN]
        if len(seg) < _HYGIENE_SEG_MIN:
            break
        seen[seg] = seen.get(seg, 0) + 1
    return [s for s, c in seen.items() if c >= 2][:4]



def _plain(s: str) -> str:
    """去 markdown 强调/空白后的匹配视图。"""
    return re.sub(r"[\s\*|#>`]+", "", s or "")


@dataclass
class CheckFinding:
    code: str
    severity: str
    message: str
    fact_idx: int | None = None
    span_idx: int | None = None
    excerpt: str = ""


@dataclass
class CaseReview:
    case_id: str
    disposition: str  # PASS | BLOCK | S2_REVIEW
    findings: list[CheckFinding] = field(default_factory=list)
    #: 每个 fact 的支撑映射（问题点↔答案要点↔原文证据）
    coverage_map: list[dict[str, Any]] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "disposition": self.disposition,
            "findings": [
                {
                    "code": f.code,
                    "severity": f.severity,
                    "message": f.message,
                    "fact_idx": f.fact_idx,
                    "span_idx": f.span_idx,
                    "excerpt": f.excerpt[:160],
                }
                for f in self.findings
            ],
            "coverage_map": self.coverage_map,
        }


# ---------------------------------------------------------------- 锚与支撑判定


def _num_anchors(text: str) -> list[tuple[float, str]]:
    """数值锚集合：(归一数值, 单位类别)。年份视为普通数字（不参与单位匹配）。"""
    out: list[tuple[float, str]] = []
    for m in _NUM_ANCHOR.finditer(text or ""):
        val, unit = m.group(1), m.group(2) or ""
        if _YEAR_LIKE.match(val) and not unit:
            continue
        num = float(val.replace(",", ""))
        scale = _UNIT_SCALE.get(unit)
        if scale:
            num *= scale
            unit = "yuan"
        unit = _UNIT_ALIAS.get(unit, unit)
        out.append((num, unit or "plain"))
    return out


def _longest_common_run(a: str, b: str) -> int:
    """最长公共连续子串长度（plain 视图）。"""
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return max((b2.size for b2 in sm.get_matching_blocks()), default=0)


def clause_supported(clause: str, span_text: str, span_plain: str) -> dict[str, Any]:
    """子句支撑判定：数字锚优先（全部锚在证据中数值等价出现），无数字锚用最长公共子串。

    返回 {supported, anchor}；anchor 登记判定依据（数字锚列表或公共子串长度）。
    """
    anchors = _num_anchors(clause)
    ev_nums = set(_num_anchors(span_text))
    if anchors:
        missing = [(v, u) for v, u in anchors if (v, u) not in ev_nums]
        return {"supported": not missing, "anchor": {"kind": "numeric", "missing": missing[:4]}}
    c_plain = _plain(clause)
    if len(c_plain) < 6:
        return {"supported": True, "anchor": {"kind": "short-clause"}}
    lcs = _longest_common_run(c_plain, span_plain)
    need = min(10, max(4, (len(c_plain) * 3) // 5))
    return {"supported": lcs >= need, "anchor": {"kind": "lcs", "len": lcs, "need": need}}


# ---------------------------------------------------------------- 逐题检查


def review_question_hygiene(
    question: str, paraphrases: list[str] | None = None
) -> list[CheckFinding]:
    """题面文本卫生门（109185 公开入口；109168 R12 规则原样）。

    供非 D1 形态的题面（如 D3 多跳题面）单独复用——只查 question+paraphrases
    层的确定性缺陷，不触碰 facts/证据（合法引文重复不触发）。
    """
    q_all = question + " " + " ".join(paraphrases or [])
    findings: list[CheckFinding] = []
    m = _HYGIENE_PUNCT.search(q_all)
    if m:
        findings.append(CheckFinding(
            "QUESTION_ABNORMAL_PUNCT", SEVERITY_BLOCK,
            "题面存在异常标点连用（？。/。。等）——修订后再送审",
            excerpt=m.group(),
        ))
    m = _HYGIENE_ADJ_DUP.search(_plain(q_all))
    if m:
        findings.append(CheckFinding(
            "QUESTION_ADJACENT_WORD_DUP", SEVERITY_BLOCK,
            f"题面邻接重词「{m.group(0)}」——去重后再送审",
            excerpt=m.group(),
        ))
    m = _HYGIENE_PAREN_DUP.search(question)
    if m:
        findings.append(CheckFinding(
            "QUESTION_PAREN_REDUNDANT", SEVERITY_BLOCK,
            f"题面括号重述「{m.group(0)}」——改单值后再送审",
            excerpt=m.group(),
        ))
    if _HYGIENE_FENCE in q_all:
        findings.append(CheckFinding(
            "QUESTION_CODE_FENCE", SEVERITY_BLOCK,
            "题面含代码围栏（```）——改普通文本后再送审",
            excerpt="```",
        ))
    m = _HYGIENE_TRADITIONAL.search(q_all)
    if m:
        findings.append(CheckFinding(
            "QUESTION_TRADITIONAL_RESIDUE", SEVERITY_S2_REVIEW,
            f"题面疑似繁体/同形残字「{m.group(0)}」——统一简体/规范名后复核",
            excerpt=m.group(),
        ))
    leaked = [k for k in _HYGIENE_FIELD_LABELS if k in q_all]
    if leaked:
        findings.append(CheckFinding(
            "QUESTION_FIELD_LABEL_LEAK", SEVERITY_S2_REVIEW,
            f"题面含内部字段名（{'、'.join(leaked[:3])}）——按用户可读表述改写后复核",
            excerpt=leaked[0],
        ))
    for seg in _hygiene_repeat_segments(_plain(q_all)):
        findings.append(CheckFinding(
            "QUESTION_REPEAT_SEGMENT", SEVERITY_BLOCK,
            f"题面整段重复（≥{_HYGIENE_SEG_MIN} 字连续段出现≥2 次）——删除重复段",
            excerpt=seg[:48] + "…",
        ))
        break
    return findings


def review_case(
    *,
    case_id: str,
    question: str,
    paraphrases: list[str] | None,
    facts: list[str],
    gold_spans: list[dict[str, Any]],
) -> CaseReview:
    """对单个候选单元执行送审前逐项核对（零模型调用）。"""
    review = CaseReview(case_id=case_id, disposition="PASS")
    findings = review.findings
    span_text = "\n".join(str(s.get("span") or "") for s in gold_spans)
    span_plain = _plain(span_text)
    facts_text = "\n".join(facts)
    q_all = question + " " + " ".join(paraphrases or [])

    # R12 文本卫生门（109168 S3 反馈类型化；仅题面层，证据/要点合法引文不触发）
    findings.extend(review_question_hygiene(question, paraphrases))

    # R1 缺产品名（BLOCK；S3: 0135/0153/0156/0160/0175）
    if _REFERENCE_PATTERNS.search(question) and not any(h in question for h in _PRODUCT_NAME_HINTS):
        findings.append(CheckFinding(
            "QUESTION_CONTEXT_MISSING_PRODUCT", SEVERITY_BLOCK,
            "题面使用指代词（该保险/该产品/这款…）且无产品名特征（全名中点/年份版次/条款括注）",
            excerpt=_REFERENCE_PATTERNS.search(question).group(),  # type: ignore[union-attr]
        ))

    # R2 反向覆盖（BLOCK；S3: 0138 漏可选责任、0157 漏标准健告版对照项）
    # 仅比较语境（题面≥2 个版本词）下逐项核对，避免单对象题误报
    q_versions = [w for w in _COMPARE_VERSION_WORDS if w in question]
    if len(q_versions) >= 2:
        #: 维度近义锚：题面维度词与 facts 的等价表述（可选责任↔可选/加购；转换↔重新投保至/转）
        dim_alias = {
            "可选责任": ("可选", "加购"),
            "转换": ("重新投保至", "转"),
            "方向": ("重新投保至", "方向"),
            "保费": ("保费", "费率", "元"),
            "赔付": ("赔付", "报销", "赔"),
            "健告": ("健告", "告知"),
            "适合人群": ("适合", "适用人群", "人群"),
            "窗口期": ("窗口", "期满前"),
        }
        missing_dims = []
        for w in _DIMENSION_WORDS:
            if w not in question:
                continue
            aliases = dim_alias.get(w, (w,))
            if not any(a in facts_text for a in aliases):
                missing_dims.append(w)
        if missing_dims:
            findings.append(CheckFinding(
                "ANSWER_SCOPE_INCOMPLETE", SEVERITY_BLOCK,
                f"题面枚举的必答维度未出现在答案要点：{('、'.join(missing_dims))}",
                excerpt="题面维度词缺失于 verification_facts",
            ))
        missing_versions = [w for w in q_versions if w not in facts_text]
        if missing_versions:
            findings.append(CheckFinding(
                "ANSWER_SCOPE_INCOMPLETE", SEVERITY_BLOCK,
                f"题面比较对象未在答案要点中覆盖：{('、'.join(sorted(set(missing_versions))))}",
                excerpt="比较对象缺失于 verification_facts",
            ))

    # R3 证据覆盖（BLOCK；S3: 0147 二次恶性肿瘤条款无完整 span 支撑）
    for i, fact in enumerate(facts):
        clauses = [c for c in _CLAUSE_SPLIT.split(fact) if c and len(_plain(c)) >= 6]
        if not clauses:
            clauses = [fact]
        supported_any = False
        detail_best: dict[str, Any] = {}
        span_numset = set(_num_anchors(span_text))
        # 103965 三类逐字锚（均要求内容在 span_plain 连续逐字出现，不放宽 LCS 比例；
        # 仅修正表格单元格分隔/连接语对整句 LCS 的稀释误拦）：
        # ① 引号实体锚：『』/「」/“” 内为实质断言（枚举列名/字段名/条目名）——
        #    全部引号段（plain≥3）逐字出现，且引号外残余为连接语（plain≤10、
        #    无数字锚缺失）；残余超长仍走子句 LCS，不得借引号夹带未锚定断言。
        quoted = [q for q in _QUOTED_ENTITY.findall(fact) if len(_plain(q)) >= 3]
        if quoted:
            residual_plain = _plain(_QUOTED_ENTITY.sub("", fact))
            res_missing = [(v, u) for v, u in _num_anchors(_QUOTED_ENTITY.sub("", fact))
                           if (v, u) not in span_numset]
            if (all(_plain(q) in span_plain for q in quoted)
                    and len(residual_plain) <= 10 and not res_missing):
                supported_any = True
                detail_best = {"kind": "quoted-entity",
                               "entities": [_plain(q) for q in quoted]}
        # ② 标签-值锚：「标签：值」型要点（表格型证据中标签与值分处不同单元格，
        #    如「硼中子/光免疫：日本指定医院」）——标签段与值段（plain≥3）均逐字出现。
        if not supported_any and "：" in fact:
            for c in clauses:
                if "：" not in c:
                    continue
                label, _, value = c.partition("：")
                lp, vp = _plain(label), _plain(value)
                if len(lp) >= 3 and len(vp) >= 3 and lp in span_plain and vp in span_plain:
                    supported_any = True
                    detail_best = {"kind": "label-value", "label": lp, "value": vp}
                    break
        # ③ 括注重述锚：圆括号内的等价重述段（plain≥6，如「（归属自身免疫性疾病）」）
        #    逐字出现即支撑该 fact（括注为作者自证的等价表述）。
        if not supported_any:
            for pm in _PAREN_ENTITY.finditer(fact):
                pp = _plain(pm.group(1))
                if len(pp) >= 6 and pp in span_plain:
                    supported_any = True
                    detail_best = {"kind": "paren-restate", "entity": pp}
                    break
        if not supported_any:
            for c in clauses:
                r = clause_supported(c, span_text, span_plain)
                if r["supported"]:
                    supported_any = True
                    detail_best = r
                    break
                detail_best = detail_best or r
        review.coverage_map.append({
            "fact_idx": i, "fact_head": fact[:48],
            "supported": supported_any, "anchor": detail_best.get("anchor"),
        })
        if not supported_any:
            findings.append(CheckFinding(
                "EVIDENCE_COVERAGE_INCOMPLETE", SEVERITY_BLOCK,
                f"答案要点[{i}]在全部 gold span 中无支撑（数字锚缺失或公共子串不足），无法复算",
                fact_idx=i, excerpt=fact[:120],
            ))

    # R4 穷举压缩（BLOCK；S3: 0143）
    if _EXHAUSTIVE_INTENT.search(q_all):
        for i, fact in enumerate(facts):
            m = _COLLAPSED_LIST.search(fact)
            if m:
                findings.append(CheckFinding(
                    "EXHAUSTIVE_LIST_COLLAPSED", SEVERITY_BLOCK,
                    "题面要求完整名单，答案要点以'等+类词'压缩了逐项清单",
                    fact_idx=i, excerpt=m.group(),
                ))

    # R5 字段丢失（BLOCK；S3: 0165）
    for src_idx, text in (("facts", facts_text), ("spans", span_text)):
        m = _TOKEN_LOSS.search(text)
        if m:
            findings.append(CheckFinding(
                "SOURCE_OR_EXPORT_TOKEN_LOSS", SEVERITY_BLOCK,
                f"{src_idx} 出现孤立'版'字段模式（如'版开放…/（版）'），疑似导出或原件转换丢词",
                excerpt=m.group(),
            ))

    # R6 区间端点重叠（BLOCK；S3: 0173）
    # 互补豁免：同现"N岁以下"且与闭区间下端相同时视为互补年龄/范围表述（惯例互补，
    # 如"15-75岁"+"15岁以下/75岁以上"），不判重叠；档位/涨幅类共享端点仍拦截。
    combined = span_text + "\n" + facts_text
    if not any(k in combined for k in _EXPLICIT_INCLUSIVE):
        closed = [(int(m.group(1)), int(m.group(2)), m.group(3)) for m in _RANGE_CLOSED.finditer(combined)]
        open_above = {(int(m.group(1)), m.group(2)) for m in _RANGE_OPEN_ABOVE.finditer(combined)}
        below = {int(m.group(1)) for m in re.finditer(r"(\d+)\s*(?:周?岁|次|天|日|元)\s*以下", combined)}
        overlap = [
            (a, b, u) for a, b, u in closed
            if (b, u) in open_above and not (a in below)  # 下端存在"N以下"互补表述
        ]
        if overlap:
            a, b, u = overlap[0]
            findings.append(CheckFinding(
                "BOUNDARY_OVERLAP", SEVERITY_BLOCK,
                f"数值区间端点重叠：闭区间'{a}-{b}{u}'与'{b}{u}以上'共享端点 {b}，归属未写明",
                excerpt=f"{a}-{b}{u} / {b}{u}以上",
            ))

    # R7 未规定次数显式化（S2_REVIEW；S3: 0166）
    if _LIMIT_INTENT.search(q_all):
        for i, fact in enumerate(facts):
            if ("：" in fact or "服务" in fact) and not _HAS_EXPLICIT_LIMIT.search(fact):
                findings.append(CheckFinding(
                    "UNSTATED_LIMIT_NOT_EXPLICIT", SEVERITY_S2_REVIEW,
                    "题面询问使用限制，该服务要点既无数次数/限额也未写'原文未规定次数'——缺字段不得当作无限次",
                    fact_idx=i, excerpt=fact[:80],
                ))

    # R8 题面疑似连读/错字（S2_REVIEW；S3: 0164）
    for prod in _KNOWN_PRODUCTS:
        for stage in _STAGE_WORDS:
            if prod + stage in _plain(question) and not any(h in question for h in _PRODUCT_NAME_HINTS):
                findings.append(CheckFinding(
                    "QUESTION_WORDING_AMBIGUOUS", SEVERITY_S2_REVIEW,
                    f"题面'{prod}{stage}'疑似产品名与服务阶段连读（产品全名或阶段定语未完整出现）",
                    excerpt=f"{prod}{stage}",
                ))

    # R9 原文语序歧义（S2_REVIEW；S3: 0185）
    m = _WORDING_REDUNDANCY.search(span_text) or _WORDING_REDUNDANCY.search(facts_text)
    if m:
        findings.append(CheckFinding(
            "SOURCE_WORDING_AMBIGUOUS", SEVERITY_S2_REVIEW,
            "证据/要点含'X前生效前'叠用语序，申请截止点语义需人工核对原文",
            excerpt=m.group(),
        ))

    # R10 比例可疑（S2_REVIEW；S3: 0189）
    m = _RATIO_ANOMALY.search(span_text) or _RATIO_ANOMALY.search(facts_text)
    if m:
        findings.append(CheckFinding(
            "SOURCE_RATIO_ANOMALY", SEVERITY_S2_REVIEW,
            "证据含'指定/非指定（内/外）同为 100% 赔付'对比表述，比例口径可疑需来源核实",
            excerpt=m.group()[:120],
        ))

    # R11 题外要点（S2_REVIEW；S3: 0189 facts 把比例列为必答而题面只问类别）
    if _ENUM_QUESTION.search(question) and "%" not in question:
        ratio_facts = [i for i, f in enumerate(facts) if "%" in f]
        if ratio_facts:
            findings.append(CheckFinding(
                "FACT_OVERREACH", SEVERITY_S2_REVIEW,
                f"题面为类别枚举型，要点[{('、'.join(map(str, ratio_facts)))}]含题面未问的比例细则",
                fact_idx=ratio_facts[0], excerpt=facts[ratio_facts[0]][:80],
            ))

    if any(f.severity == SEVERITY_BLOCK for f in findings):
        review.disposition = SEVERITY_BLOCK
    elif findings:
        review.disposition = SEVERITY_S2_REVIEW
    return review


# ---------------------------------------------------------------- run 目录入口


def review_run_dir(run_dir: Path, *, out_path: Path | None = None) -> dict[str, Any]:
    """对一次生成运行目录做送审前逐项核对；明细落 presubmit_review.jsonl。

    返回 {reviewed, blocked, s2_review, passed, records:[…], blocking_codes:[…]}。
    candidates.jsonl 缺失或 verification_facts.json 缺失时如实登记（不抛出）。
    """
    run_dir = Path(run_dir)
    cands_path = run_dir / "candidates.jsonl"
    facts_path = run_dir / "verification_facts.json"
    records: list[dict[str, Any]] = []
    if not cands_path.exists() or not facts_path.exists():
        return {
            "reviewed": 0, "blocked": 0, "s2_review": 0, "passed": 0,
            "records": [], "blocking_codes": ["PRESUBMIT_REVIEW_INPUT_MISSING"],
        }
    facts_all = json.loads(facts_path.read_text(encoding="utf-8"))
    for line in cands_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        case = rec["case"]
        cid = case["case_id"]
        rv = review_case(
            case_id=cid,
            question=case.get("question") or "",
            paraphrases=case.get("paraphrases"),
            facts=list(facts_all.get(cid) or []),
            gold_spans=list(case.get("gold_spans") or []),
        )
        records.append(rv.to_record())
    out = out_path or (run_dir / "presubmit_review.jsonl")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n") if records else "",
            encoding="utf-8",
        )
    blocked = [r for r in records if r["disposition"] == SEVERITY_BLOCK]
    s2 = [r for r in records if r["disposition"] == SEVERITY_S2_REVIEW]
    codes = sorted(
        {
            f"{r['case_id']}:{f['code']}"
            for r in blocked
            for f in r["findings"]
            if f["severity"] == SEVERITY_BLOCK
        }
    )
    return {
        "reviewed": len(records),
        "blocked": len(blocked),
        "s2_review": len(s2),
        "passed": len(records) - len(blocked) - len(s2),
        "records": records,
        "blocking_codes": codes,
    }


__all__ = [
    "SEVERITY_BLOCK",
    "SEVERITY_S2_REVIEW",
    "CaseReview",
    "CheckFinding",
    "clause_supported",
    "review_case",
    "review_run_dir",
]
