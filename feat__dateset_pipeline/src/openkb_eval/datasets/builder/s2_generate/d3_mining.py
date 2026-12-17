"""QA-D3 离线找题与冻结前检查入口（需求 105341；零模型调用）。

修 105312-105338 三轮复核暴露的找题缺陷，落地五项能力：

1. 先找证据链再写题——BridgeChain 登记「A 能推出什么 / B 在哪句使用该
   结论 / B 自己是否已包含 A 的关键信息」；分类、等级、关键词相同只作
   初筛（mine_* 扫描器），链成立与否由登记四要素+检查器决定。
2. 单篇消融前移到冻结前——pre_freeze_checks 用两篇完整授权原文核对：
   任一篇+题面能答全（B 自足 / A 自足）→ 不进冻结清单；主体/地域/
   事件时点对不齐 → 不进冻结清单。
3. 按规则链去重——RuleChainRegistry 同链变体登记（variant_of），独立
   规则链只计一次；先看独立链够不够，再定每链几题。
4. 真实失败样本回放——105312 批的民航四题（B 文自足）、T6（适用依据
   不足）、T8（时点不相容）须在冻结前被拦；S3 已复核正例
   D3-0014/0015r2/0017r2 须保留。程序拦（hard）与人工判（manual）边界
   显式登记：manual 项无人工 keep 判定不得冻结（人工判定进冻结条件）。
5. 重扫授权语料——扫描器输出链候选（引用桥/定义桥/适用范围桥），经
   冻结前检查+人工判定后出题目规格与独立链计数；不足则登记缺口。

与 qad3.py 的关系：本模块是离线准备层（找链/检查/冻结规格），不改动
run_qad3_generation 执行入口；任务规格仍复用 105312 冻结件 task 结构。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

D3_MINING_PIPELINE_VERSION = "s2-qad3-mining/1.4.0-109562"

# ---------------------------------------------------------------------------
# 文档标题（严格版：修复 105341 探查发现的印发分支误匹配——正文引用被
# 当成标题，导致 A 侧定位污染。A 侧最终以「被引条文真实存在」硬校验兜底）
# ---------------------------------------------------------------------------

#: 后缀按长度降序排列；「法」带负向断言（法(?!实施)）——非贪婪在最短
#: 可行位置停止，「药品管理法实施条例」否则会被截成「药品管理法」（105413 修）。
_TITLE_SUFFIX = (
    "暂行规定|管理办法|实施方案|服务规则|实施细则|管理条例|"
    "规定|办法|规则|条例|法律|细则|目录|清单|指南|标准|决定|通知|公告|法(?!实施)"
)
_TITLE_RE = re.compile(rf"^#\s*(.{{2,60}}?(?:{_TITLE_SUFFIX}))")
# 「关于印发《X》的通知」类：印发/公布/修改动词紧邻《X》之前才提取
# （动词与书名号不相邻的正文引用——「依据《消防法》制定本规定」——不算）
_ISSUE_TITLE_RE = re.compile(r"(?:印发|公布|修改)《(.{4,45}?)》")
# 无效 A（决定/清单/公告等文件本体不承载被引条文语义）
_BAD_A_TITLE = re.compile(r"(关于修改|关于废止|关于调整|决定|清单|公告|批复|函复|答复|收费目录)")


def doc_main_title(text: str) -> str:
    """提取文档主标题（第一行 # 标题；印发类通知取《被印发名》）。

    印发提取条件收紧为「动词紧邻《X》」——105341 探查教训：动词与书名
    分离的正文引用（「依据《消防法》制定本规定」）曾被误当印发类标题，
    造成 A 侧定位污染（最终由被引条文存在性硬校验兜底）。
    """
    head = text.strip()[:400]
    first_line = head.splitlines()[0].strip()
    mi = _ISSUE_TITLE_RE.search(first_line)
    if mi:
        return mi.group(1)
    m = _TITLE_RE.search(head)
    return m.group(1).strip() if m else first_line


_REF_RE = re.compile(r"《([^《》]{4,45})》")
_ART_NUM_RE = re.compile(r"第[一二三四五六七八九十百零\d]{1,5}条")


def canonical_law_name(name: str) -> str:
    """法规名别名归一（105413 修）：NFKC 全半角、去空白、去「中华人民共和国」
    前缀、去「暂行/试行」中缀（其后紧跟尾缀词时）——《安全生产法》≡
    《中华人民共和国安全生产法》、《…管理暂行办法》≡《…管理办法》。
    """
    s = unicodedata.normalize("NFKC", name)
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"^中华人民共和国", "", s)
    s = re.sub(r"(暂行|试行)(?=(办法|规定|条例|细则|规则|标准|指引)$)", "", s)
    for suf in ("（暂行）", "(暂行)", "（试行）", "(试行)"):
        if s.endswith(suf) and len(s) > len(suf) + 2:
            s = s[: -len(suf)]
    return s
# 引用句紧随条文号（《X》第N条 / 第N条第M款）
_ART_AFTER_REF_RE = re.compile(r"《[^《》]{4,45}》\s*第[一二三四五六七八九十百零\d]{1,5}条")
# 立法依据语境（排除：仅声明制定依据，不在规则中消费 A 条文）
_LEGIS_BASIS_RE = re.compile(r"制定本(?:规定|办法|规则|目录|指南|条例|细则|标准|实施方案)")
# 处置语境（保留：转致/判定引用）
_DISPOSAL_RE = re.compile(r"(依照|依据|按照|根据|参照|违反|符合|适用|执行|会同|处理|处罚|追究|责令|没收|吊销|罚款|处分|问责|予以)")


def _article_text(text: str, art_num: str, max_len: int = 800) -> str | None:
    """提取 第N条 条文文本（条号到下一条号），找不到返回 None。

    下一条号搜索跳过条号后 30 字——条文正文内常引用其他条文号
    （「违反本法第三十五条…」），紧邻搜索会误截（105341 提取教训）。
    """
    i = text.find(art_num)
    if i < 0:
        return None
    nxt = _ART_NUM_RE.search(text, i + len(art_num) + 30)
    end = (nxt.start() if nxt else i + max_len)
    seg = text[i:min(end, i + max_len)]
    return seg.strip() if len(seg) >= 8 else None


# ---------------------------------------------------------------------------
# 证据链登记（105341 第 1 项：先写清链再写题）
# ---------------------------------------------------------------------------

#: 桥来源（扩大候选来源）
BRIDGE_SOURCES = ("explicit_reference", "term_definition", "scope_consequence")
BRIDGE_SOURCE_LABELS = {
    "explicit_reference": "跨文档明确条款引用（B 转致/判定引用 A 条文）",
    "term_definition": "术语定义桥（A 定义术语，B 在后果条款消费且不自含定义）",
    "scope_consequence": "适用范围×处理后果（A 界定适用情形，B 规定后果）",
}


@dataclass
class BridgeChain:
    """一条候选规则链的四要素登记。

    a_yields        —— A 能推出什么（hop1 结论）
    a_criterion     —— A 的判据锚句（逐字；hop1 证据定位）
    b_consume       —— B 在哪句使用该结论（逐字；hop2 证据定位）
    bridge_key      —— hop1→hop2 消费的结论键（等级值/定性词/条号引用）
    b_contains_a_key—— B 自己是否已包含 A 的关键信息（程序检测，人工可改判）
    """

    chain_id: str
    a_doc_id: str
    b_doc_id: str
    bridge_source: str
    a_yields: str
    a_criterion: str
    b_consume: str
    bridge_key: str
    b_contains_a_key: str = "no"  # no | yes | partial
    b_contains_evidence_span: str = ""  # 命中片段（yes/partial 时）
    variant_of: str = ""  # 同链变体登记（指向主链 chain_id）
    meta: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        basis = f"{self.a_doc_id}|{self.b_doc_id}|{self.a_criterion}|{self.b_consume}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 冻结前检查任务视图（与 105312 冻结件 task 结构对齐的只读子集）
# ---------------------------------------------------------------------------


def _task_view(task: dict[str, Any]) -> dict[str, Any]:
    """从 105312 task dict 抽检查所需字段（缺字段按空处理）。"""
    hop1 = task.get("hop1", {}) or {}
    hop2 = task.get("hop2", {}) or {}
    return {
        "task_id": task.get("task_id", "?"),
        "question": task.get("question", ""),
        "doc_a_id": task.get("doc_a_id", ""),
        "doc_b_id": task.get("doc_b_id", ""),
        "hop1": hop1,
        "hop2": hop2,
        "bridge_anchor": task.get("bridge_anchor", []) or [],
        "hop2_consumption": task.get("hop2_consumption", ""),
        "chain": task.get("chain", {}),  # 105341 起 task 附 BridgeChain 字段
    }


# ---------------------------------------------------------------------------
# P1 单篇自足检测（消融前移核心：民航四题 B 文自足应在此被拦）
# ---------------------------------------------------------------------------

#: 定性型 hop1 step_result 模式（「属…行为/情形/信息」）
_CLASSIFY_RE = re.compile(r"属.{0,20}?(行为|情形|信息|事件)")
#: 定义句模式（K，是指 / 所称 K）
_DEFN_TEMPLATE = re.compile(r"(是指|所称)")
_AMOUNT_RE = re.compile(r"\d+(?:\.\d+)?\s*[万百千元日%％]+|(?:一|二|三|五|十)[万千]?元以上|[一二三四五六七八九十百]+万元以下")
_CJK_BIGRAM_RE = re.compile(r"[一-鿿]{2}")


def _bigrams(text: str) -> set[str]:
    han = "".join(re.findall(r"[一-鿿]", text))
    return {han[i:i + 2] for i in range(len(han) - 1)}


def _key_fragments(span: str, frag_len: int = 12, step: int = 36) -> list[str]:
    """hop 证据的核心连续片段（用于单篇自足检测）。

    剔除《》书名号内文本——法规名是标题词而非规则内容，书名自引（公布令、
    转致句）会造成假重叠（105341 正例 0015 复核教训）。
    """
    body = re.sub(r"\s+", "", re.sub(r"《[^《》]*》", "", span))
    frags: list[str] = []
    for i in range(0, max(1, len(body) - frag_len + 1), step):
        f = body[i:i + frag_len]
        if len(f) == frag_len:
            frags.append(f)
    return frags or ([body] if body else [])


def _norm_ws(text: str) -> str:
    """空白归一化（与 qad3.normalize_text 同口径——逐字性按非空白字符序列）。"""
    return re.sub(r"\s+", "", text)


def check_b_self_sufficiency(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    """P1：B（hop2 文档）单篇+题面可答全的检测。hard 拦截。

    三条程序路径：
    (a) hop1 判据核心片段（≥12 连续字）在 B 全文出现——B 直接含 A 的关键信息；
    (b) 定性型桥键 K 在 B 有定义句、且题面事实与定义段 bigram 重叠 ≥3——
        B 可独立涵摄题面完成定性（民航四题根源）；
    (c) 引用型桥：B 引用句所在条款窗内已写明处置内容（幅度/数值）——
        A 条文被 B 重复（航班正常→机场条例第七十五条型）。
    """
    t = _task_view(task)
    issues: list[dict[str, str]] = []
    b_text = docs.get(t["doc_b_id"], "")
    if not b_text:
        return [{"gate": "P1", "level": "manual", "reason": "B 文档缺失，无法自足检测"}]
    b_norm = _norm_ws(b_text)
    hop1_ev = t["hop1"].get("evidence_span", "")
    # (a) A 判据片段在 B
    for frag in _key_fragments(hop1_ev):
        if frag in b_norm:
            issues.append({
                "gate": "P1", "level": "hard",
                "reason": f"B 全文已含 hop1 判据片段「{frag[:16]}…」——B 单篇可答 hop1",
            })
            break
    # (b) 定性型桥键定义涵摄
    step1 = t["hop1"].get("step_result", "")
    q = t["question"]
    if _CLASSIFY_RE.search(step1):
        for key in t["bridge_anchor"] or [step1[-8:]]:
            for dm in re.finditer(re.escape(key), b_text):
                window = b_text[max(0, dm.start() - 3):dm.start() + 12]
                if _DEFN_TEMPLATE.search(window):
                    defn = b_text[max(0, dm.start() - 4):dm.start() + 120]
                    if not defn.startswith(key):
                        defn = b_text[dm.start():dm.start() + 130]
                    overlap = _bigrams(q) & _bigrams(defn)
                    if len(overlap) >= 3:
                        issues.append({
                            "gate": "P1", "level": "hard",
                            "reason": (f"B 定义段「{defn[:48]}…」与题面事实重叠 "
                                       f"{len(overlap)} 个 bigram——B 可独立涵摄题面定性"
                                       f"（桥键「{key}」）"),
                        })
                    break
    # (c) 引用型桥：B 引用句条款窗内已写明处置幅度，**且 hop1 证据（A 条文）
    # 自身也含幅度**——A 条文内容被 B 重复（自足）。若 A 条文无幅度数值，
    # B 的幅度是唯一承载（幅度细化链，105439 N10 型）→ 不拦。
    chain = t["chain"]
    b_consume = chain.get("b_consume", "") if isinstance(chain, dict) else ""
    if b_consume and chain.get("bridge_source") == "explicit_reference":
        i = b_text.find(b_consume)
        if i >= 0:
            window = b_text[max(0, i - 120):i + len(b_consume) + 160]
            if (_AMOUNT_RE.search(window) and re.search(r"(依照|按照|依据|根据)《", window)
                    and _AMOUNT_RE.search(hop1_ev)):
                issues.append({
                    "gate": "P1", "level": "hard",
                    "reason": "B 引用条款窗内已写明处置幅度——A 条文内容被 B 重复（自足）",
                })
    return issues


def check_a_self_sufficiency(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    """P1b：A（hop1 文档）单篇+题面可答全——hop2 规则关键句在 A 全文出现。"""
    t = _task_view(task)
    a_text = docs.get(t["doc_a_id"], "")
    a_norm = _norm_ws(a_text)
    hop2_ev = t["hop2"].get("evidence_span", "")
    for frag in _key_fragments(hop2_ev):
        if frag and frag in a_norm:
            return [{"gate": "P1b", "level": "hard",
                     "reason": f"A 全文已含 hop2 规则片段「{frag[:16]}…」——A 单篇可答 hop2"}]
    return []


# ---------------------------------------------------------------------------
# P2 题面桥接泄露 / P3 证据逐字（105312 R2/R3 前移固化）
# ---------------------------------------------------------------------------

LEAK_WORDS = ("Ｂ级", "Ａ级", "B级", "A级", "AA级", "AAA级", "A级以下", "扰乱行为",
              "非法干扰", "每月报告", "立即报告", "免费退票", "不收取退票费")


def check_leakage(task: dict[str, Any]) -> list[dict[str, str]]:
    q = _task_view(task)["question"]
    hits = [w for w in LEAK_WORDS if w in q]
    if hits:
        return [{"gate": "P2", "level": "hard",
                 "reason": f"题面直接给出桥接结论/等级值：{hits}"}]
    return []


def check_verbatim(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    t = _task_view(task)
    issues = []
    for hop, doc_id, tag in ((t["hop1"], t["doc_a_id"], "hop1"), (t["hop2"], t["doc_b_id"], "hop2")):
        ev = hop.get("evidence_span", "")
        if ev:
            target = docs.get(doc_id, "")
            if ev not in target and _norm_ws(ev) not in _norm_ws(target):
                issues.append({"gate": "P3", "level": "hard",
                               "reason": f"{tag} 证据非逐字命中 {doc_id}"})
    return issues


# ---------------------------------------------------------------------------
# P4 对齐检查（主体/地域；版本与时点中的结构可判部分）
# ---------------------------------------------------------------------------

_CITY_RE = re.compile(
    r"(北京|上海|广州|深圳|中山|临洮|冷水江|杭州|南京|成都|重庆|天津|武汉|西安|"
    r"芜湖|苏州|厦门|青岛|大连|宁波|合肥|福州|郑州|长沙|南昌|贵阳|昆明|沈阳|"
    r"哈尔滨|长春|石家庄|太原|呼和浩特|南宁|海口|兰州|西宁|银川|乌鲁木齐|拉萨)"
)
_NATIONWIDE_RE = re.compile(r"中华人民共和国|国务院|全国")


def check_alignment(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    """P4：主体/地域/版本对齐。地域冲突程序判（hard）；主体差异转人工。"""
    t = _task_view(task)
    a_text = docs.get(t["doc_a_id"], "")
    b_text = docs.get(t["doc_b_id"], "")
    a_head, b_head = a_text[:300], b_text[:300]
    a_nation, b_nation = bool(_NATIONWIDE_RE.search(a_head)), bool(_NATIONWIDE_RE.search(b_head))
    a_city = set(_CITY_RE.findall(a_head))
    b_city = set(_CITY_RE.findall(b_head))
    issues = []
    if not a_nation and not b_nation and a_city and b_city and a_city != b_city:
        issues.append({"gate": "P4", "level": "hard",
                       "reason": f"地域不对齐：A={sorted(a_city)} vs B={sorted(b_city)}（无上位法关系）"})
    if (a_nation != b_nation) and (a_city or b_city):
        issues.append({"gate": "P4", "level": "manual",
                       "reason": "A/B 全国性与地方性不一致——适用范围对齐需人工判"
                                 "（下位细化引用合法，跨市套用不合法）"})
    return issues


# ---------------------------------------------------------------------------
# P5 边界适用依据充分性（T6 型：结论值恰为边界值且无含本级依据）
# ---------------------------------------------------------------------------

_BOUNDARY_RE = re.compile(r"([Ａ-Ｚａ-ｚA-Za-z]{1,4}级|[一-鿿]{1,4})\s*(以上|以下)")
_BASIS_RE = re.compile(r"(含|包括|不含|不包括|不包含).{0,8}(本级|本数|该级|该数)|"
                       r"(本级|本数).{0,6}(包括|包含)")


def check_boundary_basis(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    """P5：hop2 判定含「X以上/X以下」且 hop1 结论恰为边界值 X 时，要求 A/B
    内存在含本级/含本数解释条款；缺失→hard 拦（适用依据不足，不得臆断边界）。

    结论值≠边界值（如Ｂ级 vs「Ａ级以下」）时边界歧义不影响判定→放行。
    边界值比较用 NFKC 归一化（全角Ａ/半角 A 同值）。
    """
    t = _task_view(task)
    hop2_sq = t["hop2"].get("sub_question", "")
    step1 = t["hop1"].get("step_result", "")
    step1_nf = unicodedata.normalize("NFKC", step1)
    for m in _BOUNDARY_RE.finditer(hop2_sq + t["hop2"].get("evidence_span", "")):
        bound, direction = m.group(1), m.group(2)
        bound_nf = unicodedata.normalize("NFKC", bound)
        # hop1 结论是否恰为边界值（步结论含「为X」且 X 后非字母——Ｂ级≠Ａ级）
        if re.search(rf"为\s*{re.escape(bound_nf)}([^A-Za-z]|$)", step1_nf):
            combined = docs.get(t["doc_a_id"], "") + "\n" + docs.get(t["doc_b_id"], "")
            if not _BASIS_RE.search(combined):
                return [{"gate": "P5", "level": "hard",
                         "reason": (f"hop1 结论「{bound}」恰为 hop2「{bound}{direction}」边界值，"
                                    "A/B 全文无含本级/含本数依据——适用依据不足")}]
    return []


# ---------------------------------------------------------------------------
# P6 事件时点相容（T8 型：hop1 到达口径 vs hop2 出发端规则）
# ---------------------------------------------------------------------------

_DEPART_WORDS = ("始发站", "始发", "出港", "起飞前", "出行前", "开车前", "乘机前")
_ARRIVE_WORDS = ("到港", "挡轮挡", "落地", "到达", "抵达", "航后", "到站")


def check_temporal_compatibility(task: dict[str, Any], docs: dict[str, str]) -> list[dict[str, str]]:
    """P6：hop1 判据为到达/事后口径而 hop2 规则为出发端/事前义务→hard 拦。

    时点词分居两跳且无连接依据即不相容（到港延误事实无法回溯触发始发
    站事前义务）；同侧词不触发。
    """
    t = _task_view(task)
    hop1_text = t["hop1"].get("evidence_span", "") + t["hop1"].get("sub_question", "")
    hop2_text = t["hop2"].get("evidence_span", "") + t["hop2"].get("sub_question", "")
    arrive = [w for w in _ARRIVE_WORDS if w in hop1_text]
    depart = [w for w in _DEPART_WORDS if w in hop2_text]
    if arrive and depart:
        return [{"gate": "P6", "level": "hard",
                 "reason": f"事件时点不相容：hop1 到达口径{arrive} vs hop2 出发端规则{depart}"
                           "——同一事件无法同时满足两时点"}]
    return []


# ---------------------------------------------------------------------------
# 冻结前检查总门（程序拦 vs 人工判边界显式化；人工判定进冻结条件）
# ---------------------------------------------------------------------------


def pre_freeze_checks(task: dict[str, Any], docs: dict[str, str]) -> dict[str, Any]:
    """全部程序门跑一遍。verdict：reject=程序拦；manual=存疑转人工；pass=程序全过。

    注意 pass ≠ 可冻结：还须 manual_review.verdict ∈ {keep, narrowed}（人工
    判定结果进入冻结条件——见 freeze_specs）。
    """
    issues: list[dict[str, str]] = []
    issues += check_b_self_sufficiency(task, docs)
    issues += check_a_self_sufficiency(task, docs)
    issues += check_leakage(task)
    issues += check_verbatim(task, docs)
    issues += check_alignment(task, docs)
    issues += check_boundary_basis(task, docs)
    issues += check_temporal_compatibility(task, docs)
    hard = [i for i in issues if i["level"] == "hard"]
    soft = [i for i in issues if i["level"] == "manual"]
    verdict = "reject" if hard else ("manual" if soft else "pass")
    return {"task_id": _task_view(task)["task_id"], "verdict": verdict,
            "hard": hard, "soft": soft,
            "gates": {"P1": "B 自足（片段/定义涵摄/引用条款重复）",
                      "P1b": "A 自足", "P2": "题面泄露", "P3": "证据逐字",
                      "P4": "主体/地域对齐", "P5": "边界适用依据", "P6": "事件时点相容"}}


# ---------------------------------------------------------------------------
# 规则链去重（105341 第 3 项：同链变体登记、独立链只计一次）
# ---------------------------------------------------------------------------


class RuleChainRegistry:
    """规则链注册表：chain 主链唯一，变体（同链换行为/数值/档位/场景）登记。"""

    def __init__(self) -> None:
        self._chains: dict[str, dict[str, Any]] = {}
        self._variants: dict[str, list[str]] = defaultdict(list)

    def register(self, chain: BridgeChain, variant_note: str = "") -> str:
        role = "chain"
        if chain.variant_of:
            main = chain.variant_of
            if main not in self._chains:
                raise KeyError(f"变体主链未注册: {main}")
            self._variants[main].append(f"{chain.chain_id}:{variant_note or chain.bridge_key}")
            role = "variant"
        else:
            if chain.chain_id in self._chains:
                raise ValueError(f"chain_id 重复注册: {chain.chain_id}")
            self._chains[chain.chain_id] = {
                "a_doc": chain.a_doc_id, "b_doc": chain.b_doc_id,
                "source": chain.bridge_source, "a_yields": chain.a_yields,
                "b_consume": chain.b_consume[:60], "bridge_key": chain.bridge_key,
                "b_contains_a_key": chain.b_contains_a_key,
            }
        return role

    def independent_chain_count(self) -> int:
        return len(self._chains)

    def report(self) -> dict[str, Any]:
        return {"independent_chains": len(self._chains),
                "chains": dict(self._chains),
                "variants": {k: v for k, v in self._variants.items()}}


# ---------------------------------------------------------------------------
# 冻结条件（程序 pass + 人工 keep/narrow 才进清单）
# ---------------------------------------------------------------------------

MANUAL_VERDICTS = ("keep", "narrow", "reject", "pending")
#: 允许人工复核翻案的检查门（片段/涵摄检测存在通用短语假阳性）；P2/P3/P5/P6
#: 为硬事实检查（逐字/泄露/边界依据/时点）不可翻案。
OVERRIDABLE_GATES = ("P1", "P1b")


def _apply_program_review(checks: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """人工复核 P1/P1b 假阳性翻案：task["program_review"] = [
    {"gate": "P1", "match": "片段前缀", "verdict": "false-positive", "note": str}]
    ——命中项从 hard 移除并登记（可审计）；非 OVERRIDABLE_GATES 拒绝。"""
    reviews = task.get("program_review") or []
    if not reviews:
        return checks
    kept_hard, overridden = [], []
    for issue in checks["hard"]:
        if issue["gate"] not in OVERRIDABLE_GATES:
            kept_hard.append(issue)
            continue
        hit = next((r for r in reviews if r.get("gate") == issue["gate"]
                    and issue["reason"].find(r.get("match", "\x00")) >= 0), None)
        if hit and hit.get("verdict") == "false-positive":
            overridden.append({**issue, "review_note": hit.get("note", "")})
        else:
            kept_hard.append(issue)
    verdict = "reject" if kept_hard else ("manual" if checks["soft"] else "pass")
    return {**checks, "hard": kept_hard, "verdict": verdict,
            "program_overrides": overridden}


def freeze_specs(tasks: list[dict[str, Any]], docs: dict[str, str],
                 registry: RuleChainRegistry) -> dict[str, Any]:
    """按「程序检查 + 人工判定」双门过滤任务，产出可冻结规格与淘汰登记。

    人工判定字段：task["manual_review"] = {"verdict": keep|narrow|reject|pending,
    "reason": str}。pending（边界待审）不进冻结清单——105338 T6 口径固化。
    P1/P1b 假阳性可经 task["program_review"] 逐条复核翻案（带 note 登记）。
    """
    frozen: list[dict[str, Any]] = []
    eliminated: list[dict[str, Any]] = []
    for task in tasks:
        checks = _apply_program_review(pre_freeze_checks(task, docs), task)
        review = task.get("manual_review", {}) or {}
        verdict = review.get("verdict", "")
        if verdict and verdict not in MANUAL_VERDICTS:
            raise ValueError(f"{task.get('task_id')}: 非法人工判定 {verdict}")
        if checks["verdict"] == "reject":
            eliminated.append({"task_id": checks["task_id"], "stage": "program",
                               "reasons": [i["reason"] for i in checks["hard"]]})
        elif verdict == "reject":
            eliminated.append({"task_id": checks["task_id"], "stage": "manual",
                               "reasons": [review.get("reason", "人工判定退回")]})
        elif verdict == "pending":
            eliminated.append({"task_id": checks["task_id"], "stage": "manual-pending",
                               "reasons": [review.get("reason", "边界待审")]})
        elif checks["verdict"] == "manual" and verdict not in ("keep", "narrow"):
            eliminated.append({"task_id": checks["task_id"], "stage": "manual-required",
                               "reasons": [i["reason"] for i in checks["soft"]]
                                          + ["程序存疑项无人工判定，不得冻结"]})
        elif verdict in ("keep", "narrow"):
            frozen.append({"task_id": checks["task_id"],
                           "narrowed": verdict == "narrow",
                           "narrow_note": review.get("reason", ""),
                           "program_verdict": checks["verdict"],
                           "program_overrides": checks.get("program_overrides", [])})
        else:
            eliminated.append({"task_id": checks["task_id"], "stage": "manual-required",
                               "reasons": ["程序 pass 但无人工判定（人工判定是冻结必要条件）"]})
    return {"frozen": frozen, "eliminated": eliminated,
            "independent_chains": registry.independent_chain_count(),
            "chain_report": registry.report()}


# ---------------------------------------------------------------------------
# 扫描器（扩大候选来源初筛；链成立与否由检查器+人工判定决定）
# ---------------------------------------------------------------------------


def mine_explicit_reference_chains(docs: dict[str, str],
                                    min_a_len: int = 3000) -> list[BridgeChain]:
    """来源 1：跨文档明确条款引用——B 在处置语境引用《A》条文号。

    A 定位 = 主标题匹配（105413 起：精确命中优先，别名归一
    canonical_law_name 兜底——《安全生产法》可命中《中华人民共和国安全
    生产法》正文）+ 被引条文真实存在于 A 文本（防标题误匹配的最终防线）。
    立法依据引用（「根据《X》制定本规定」）不产出链——不在规则中消费 A。
    """
    titles = {did: doc_main_title(t) for did, t in docs.items()}
    title_to_did: dict[str, list[str]] = defaultdict(list)
    canon_to_did: dict[str, list[str]] = defaultdict(list)
    for did, ti in titles.items():
        title_to_did[ti].append(did)
        canon_to_did[canonical_law_name(ti)].append(did)
    chains: list[BridgeChain] = []
    seen: set[str] = set()
    for b_id, b_text in docs.items():
        for m in _REF_RE.finditer(b_text):
            name = m.group(1)
            ctx = b_text[max(0, m.start() - 100):m.end() + 120]
            if _LEGIS_BASIS_RE.search(ctx):
                continue
            art_m = re.search(re.escape(m.group(0)) + r"\s*(第[一二三四五六七八九十百零\d]{1,5}条)",
                              b_text[m.start():m.start() + 60])
            has_disposal = bool(_DISPOSAL_RE.search(ctx))
            if not (art_m or has_disposal):
                continue
            a_ids = title_to_did.get(name) or canon_to_did.get(canonical_law_name(name), [])
            for a_id in a_ids:
                if a_id == b_id or len(docs[a_id]) < min_a_len or _BAD_A_TITLE.search(titles[a_id]):
                    continue
                art_num = art_m.group(1) if art_m else ""
                a_art = _article_text(docs[a_id], art_num) if art_num else None
                # A 侧硬校验：被引条文必须真实存在（条文号在 A 内）
                if art_num and a_art is None:
                    continue
                cid = f"REF|{a_id[-8:]}|{b_id[-8:]}|{art_num or 'gen'}"
                if cid in seen:
                    continue
                seen.add(cid)
                b_consume = b_text[max(0, m.start() - 60):m.end() + (100 if art_num else 60)]
                b_contains = "no"
                hit_span = ""
                if a_art:
                    for frag in _key_fragments(a_art, 12, 48):
                        if frag in b_text:
                            b_contains, hit_span = "yes", frag
                            break
                chains.append(BridgeChain(
                    chain_id=cid, a_doc_id=a_id, b_doc_id=b_id,
                    bridge_source="explicit_reference",
                    a_yields=(f"{art_num} 条文内容" if a_art else "《" + name + "》被引规则"),
                    a_criterion=(a_art or "")[:400],
                    b_consume=b_consume.strip()[:400],
                    bridge_key=f"《{name[:20]}》{art_num}".strip(),
                    b_contains_a_key=b_contains, b_contains_evidence_span=hit_span,
                    meta={"ref_name": name, "art_num": art_num,
                          "a_title": titles[a_id], "b_title": titles[b_id]},
                ))
    return chains


_DEF_TERM_RE = re.compile(
    r"(?:本办法|本条例|本规定|本规则|本法)?(?:所称)?「?(?P<term>[一-鿿A-Za-z]{2,12})」?"
    r"[，,]\s*(?:是指|指)")


def mine_term_definition_chains(docs: dict[str, str],
                                min_term_len: int = 3) -> list[BridgeChain]:
    """来源 2：术语定义桥——A 有「X，是指」定义、B 在后果条款消费 X 且 B 无该定义。"""
    definers: dict[str, list[tuple[str, str]]] = defaultdict(list)  # term -> [(a_id, defn)]
    for did, t in docs.items():
        for m in _DEF_TERM_RE.finditer(t):
            term = m.group("term")
            if len(term) < min_term_len:
                continue
            defn = t[m.start():m.start() + 100].strip()
            definers[term].append((did, defn))
    chains: list[BridgeChain] = []
    for term, defs in definers.items():
        if len(defs) != 1:  # 多文档同定义→非独占桥；0 不会出现
            continue
        a_id, defn = defs[0]
        for b_id, b_text in docs.items():
            if b_id == a_id or len(b_text) < 2000:
                continue
            # B 消费该术语于后果条款（B 无定义句）
            if f"{term}，是指" in b_text or f"所称{term}" in b_text:
                continue
            for cm in re.finditer(re.escape(term), b_text):
                window = b_text[max(0, cm.start() - 80):cm.start() + 100]
                if re.search(r"(责令|处罚|罚款|吊销|没收|不得|应当|可以|禁止|由.{2,12}部门)", window):
                    # 109545：消费有效性门——B 侧字符串命中+后果关键词不再
                    # 自动视为桥（KEY_HYGIENE/ENUM_MENTION/SELF_SCOPED_APPLY/
                    # HOMONYM_COMPOUND 四类弱关联形态拒收，详见
                    # bridge_consumption_verdict 注释与 109514 拒答归因）。
                    _v = bridge_consumption_verdict(term, defn, window.strip()[:300])
                    if not _v["passed"]:
                        continue
                    chains.append(BridgeChain(
                        chain_id=f"DEF|{a_id[-8:]}|{b_id[-8:]}|{term}",
                        a_doc_id=a_id, b_doc_id=b_id, bridge_source="term_definition",
                        a_yields=f"「{term}」的定义（{defn[:40]}…）",
                        a_criterion=defn, b_consume=window.strip()[:300],
                        bridge_key=term, b_contains_a_key="no",
                        meta={"term": term},
                    ))
                    break
    return chains


def scan_corpus(docs: dict[str, str]) -> dict[str, Any]:
    """重扫入口：产出候选链 + 预检汇总（供逐链人工判定登记）。"""
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    # scope_consequence 来源：关键词初筛太宽（105333 教训——字面相似非桥），
    # 不做自动链产出，仅在缺口分析中登记「需人工供给适用范围对」
    return {
        "version": D3_MINING_PIPELINE_VERSION,
        "docs": len(docs),
        "ref_chains": ref_chains,
        "def_chains": def_chains,
        "ref_b_self_sufficient": [c.chain_id for c in ref_chains if c.b_contains_a_key == "yes"],
        "ref_bridge_candidates": [c.chain_id for c in ref_chains if c.b_contains_a_key == "no"],
    }


#: 109545：桥键卫生——行政公文体万能短语（出现在几乎全部法规中，零领域信息）
_BRIDGE_BOILERPLATE_KEYS = {
    "在中华人民共和国境内", "法规和国家有关规定", "国家有关规定",
    "有关法律、行政法规", "法律法规", "有关规定", "国务院有关部门",
    "依法", "本法", "本办法", "本规定", "本条例",
}
#: 桥键左邻功能字（介词/连词/代词等——不构成术语复合）
_BRIDGE_FUNC_LEFT = set("的在和对或由向从将把被该其各所按照适用有关其他及其")
#: 同形复合词形成词——左延伸以这些词结尾且不在定义侧=疑似另一术语
_BRIDGE_COMPOUND_FORMERS = (
    "报告", "委托", "证书", "许可", "合同", "评估", "资质", "检验", "鉴定",
    "备案", "机构", "资产", "耗材", "技术", "项目",
)
_BRIDGE_KEY_MALFORMED_RE = re.compile(r"^[的之或在并和与]|[，。；：、]|^.{0,1}$")


def bridge_consumption_verdict(bridge_key: str, a_criterion: str,
                               b_consume: str) -> dict[str, Any]:
    """109545：术语定义桥「消费有效性」确定性判定门（零模型调用）。

    背景：109514 执行中 125/220 条 term_definition 链被模型以「两文档领域
    无关」拒答。逐跳复核确认四类弱关联形态（T104/T098/T005/T212 为确认
    反例；T190/T124/T161/T219 为确认正例）：
    - KEY_HYGIENE：桥键残缺（左粘「的/之」等、含句读、过短）或属公文体
      万能短语——字符串命中不携带领域信息（T098「的生产经营单位」；
      「在中华人民共和国境内」「法规和国家有关规定」各致 26/24 条拒答）；
    - ENUM_MENTION：键仅以枚举成员身份出现在 B 后果条款（两侧顿号/逗号
      夹持，或「有关…和…人员/单位/部门」并列）——B 提及而非消费定义
      （T212/T217「煤气、氧气、氢气、天然气、水管」；T193「有关单位
      负责人和相关责任人员」）；
    - SELF_SCOPED_APPLY：B 以「适用本规定/本办法…<键>」自指适用——B 调
      用自身制度概念，不消费 A 侧定义（T104「应当适用本规定从重处理」）；
    - HOMONYM_COMPOUND：键在 B 中的每次出现都被更长的复合词包含（左延伸
      以报告/委托/评估等成形词收尾且该词不在定义侧）——同名异实
      （T005 A 定义「使用人」=高层建筑使用人，B 用「资产评估报告使用人」）。

    返回 {"passed": bool, "reasons": [失败码…]}；通过=两侧文本形态支持
    「hop1 定义可作 hop2 输入」。本门为保守过滤器：只拦确认弱关联形态，
    领域是否真正同域留给模型与 S3（正例 T161/T219 同样低词面重叠仍通过）。
    """
    reasons: list[str] = []
    key = bridge_key or ""
    if _BRIDGE_KEY_MALFORMED_RE.search(key) or key in _BRIDGE_BOILERPLATE_KEYS:
        reasons.append("KEY_HYGIENE")
    if key and key in b_consume:
        # ENUM_MENTION：顿号/逗号/连词夹持（109562 v2：右分隔扩展或/或者/和/与；
        # 「和其他/有关…键」前置并列同型）
        esc = re.escape(key)
        if re.search(r"[、，]" + esc + r"[、，等]|" + esc + r"(或者|和|与)", b_consume) \
                or re.search(r"(和|及|或)(其他|有关)[^，。；]{0,10}$",
                             b_consume.split(esc)[0][-14:] if esc in b_consume else ""):
            reasons.append("ENUM_MENTION")
        else:
            for m in re.finditer(esc, b_consume):
                tail = b_consume[m.end():m.end() + 12]
                mm = re.match(r"(和|或)[^，。；]{1,10}?(人员|单位|部门)", tail)
                head = b_consume[max(0, m.start() - 6):m.start()]
                if mm and re.search(r"(有关|其他)$", head):
                    reasons.append("ENUM_MENTION")
                    break
        # SELF_SCOPED_APPLY：键前 16 字符内出现「适用本规定/办法/条例/规则」
        for m in re.finditer(esc, b_consume):
            head = b_consume[max(0, m.start() - 16):m.start()]
            if re.search(r"适用本(规定|办法|条例|规则)", head):
                reasons.append("SELF_SCOPED_APPLY")
                break
        # HOMONYM_COMPOUND：所有出现均被同形复合词包含
        tainted_all = True
        seen = False
        for m in re.finditer(esc, b_consume):
            seen = True
            left4 = b_consume[max(0, m.start() - 4):m.start()]
            left4 = re.sub(r"第[0-9一二三四五六七八九十百]+条$", "", left4)
            left4 = "".join(c for c in left4
                            if c not in _BRIDGE_FUNC_LEFT and not c.isdigit()
                            and c not in ".,、，;；:：()（）")
            if not left4:
                tainted_all = False  # 无实质左延伸——出现即本体
                continue
            if left4.endswith(_BRIDGE_COMPOUND_FORMERS) \
                    and left4[-2:] not in a_criterion:
                continue  # 该出现被同形复合词污染
            tainted_all = False
        if seen and tainted_all:
            reasons.append("HOMONYM_COMPOUND")
        # 109562 v2 新增形态：
        # - TITLE_CITE：键仅出现于《…》书名号引用内（引用文件名非消费定义）；
        # - CRIME_NAME：键后紧跟「罪」构成罪名（如「重大责任事故罪」）；
        # - ROLE_LIST：键处于程序/罚则套话的多角色列举（≥2 个角色词以顿号/
        #   连词并列，或「经/由/对…键同意/批准」审批句式）——列举提及非消费。
        if re.search(r"《[^》]{0,30}" + esc + r"[^》]{0,30}》", b_consume):
            reasons.append("TITLE_CITE")
        if re.search(esc + r"罪", b_consume) and not re.search(
                esc + r"罪[^，。；]{0,4}的", a_criterion):
            reasons.append("CRIME_NAME")
        role_tokens = ("负责人", "责任人", "主管人员", "责任人员", "管理人",
                       "直接责任", "工作人员")
        for m in re.finditer(esc, b_consume):
            win = b_consume[max(0, m.start() - 24):m.end() + 24]
            n_roles = sum(1 for r in set(role_tokens) if r in win)
            joined = bool(re.search(r"[、，]|或者|和|与", win))
            if n_roles >= 2 and joined:
                reasons.append("ROLE_LIST")
                break
            if re.search(r"(经|由|对)[^。]{0,14}$", win[:m.start() - max(0, m.start() - 24)]) \
                    and re.match(r"(同意|批准)", b_consume[m.end():m.end() + 2]):
                reasons.append("ROLE_LIST")
                break
    return {"passed": not reasons, "reasons": reasons}
