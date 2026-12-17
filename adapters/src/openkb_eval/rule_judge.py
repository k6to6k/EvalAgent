"""确定性规则裁判：faithfulness / answer correctness / answer relevancy。

**这不是 LLM 裁判，也不冒充 LLM 裁判。** 本模块用可复现的文本规则判分，
产出 ``Judgement(source="rule", rule_version=...)``，报告里会明确标注
``backend=rule``——与 ``backend=llm_judge`` 的指标不可混比。

**为什么要有规则裁判**：没有模型接入时，这三项指标只能永远 N/A。规则裁判
给出的是**下界估计**：它认不出同义改写，所以会低估覆盖度、高估"无支持"。
分数的含义是"在字面重叠口径下的表现"，不能当语义质量结论。

三条判据都是保守的：

* **忠实度**：答案的每个主张，能在上下文里找到**字面支撑**才算有据。
  找不到不直接判"幻觉"，而是记为"无字面支撑"——同义改写会被误判，
  所以这一项系统性偏严。
* **答案正确性**：按 gold 要点逐条判"答案是否覆盖"。覆盖判定用字符级
  重叠（要点中的实词在答案里出现），同义改写会漏判。
* **答案相关性**：答案与问题的实词重叠比例。空答与纯拒答记 0。

``rule_version`` 随判据改动而变；历史结果不能与新结果混比。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .metrics.answer_inputs import AnswerSample, answer_material
from .metrics.common import Judgement

__all__ = [
    "RuleJudge",
    "RULE_VERSION",
    "judge_answer_correctness",
    "judge_answer_relevancy",
    "judge_faithfulness",
]

#: 判据版本。改动任何一条规则都要升版本。
RULE_VERSION = "rule-judge-v1"

#: 中文停用词与虚词：不参与实词重叠判定
_STOPWORDS = frozenset(
    "的 了 和 与 及 或 是 在 有 对 为 被 把 从 到 也 都 就 而 但 并 等 这 那 其 之 "
    "一个 一种 一些 什么 哪些 哪个 如何 怎样 为什么 请问 可以 能够 需要 应该 "
    "年 月 日 中 上 下 内 外 前 后 时".split()
)

#: 断句：中英文标点都切
_SENT_SPLIT = re.compile(r"[。！？；!?;\n]+")
#: 实词提取：连续汉字或连续字母数字，长度 ≥ 2
_TOKEN = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z][A-Za-z0-9]{1,}")


def _tokens(text: str) -> list[str]:
    """取实词片段。

    **中文不做分词**：没有分词器时，``[汉字]{2,}`` 会把整句当成一个"词"
    （"颜金生是什么军衔"），后续按词匹配全废。这里改成**按停用词切开**，
    只保留不含停用词的连续汉字片段——粒度接近短语，比整句可靠，
    也不需要引入分词依赖。
    """
    out: list[str] = []
    # 先把停用词替换成分隔符，再按分隔/标点切段
    text = text or ""
    for word in sorted(_STOPWORDS, key=len, reverse=True):
        text = text.replace(word, "\u0000")
    for segment in re.split(r"[\u0000\s\W_]+", text):
        if len(segment) >= 2 and re.fullmatch(r"[\u4e00-\u9fa5]+|[A-Za-z0-9]+", segment):
            out.append(segment)
    return out


def _bigrams(text: str) -> set[str]:
    """字符二元组：中文短句的字面重叠度量，比整句匹配宽容一些。"""
    clean = re.sub(r"\s+", "", text or "")
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def _chars(text: str) -> set[str]:
    """汉字/字母数字的**单字集合**。

    繁简混用时（语料是繁体、答案是简体）二元组会对不上，但单字仍有重叠。
    这一层是最后兜底，阈值定得高（0.75），避免"沾几个字就算覆盖"。
    """
    return {ch for ch in (text or "") if re.match(r"[\u4e00-\u9fa5A-Za-z0-9]", ch)}


def _covered(needle: str, haystack: str, *, threshold: float = 0.6) -> bool:
    """``needle`` 是否被 ``haystack`` 覆盖：三层判据任一达标即算覆盖。

    **比对前先做繁简归一**：语料是繁体、答案是简体时，不归一会把
    "少将"与"少將軍銜"判成完全无关，忠实度被系统性低估。

    1. **实词**：切出的短语在 haystack 里出现，比例达标；
    2. **二元组**：字符相邻对的重叠比例达标；
    3. **单字**：改写幅度大时的兜底，阈值更高。

    三层都不达标才判"未覆盖"。这是**保守**设计：宁可判未覆盖（低估分数），
    不把沾边的算成覆盖（虚高分数）。
    """
    from .zh_normalize import normalize

    needle, haystack = normalize(needle), normalize(haystack)
    facts = _tokens(needle)
    if facts:
        hit = sum(1 for f in facts if f in haystack)
        if hit / len(facts) >= threshold:
            return True
    left, right = _bigrams(needle), _bigrams(haystack)
    if left and len(left & right) / len(left) >= threshold:
        return True
    needle_chars = _chars(needle)
    if needle_chars:
        return len(needle_chars & _chars(haystack)) / len(needle_chars) >= 0.75
    return False


def _relevancy_ratio(question: str, answer: str) -> float:
    """答案与问题的相关内容比例：取实词、二元组两条路径的最大值。

    中文没分词时实词路径可能整句失配，二元组能补上；两者取最大，
    避免任一层的缺陷直接压低相关性。比对前同样做繁简归一。
    """
    from .zh_normalize import normalize

    question, answer = normalize(question), normalize(answer)
    facts = _tokens(question)
    by_word = (sum(1 for w in facts if w in answer) / len(facts)) if facts else 0.0
    q_bigrams = _bigrams(question)
    by_gram = (len(q_bigrams & _bigrams(answer)) / len(q_bigrams)) if q_bigrams else 0.0
    return max(by_word, by_gram)


def locate_evidence(claim_text: str, context: str) -> tuple[int, int] | None:
    """在上下文里定位主张的最长可对齐片段，返回 ``(start, end)``。

    做法是从主张里取最长的实词短语，在上下文里找它；找到就用那一段的
    起止作为证据位置。找不到返回 ``None``——此时主张不能判 ``supported``，
    内核会要求人工复核。

    只做**字面定位**：同义改写定位不到是预期行为，这一层不猜。
    """
    if not claim_text or not context:
        return None
    from .zh_normalize import normalize

    # 先试原文精确匹配（最可靠）
    idx = context.find(claim_text)
    if idx >= 0:
        return idx, idx + len(claim_text)

    # 再试逐段：把主张按标点/停用词切开，从长到短找第一段能在上下文里定位的
    segments = sorted(_tokens(claim_text), key=len, reverse=True)
    for segment in segments:
        if len(segment) < 3:
            continue
        pos = context.find(segment)
        if pos >= 0:
            return pos, pos + len(segment)
        normalized = normalize(segment)
        pos = normalize(context).find(normalized)
        if pos >= 0:
            # 归一后位置可能偏移，端点必须落在**原始上下文**范围内（内核校验）
            return pos, min(len(context), pos + max(1, len(normalized)))
    return None


@dataclass
class RuleJudge:
    """规则裁判：一次构造，多次判定。

    ``rule_version`` 写进每个 ``Judgement``，报告据此判"可否与旧结果比较"。
    """

    rule_version: str = RULE_VERSION

    # ------------------------------------------------------------ 忠实度
    def faithfulness(self, sample: AnswerSample) -> dict[str, Judgement]:
        """逐主张判"有无字面支撑"。

        Returns:
            ``{claim_id: Judgement}``。判定标签：``supported`` / ``unsupported``。

        注意：证据位置**不放在 Judgement 里**（它是冻结对象），而由
        :func:`locate_evidence` 单独给出，由调用方写回 ``Claim.evidence_span``。
        内核要求 ``supported`` 的主张必须带落在上下文范围内的 span。
        """
        context = sample.context_snapshot or ""
        digest = answer_material(sample)
        out: dict[str, Judgement] = {}
        for claim in sample.claims:
            label = "supported" if locate_evidence(claim.text, context) else "unsupported"
            out[claim.claim_id] = Judgement(
                label=label,
                material_digest=digest,
                source="rule",
                rule_version=self.rule_version,
            )
        return out

    # ------------------------------------------------------------ 正确性
    def answer_correctness(self, sample: AnswerSample) -> dict[str, Judgement]:
        """逐 gold 要点判"是否被答案覆盖"。

        Returns:
            ``{fact: Judgement}``。标签必须用内核约定的
            ``covered`` / ``contradicted`` / ``untouched``——
            用 ``missing`` 会被判"标签无效"。
        """
        answer = sample.response.answer or ""
        digest = answer_material(sample)
        out: dict[str, Judgement] = {}
        for fact in sample.key_facts:
            label = "covered" if _covered(fact, answer) else "untouched"
            out[fact] = Judgement(
                label=label,
                material_digest=digest,
                source="rule",
                rule_version=self.rule_version,
            )
        return out

    def covers(self, fact: str, answer: str) -> bool:
        """单条判定：``fact`` 是否被 ``answer`` 覆盖。

        与 :meth:`answer_correctness` 用同一套字面判据（繁简归一 + 实词/
        二元组/单字三层），只是不构造 ``Judgement``。业务侧采"知识是否被
        采纳"时复用它，保证与 M2-02 的口径一致。
        """
        return _covered(fact, answer)

    # ------------------------------------------------------------ 相关性
    def answer_relevancy(self, sample: AnswerSample) -> Judgement:
        """判断答案是否切题：与问题的实词重叠达到阈值。

        标签必须用内核约定的 ``relevant`` / ``irrelevant``（不是 not_relevant），
        否则 ``use_judgement`` 会判"标签无效"。空答与纯拒答直接判 irrelevant。
        """
        answer = (sample.response.answer or "").strip()
        question = sample.question or ""
        digest = answer_material(sample)
        if not answer or sample.response.refusal:
            label = "irrelevant"
        else:
            ratio = _relevancy_ratio(question, answer)
            label = "relevant" if ratio >= 0.3 else "irrelevant"
        return Judgement(
            label=label,
            material_digest=digest,
            source="rule",
            rule_version=self.rule_version,
        )


# ---------------------------------------------------------------- 便捷函数

def judge_faithfulness(sample: AnswerSample, *, judge: RuleJudge | None = None) -> dict[str, Judgement]:
    return (judge or RuleJudge()).faithfulness(sample)


def judge_answer_correctness(sample: AnswerSample, *,
                             judge: RuleJudge | None = None) -> dict[str, Judgement]:
    return (judge or RuleJudge()).answer_correctness(sample)


def judge_answer_relevancy(sample: AnswerSample, *, judge: RuleJudge | None = None) -> Judgement:
    return (judge or RuleJudge()).answer_relevancy(sample)


def attach_judgements(sample: AnswerSample, *, judge: RuleJudge | None = None,
                      decompose_claims: bool = True) -> AnswerSample:
    """把规则裁判的判定挂回样本，供指标计算。

    主张（claims）缺省时按答案断句自动拆分——规则裁判只能判它看到的文本，
    没有主张就无法算忠实度。拆出来的主张会去重，并标 ``decomposition``
    判定，表示"拆分由规则完成"。

    **顺序很重要**：判定材料摘要绑定的是**最终形态**的样本。所以先拆主张
    构造出最终样本，再在它上面算判定——若先算摘要再改主张，摘要就对不上，
    ``use_judgement`` 会判"材料摘要不匹配"，整项变成 N/A。

    Returns:
        新的 ``AnswerSample``（frozen，用 ``dataclasses.replace`` 构造）。
    """
    import dataclasses

    from .metrics.answer_inputs import Claim

    judge = judge or RuleJudge()
    claims = sample.claims
    if not claims and decompose_claims:
        sentences = [s.strip() for s in _SENT_SPLIT.split(sample.response.answer or "")]
        seen: set[str] = set()
        built: list[Claim] = []
        for sentence in sentences:
            if len(sentence) < 8 or sentence in seen:
                continue
            seen.add(sentence)
            built.append(Claim(claim_id=f"c{len(built) + 1}", text=sentence))
        claims = tuple(built)

    # 关键顺序：``answer_material`` 把 ``evidence_span`` 也算进摘要，所以
    # 必须**先把 span 定下来**，再算所有判定的摘要；否则挂上 span 后摘要
    # 就变了，``use_judgement`` 会判"材料摘要不匹配"。
    context = sample.context_snapshot or ""
    located = []
    for claim in claims:
        span = claim.evidence_span
        if span is None:
            span = locate_evidence(claim.text, context)
        located.append(dataclasses.replace(claim, evidence_span=span))

    # 最终形态：含 claims（带 span），此后摘要不再变化
    # （``judgement`` 不在 answer_material 里，挂判定不影响摘要）
    base = dataclasses.replace(sample, claims=tuple(located))
    if base.claims:
        base = dataclasses.replace(
            base,
            decomposition_judgement=Judgement(
                label="complete",
                material_digest=answer_material(base),
                source="rule",
                rule_version=judge.rule_version,
            ),
        )

    # 判定：全部基于同一份最终摘要
    fact_judgements = judge.answer_correctness(base)
    relevancy = judge.answer_relevancy(base)
    claim_judgements = judge.faithfulness(base)

    # 纯拒答前置检查——内核要求 True/False，不能留 None。
    answer_text = (base.response.answer or "").strip()
    pure_refusal = bool(not answer_text or (base.response.refusal and not base.claims))

    # 挂回判定。没有 span 的主张不能声称有支撑：降级为 unsupported。
    attached = []
    for claim in base.claims:
        judgement = claim_judgements[claim.claim_id]
        if judgement.label == "supported" and claim.evidence_span is None:
            judgement = Judgement(
                label="unsupported",
                material_digest=judgement.material_digest,
                source="rule",
                rule_version=judge.rule_version,
            )
        attached.append(dataclasses.replace(claim, judgement=judgement))

    return dataclasses.replace(
        base,
        fact_judgements=fact_judgements,
        relevancy_judgement=relevancy,
        pure_refusal=pure_refusal,
        claims=tuple(attached),
    )
