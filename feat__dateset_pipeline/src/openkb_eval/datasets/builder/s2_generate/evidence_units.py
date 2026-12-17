"""证据单元索引与程序回填（需求 93668 创建；93742 重写来源定位，模板 0.2.0）。

93742 根因修复（C1 紧凑小试暴露）：旧实现先 assemble_overlap_dedup 拼接正文再切分，
非连续 chunk 子集（c52|c71、c1|c13）与跨 chunk 聚合会产生"拼接形态"单元文本，
与 generate 校验用的 doc_texts（chunk 原样拼接）形态不一致 → FACTS_VALIDATION_FAILED。

v2 来源定位规则（用户 93742 六点）：
- **逐 chunk 切分**：单元永远不跨 chunk（每单元 ⊆ 单个 chunk.text，可独立定位：
  chunk_id + chunk 内 char 区间 + 原文 token 坐标）；跨真实连续边界的证据由模型
  引用多个单元表达（evidence 数组本就多段）——不制造连续拼接 span；
- **真实重叠相邻**：仅当元数据声称重叠（prev.token_end > cur.token_start）且
  **逐 token 核对一致**（prev 尾部 token == cur 头部 token）时，cur 头部重叠区内
  的完整单元跳过（已归属 prev chunk），避免重叠区重复出单元；核对不一致 →
  ValueError（调用前预检拒绝输入，不花模型额度后才发现）；
- **无重叠相邻 / 子集缺口**（c52→c71、c1→c13 等 token 区间断开）：强制断点，
  逐 chunk 独立切分，绝不跨缺口聚合成同一证据单元；
- **同源校验**：构造期逐单元断言 text == chunk.text 切片且 text in doc_texts
  （与 generate/_process_one 的 facts 校验同一文本源）；
- **限制性上下文标识**：render_units_block_short 支持 restriction_chunks——限制
  条款单元（如免责/事先授权章节）渲染到独立 [RESTRICTIONS] 段，标注"可用于
  条件限定与证据引用，题面须围绕主题单元"；带入上下文 ≠ 允许偏离任务主题。

单元形态不变：句按 。！？；边界切分；表格行不拆散（标题/表头/数据行聚组）；
Markdown ``**`` 等标记原样保留；负例拒绝（未知 ID/跨文档/空要点）口径不变。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from openkb_eval.datasets.builder.s2_generate.input_adapter import SeedContext
from openkb_eval.datasets.builder.s2_generate.s1_contract import S1ChunkRecord

EVIDENCE_UNIT_TEMPLATE_ID = "qa_d1_evidence_units"
#: 96283：0.2.1→0.2.2——①任务目标指令区（knowledge_point/angle/范围限制渲染进
#: 提示，修复"任务目标只入账本不进 prompt"的传递链缺陷）；②目标单元标记
#: （target_unit_ids：出题目标/同块参考分段，同 chunk 多对象不再默认全部可出题）。
#: 历史 run 的 0.2.1 记录不回写。
#: 97190：0.2.2→0.2.3——输出协议契约统一：answer_points.point 允许正确概括
#: （须受引用证据支持），不再要求"所引单元原文连续子串"；原文 span 一律由
#: 程序按 unit_id 准确回填。协议文本单一来源 ANSWER_POINT_PROTOCOL。
#: 历史 run 的 0.2.2 记录不回写。
#: 0.2.5：提示词允许完整对比原句作为单条要点；证据单元映射协议不变。
#: 0.2.6：细化必要事实、列表引导语和指代作用域的出题约束。
EVIDENCE_UNIT_TEMPLATE_VERSION = "0.2.6"

#: 97190-①：answer_points 输出协议唯一权威定义（两个渲染入口共用，禁止再各自
#: 内联）——要点允许正确概括、须受所引单元证据支持；原文 span 由程序回填，
#: 不以"point 是否为 span 子串"冒充语义支持（语义支持判定属 S3/NLI 独立验证层）。
#: 99026-④：最小补正——①仅覆盖题面所问范围（不添加题面未问的要点）；②每条
#: 要点的主体/条件/例外须逐字对应证据原文——不得从处罚主体推断义务主体、
#: 不得在证据未明确写出『无例外』时补写否定结论；③evidence_unit_ids 须引用
#: 完整支持该要点全部行为+条件+主体的单元（行为不在所引证据=不完整支持）。
ANSWER_POINT_PROTOCOL = (
    '{"point": 答案要点文字——允许正确概括，须受所引单元证据支持'
    "（原文 span 由程序按 unit_id 准确回填）；仅覆盖题面实际所问范围"
    "（题面问什么答什么——不加题面未问的要点）；每条要点的主体/条件/例外"
    "须逐字对应证据原文（不推论、不补『无例外/均/一律』等否定结论）, "
    '"unit_id": 支持该要点全部行为+条件+主体的单元}'
)

_TABLE_LINE = re.compile(r"^\s*\|")
_TOKEN = re.compile(r"\S+")


@dataclass
class EvidenceUnit:
    unit_id: str
    doc_id: str
    text: str  # 原文逐字（含 ** 标记/换行）；恒为所属 chunk.text 的连续切片
    chunk_id: str
    token_start: int  # 原文（跨 chunk）whitespace token 坐标
    token_end: int
    char_start: int  # 在所属 chunk.text 内的区间（chunk 级坐标，93742 起）
    char_end: int
    is_table: bool = False
    # 94865-③/94871-②：表格单元配套引用——缺表头/单位/行名时指向经证明的
    # 前置表头单元（真实原文单元；不无来源补文本）。companion_evidence 登记
    # 成立依据（columns_match / adjacency_chain / continuation_marker）。
    companion_unit_ids: list[str] = field(default_factory=list)
    companion_evidence: list[str] = field(default_factory=list)


@dataclass
class EvidenceUnitIndex:
    doc_id: str
    source_text: str  # 与 SeedContext.doc_texts 同源（chunk 原样拼接，含窗口重叠）
    units: list[EvidenceUnit] = field(default_factory=list)

    def by_id(self, unit_id: str) -> EvidenceUnit | None:
        return next((u for u in self.units if u.unit_id == unit_id), None)


def _doc_prefix(doc_id: str) -> str:
    return doc_id.split("-", 1)[-1][:8] if "-" in doc_id else doc_id[:8]


def _split_units_in_chunk(text: str) -> list[tuple[int, int, str, bool]]:
    """单个 chunk 文本内切分：句/表行组（与 93668 规则一致），返回
    (char_start, char_end, text, is_table)，坐标相对该 chunk.text。"""
    lines = text.split("\n")
    line_offsets: list[int] = []
    pos = 0
    for ln in lines:
        line_offsets.append(pos)
        pos += len(ln) + 1
    out: list[tuple[int, int, str, bool]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _TABLE_LINE.match(line):
            start = i
            j = i
            while j < len(lines) and _TABLE_LINE.match(lines[j]):
                j += 1
            # 回溯纳入紧邻的表头/标题行（最多 3 行，含空行间隔 1 行）
            head = start
            steps = 0
            k = start - 1
            while k >= 0 and steps < 3:
                prev = lines[k]
                if prev.strip() and not _TABLE_LINE.match(prev):
                    head = k
                    steps += 1
                    k -= 1
                elif not prev.strip() and steps == 0:
                    k -= 1
                    continue
                else:
                    break
            out.append(
                (
                    line_offsets[head],
                    line_offsets[j - 1] + len(lines[j - 1]),
                    "\n".join(lines[head:j]),
                    True,
                )
            )
            i = j
            continue
        if line.strip():
            base = line_offsets[i]
            for m in re.finditer(r"[^。！？；]+[。！？；]?", line):
                sent = m.group(0)
                if sent.strip():
                    out.append((base + m.start(), base + m.end(), sent, False))
        i += 1
    return out


def _verified_overlap_tokens(
    prev_text: str, cur_text: str, claimed: int, prev_cid: str, cur_cid: str
) -> int:
    """邻接证明：元数据声称的重叠 token 数经逐 token 核对一致才放行。

    claimed ≤ 0（无重叠相邻/缺口）→ 返回 0（断点，不拼接）；
    声称重叠但 token 核对不一致 / 超出窗口 token 数 → ValueError（预检拒绝输入，
    不猜测、不静默拼接）。核对口径：全文 whitespace 切分（与 token_len 校验一致）。
    """
    if claimed <= 0:
        return 0
    prev_toks = prev_text.split()
    cur_toks = cur_text.split()
    if claimed > len(prev_toks) or claimed > len(cur_toks):
        raise ValueError(
            f"{cur_cid} 声称与 {prev_cid} 重叠 {claimed} tokens，超出窗口 token 数"
            f"（prev={len(prev_toks)}，cur={len(cur_toks)}）——元数据矛盾，拒绝输入"
        )
    if prev_toks[-claimed:] != cur_toks[:claimed]:
        raise ValueError(
            f"{cur_cid} 与 {prev_cid} 重叠核对不一致：声称重叠 {claimed} tokens，"
            "但 prev 尾部与 cur 头部逐 token 不相等——拒绝输入（不猜测拼接）"
        )
    return claimed


def _overlap_char_end(text: str, ov_tokens: int) -> int:
    """cur.text 内前 ov_tokens 个 token 的结束字符位置（重叠区终点）。"""
    if ov_tokens <= 0:
        return 0
    for n, m in enumerate(_TOKEN.finditer(text), start=1):
        if n == ov_tokens:
            return m.end()
    return len(text)


def _tokens_before(text: str, char_pos: int) -> int:
    """text 中完全位于 char_pos 之前的 token 数（chunk 内相对 token 坐标）。"""
    return sum(1 for m in _TOKEN.finditer(text) if m.end() <= char_pos)


def _tokens_intersecting(text: str, char_pos: int) -> int:
    """text 中与 [0, char_pos) 相交的 token 数（用于区间 token 终点）。"""
    return sum(1 for m in _TOKEN.finditer(text) if m.start() < char_pos)


def build_evidence_unit_index(context: SeedContext) -> dict[str, EvidenceUnitIndex]:
    """对 seed 全部证据文档建索引（v2，93742）：逐 chunk 切分 + 邻接证明 +
    重叠区去重 + 断点；构造期同源自检（chunk 切片与 doc_texts 双重）。
    94865-③：表格可解释性（doc 级）——存在表格单元但全 doc 无任何表头单元 →
    ValueError（表格无法完整解释，调用前拒绝该输入）；否则缺表头的表格单元
    配套引用输入序最近的前置表头单元（companion_unit_ids，真实原文单元，
    不无来源补文本）。"""
    indexes: dict[str, EvidenceUnitIndex] = {}
    for doc_id in context.doc_ids:
        chunks = [c for c in context.chunks if c.doc_id == doc_id]
        if not chunks:
            continue
        doc_text = context.doc_texts.get(doc_id)
        if not doc_text:
            doc_text = "".join(c.text for c in chunks)
        units: list[EvidenceUnit] = []
        seq = 0
        prev = None
        for chunk in chunks:
            if prev is not None:
                claimed = prev.token_end - chunk.token_start
                ov = _verified_overlap_tokens(
                    prev.text, chunk.text, claimed, prev.chunk_id, chunk.chunk_id
                )
            else:
                ov = 0
            skip_before = _overlap_char_end(chunk.text, ov)
            base_token = chunk.token_start
            for cs, ce, txt, is_tbl in _split_units_in_chunk(chunk.text):
                if ce <= skip_before:
                    # 完全落在头部重叠区：已归属前一 chunk，跳过避免重复单元
                    continue
                ts = base_token + _tokens_before(chunk.text, cs)
                te = base_token + _tokens_intersecting(chunk.text, ce)
                unit = EvidenceUnit(
                    unit_id=f"ev-{_doc_prefix(doc_id)}-{seq:04d}",
                    doc_id=doc_id,
                    text=txt,
                    chunk_id=chunk.chunk_id,
                    token_start=ts,
                    token_end=te,
                    char_start=cs,
                    char_end=ce,
                    is_table=is_tbl,
                )
                units.append(unit)
                seq += 1
            prev = chunk
        # 94865-③/94871-②：表格可解释性（doc 级两遍 + 证明式配套）——
        # 存在表格单元但全 doc 无任何表头单元 → 表格无法完整解释，调用前拒绝；
        # 缺表头单元的配套引用须有**证明**（同 doc 最近前置表头仅是候选）：
        # ①行结构证明（列数一致）或②邻接链证明（表头 chunk 到数据 chunk 的
        # 输入序 chunk 序全部通过邻接核对——真实连续窗口，非子集缺口）或
        # ③原文续表标记。任一证明成立才配套并登记 companion_evidence；
        # 无前置候选或候选全部无证明 → 歧义 → 调用前拒绝（不猜表头，
        # 不无来源补文本；需补齐原始上下文后重新构造）。
        order = {c.chunk_id: i for i, c in enumerate(chunks)}
        header_units = [u for u in units if u.is_table and _has_table_header(u.text)]
        table_units = [u for u in units if u.is_table]
        if table_units and not header_units:
            raise ValueError(
                f"doc {doc_id} 存在 {len(table_units)} 个表格单元但全 doc 无表头/列名"
                "单元——表格无法完整解释，调用前拒绝该输入（不无来源补文本）"
            )
        for u in table_units:
            if _has_table_header(u.text):
                continue
            prior = [
                h
                for h in header_units
                if (order[h.chunk_id], h.char_start) < (order[u.chunk_id], u.char_start)
            ]
            if not prior:
                raise ValueError(
                    f"表格单元 {u.unit_id}（chunk={u.chunk_id}）缺表头且无任何前置"
                    "表头候选——表格归属歧义，调用前拒绝（不猜表头；补齐原始"
                    "上下文后重新构造）"
                )
            proven: tuple[EvidenceUnit, list[str]] | None = None
            for h in reversed(prior):  # 最近前置优先，逐个找可证明的
                proofs = _companion_proofs(h, u, chunks, order)
                if proofs:
                    proven = (h, proofs)
                    break
            if proven is None:
                raise ValueError(
                    f"表格单元 {u.unit_id}（chunk={u.chunk_id}）的前置表头候选均无"
                    "行结构/邻接链/续表标记证明——表格归属歧义，调用前拒绝"
                    "（不猜表头；补齐原始上下文后重新构造）"
                )
            u.companion_unit_ids = [proven[0].unit_id]
            u.companion_evidence = proven[1]
        # 构造期同源自检（预检前移）：单元必须是所属 chunk 的逐字切片且出现在
        # doc_texts（与 generate facts 校验同源）；不符即构造错误，拒绝输入。
        chunk_texts = {c.chunk_id: c.text for c in chunks}
        for u in units:
            src = chunk_texts[u.chunk_id]
            if src[u.char_start : u.char_end] != u.text:
                raise ValueError(f"证据单元构造错误（{u.unit_id} text 与所属 chunk 切片不一致）")
            if u.text not in doc_text:
                raise ValueError(
                    f"证据单元构造错误（{u.unit_id} text 未出现在同源 doc_texts——"
                    "来源定位规则被破坏，拒绝继续）"
                )
        indexes[doc_id] = EvidenceUnitIndex(doc_id=doc_id, source_text=doc_text, units=units)
    return indexes


#: 表头特征：列分隔行（|---|---|）或加粗表头行（**列名** | …）
_HEADER_SEP = re.compile(r"\|[-: ]{2,}\|")
_HEADER_BOLD = re.compile(r"\*\*[^*|]+\*\*")


def _has_table_header(text: str) -> bool:
    """表格单元 text 是否自带表头/列名（分隔行或加粗表头）。"""
    return bool(_HEADER_SEP.search(text) or _HEADER_BOLD.search(text))


def _table_columns(text: str) -> int:
    """按首个 '|' 行估算列数（行结构证明口径）。"""
    for ln in text.split("\n"):
        if ln.lstrip().startswith("|"):
            return ln.count("|") - 1
    return 0


_CONTINUATION_MARK = re.compile(r"续表|（续）|\(续\)")


def _companion_proofs(
    header: EvidenceUnit,
    data: EvidenceUnit,
    chunks: Sequence[S1ChunkRecord],
    order: dict[str, int],
) -> list[str]:
    """配套证明（94871-②/94877 确认）——成立条件=同一表格的**来源连续性**
    或**明确续表依据**；列数一致仅为辅助信号（可并存登记，不单独成立）：
    ① adjacency_chain：表头 chunk 至数据 chunk 的输入序 chunk 序两两通过
      邻接核对（真实连续窗口；子集缺口/无重叠相邻会断链）；
    ② continuation_marker：数据单元所在 chunk 含『续表/（续）』标记。
    返回成立的证明列表（可并存辅助信号 columns_match）；空=不配套。
    """
    proofs: list[str] = []
    seq = sorted(chunks, key=lambda c: order[c.chunk_id])
    hi, di = order[header.chunk_id], order[data.chunk_id]
    if 0 <= hi < di < len(seq):
        chain_ok = True
        for a, b in zip(seq[hi:di], seq[hi + 1 : di + 1], strict=True):
            claimed = a.token_end - b.token_start
            if claimed <= 0 or a.text.split()[-claimed:] != b.text.split()[:claimed]:
                chain_ok = False
                break
        if chain_ok:
            proofs.append("adjacency_chain")
    if _CONTINUATION_MARK.search(chunks[di].text):
        proofs.append("continuation_marker")
    # 辅助信号：列数一致（不单独成立，仅当链/标记已成立时一并登记）
    hc, dc = _table_columns(header.text), _table_columns(data.text)
    if proofs and hc > 0 and hc == dc:
        proofs.append("columns_match")
    return proofs


def render_units_block(indexes: dict[str, EvidenceUnitIndex]) -> str:
    """渲染证据单元清单（完整 unit_id 版，测试/诊断用）：每单元一行 `unit_id␟原文`。"""
    lines: list[str] = []
    for doc_id, idx in indexes.items():
        lines.append(f"[EVIDENCE] doc_id={doc_id}")
        for u in idx.units:
            lines.append(f"{u.unit_id}\t{u.text}")
        lines.append("")
    return "\n".join(lines).rstrip()


#: 限制性上下文段说明（93742-⑥：带入上下文 ≠ 允许偏离任务主题）
RESTRICTIONS_BLOCK_HEADER = (
    "[RESTRICTIONS] 限制性上下文（doc_id={doc_id}）：以下单元为全局限制/约束条款，"
    "可用于答案的条件限定与证据引用；题面必须围绕上方主题单元，不得仅凭本段出题"
)

#: 带入上下文段说明（94865-②：带入上下文 ≠ 出题目标；仅引用本段不足以支撑候选）
CONTEXTUAL_BLOCK_HEADER = (
    "[BROUGHT-IN CONTEXT] 带入上下文（doc_id={doc_id}）：以下单元为随包带入的非目标"
    "内容（如速查表行）；可作背景引用，但候选必须另有目标单元证据支撑，不得仅凭本段出题"
)

#: 96283-②：出题目标段说明（目标单元标记——同 chunk 多对象不再默认全部可出题）
TARGET_BLOCK_HEADER = (
    "[TARGET] 出题目标（doc_id={doc_id}）：以下单元为本任务的出题对象，"
    "题目与要点必须围绕这些单元（同一对象的多个条件可在要点中分别引用）"
)
#: 96283-②：同块参考段说明（theme 中未标记为目标的其余单元）
PEER_REFERENCE_BLOCK_HEADER = (
    "[PEER REFERENCE] 同块参考（doc_id={doc_id}）：以下单元与出题目标同 chunk，"
    "仅作背景参考，不得作为题目对象或要点依据"
)


def assign_short_ids(
    indexes: dict[str, EvidenceUnitIndex],
) -> dict[str, str]:
    """93689-②：运行内短 ID 映射（e12345 格式，运行内确定性）。

    - 全输入唯一性：先按完整 unit_id 去重校验，再分配连续短序号；单表内
      e%05d 天然唯一，跨文档前缀冲突通过"全索引一遍分配"避免。
    - 返回 full_id → short_id 映射；短 ID 在全输入内碰撞即报错（>99,999
      单元时报容量错，不静默截断）。
    - 短 ID **不是跨运行证据身份**，不替代来源指纹（doc_id/sha256 原值保留）。
    """
    total = sum(len(idx.units) for idx in indexes.values())
    if total > 99_999:
        raise ValueError(f"证据单元数超短 ID 容量：{total} > 99999")
    mapping: dict[str, str] = {}
    seen_short: set[str] = set()
    n = 0
    for doc_id in sorted(indexes):
        for u in indexes[doc_id].units:
            if u.unit_id in mapping:
                raise ValueError(f"unit_id 全输入重复：{u.unit_id}")
            short = f"e{n:05d}"
            if short in seen_short:
                raise ValueError(f"短 ID 碰撞：{short}")
            mapping[u.unit_id] = short
            seen_short.add(short)
            n += 1
    return mapping


def render_units_block_short(
    indexes: dict[str, EvidenceUnitIndex],
    short_map: dict[str, str],
    restriction_chunks: frozenset[str] | set[str] | None = None,
    contextual_chunks: frozenset[str] | set[str] | None = None,
    target_unit_ids: frozenset[str] | set[str] | None = None,
) -> str:
    """短 ID 版渲染：每单元一行 `short_id<TAB>原文`（doc 头保留完整 doc_id）。

    restriction_chunks（93742-⑥）：限制性上下文来源 chunk——[RESTRICTIONS] 段
    （条件限定/证据引用可用，题面须围绕主题单元）。
    contextual_chunks（94865-②）：带入上下文来源 chunk（如速查表行）——
    [BROUGHT-IN CONTEXT] 段（背景引用可用，仅凭本段不足以支撑候选）。
    target_unit_ids（96283-②）：出题目标单元（稳定 unit_id）——theme 单元分裂为
    [TARGET]（出题对象）与 [PEER REFERENCE]（同块参考，不得作为题目对象）；
    未传入时与旧行为一致（全部 theme 单元同段渲染）。
    """
    lines: list[str] = []
    for doc_id in sorted(indexes):
        theme_units: list[EvidenceUnit] = []
        restrict_units: list[EvidenceUnit] = []
        contextual_units: list[EvidenceUnit] = []
        for u in indexes[doc_id].units:
            if restriction_chunks and u.chunk_id in restriction_chunks:
                restrict_units.append(u)
            elif contextual_chunks and u.chunk_id in contextual_chunks:
                contextual_units.append(u)
            else:
                theme_units.append(u)
        lines.append(f"[EVIDENCE] doc_id={doc_id}")
        if target_unit_ids:
            target_units = [u for u in theme_units if u.unit_id in target_unit_ids]
            peer_units = [u for u in theme_units if u.unit_id not in target_unit_ids]
            if target_units:
                lines.append(TARGET_BLOCK_HEADER.format(doc_id=doc_id))
                for u in target_units:
                    lines.append(f"{short_map[u.unit_id]}\t{u.text}")
            if peer_units:
                lines.append("")
                lines.append(PEER_REFERENCE_BLOCK_HEADER.format(doc_id=doc_id))
                for u in peer_units:
                    lines.append(f"{short_map[u.unit_id]}\t{u.text}")
        else:
            for u in theme_units:
                lines.append(f"{short_map[u.unit_id]}\t{u.text}")
        if restrict_units:
            lines.append("")
            lines.append(RESTRICTIONS_BLOCK_HEADER.format(doc_id=doc_id))
            for u in restrict_units:
                lines.append(f"{short_map[u.unit_id]}\t{u.text}")
        if contextual_units:
            lines.append("")
            lines.append(CONTEXTUAL_BLOCK_HEADER.format(doc_id=doc_id))
            for u in contextual_units:
                lines.append(f"{short_map[u.unit_id]}\t{u.text}")
        lines.append("")
    return "\n".join(lines).rstrip()


def short_id_manifest(
    indexes: dict[str, EvidenceUnitIndex],
    short_map: dict[str, str],
    restriction_chunks: frozenset[str] | set[str] | None = None,
    seed_id: str | None = None,
    contextual_chunks: frozenset[str] | set[str] | None = None,
) -> list[dict[str, object]]:
    """短 ID → 稳定证据身份/文档/位置映射表（随 run 产物落盘留痕）。

    char_range 为 chunk 级坐标（相对 chunk_id 的 text，93742 起）；token_range 为
    原文跨 chunk whitespace 坐标；role 标注 theme/restriction/contextual；
    companion_unit_ids（94865-③）为表格单元的表头配套引用；
    seed_id（93742/94865-④）：短 ID **仅按 (seed_id, short_id) 作用域解析**，
    多 seed 运行同 short_id 指不同单元——交付消费者禁止只凭 short_id 查找。
    """
    rows: list[dict[str, object]] = []
    for doc_id in sorted(indexes):
        for u in indexes[doc_id].units:
            if restriction_chunks and u.chunk_id in restriction_chunks:
                role = "restriction"
            elif contextual_chunks and u.chunk_id in contextual_chunks:
                role = "contextual"
            else:
                role = "theme"
            row: dict[str, object] = {
                **({"seed_id": seed_id} if seed_id else {}),
                "short_id": short_map[u.unit_id],
                "stable_unit_id": u.unit_id,
                "doc_id": u.doc_id,
                "chunk_id": u.chunk_id,
                "char_range": [u.char_start, u.char_end],
                "char_range_scope": "chunk",
                "token_range": [u.token_start, u.token_end],
                "is_table": u.is_table,
                "role": role,
            }
            if u.companion_unit_ids:
                row["companion_unit_ids"] = list(u.companion_unit_ids)
                row["companion_evidence"] = list(u.companion_evidence)
            rows.append(row)
    return rows


def backfill_from_units(
    payload: dict[str, object],
    indexes: dict[str, EvidenceUnitIndex],
) -> dict[str, object]:
    """把模型输出的 unit_id 回填为既有解析契约（evidence/answer_points 含 span）。
    未知 unit_id / 跨文档（单元 doc 不在 seed 证据文档中）→ ValueError（上层记失败，
    不猜测、不静默修复）。"""
    allowed_docs = set(indexes)
    lookup: dict[str, EvidenceUnit] = {}
    for idx in indexes.values():
        for u in idx.units:
            lookup[u.unit_id] = u

    evidence: list[dict[str, object]] = []
    unit_ids_raw = payload.get("evidence_unit_ids") or []
    unit_ids: list[object] = list(unit_ids_raw) if isinstance(unit_ids_raw, (list, tuple)) else []
    for uid in unit_ids:
        unit = lookup.get(str(uid))
        if unit is None:
            raise ValueError(f"未知证据单元 ID：{uid}")
        if unit.doc_id not in allowed_docs:
            raise ValueError(f"证据单元跨文档引用被拒：{uid}（doc={unit.doc_id}）")
        # 97190-③ + 97195：grade 判定口径（规范 §3.2:217——3=直接含答案，
        # 2=必要配套）：单元级 grade=2 是**生成草稿占位/保守标注（下界）**，不代表
        # 已完成 2/3 语义分级——"该单元直接含答案"是与 answer_points 的语义对应
        # 关系，不可确定性映射，也不采用生成模型自评分作金标准、不把全部证据机械
        # 改 3。3 级判定留待人工/S3 审核（summary.relevance_grade_review=pending
        # 显式登记）；正式排序评测与交付前必须完成分级；历史候选不批量改分。
        evidence.append(
            {
                "doc_id": unit.doc_id,
                "span": unit.text,
                "grade": 2,
                "unit_id": unit.unit_id,
                "chunk_id": unit.chunk_id,
                "char_range": [unit.char_start, unit.char_end],
            }
        )
    if not evidence:
        raise ValueError("evidence_unit_ids 为空（结构拒绝）")
    selected_ids = {item["unit_id"] for item in evidence}
    for item in evidence:
        unit = lookup[str(item["unit_id"])]
        if set(unit.companion_unit_ids) - selected_ids:
            raise ValueError(f"表格证据缺少已证实的配套表头单元：{unit.unit_id}")

    points: list[dict[str, object]] = []
    points_raw = payload.get("answer_points") or []
    raw_points: list[object] = list(points_raw) if isinstance(points_raw, (list, tuple)) else []
    for ap in raw_points:
        ap_map: dict[str, object] = ap if isinstance(ap, dict) else {}
        uid = ap_map.get("unit_id")
        unit = lookup.get(str(uid)) if uid is not None else None
        if unit is None:
            raise ValueError(f"answer_points 缺有效 unit_id：{ap!r}")
        if unit.doc_id not in allowed_docs:
            raise ValueError(f"answer_points 跨文档引用被拒：{uid}（doc={unit.doc_id}）")
        if unit.unit_id not in selected_ids:
            raise ValueError(f"答案要点的证据单元未入选 evidence_unit_ids：{uid}")
        # 93682-① + 93689-①：答案要点必须保留模型给出的明确语义文字（非空、
        # 非空白）——缺失即拒绝；禁止回退为"整段原文当答案"（那会使要点退化为
        # 引用复制）。97190-①：与 prompt 输出协议（ANSWER_POINT_PROTOCOL，
        # 0.2.3 起）统一——**要点允许正确概括，不要求 span 连续子串**；要点与
        # 证据的语义支持交独立验证层（S3/NLI）把关，不以"point 是否为 span
        # 子串"冒充语义支持，也不以删掉要点检查来默认通过。本模板的 span 仍
        # 来自原文（程序按 unit_id 回填），即"抽取式证据 + 生成式要点"混合形态。
        point_text = str(ap_map.get("point") or "").strip()
        if not point_text:
            raise ValueError(
                f"answer_points 缺 point 语义文字（unit_id={uid}）：要点不得回退为整段原文"
            )
        points.append(
            {
                "point": point_text,
                "doc_id": unit.doc_id,
                "span": unit.text,
                "unit_id": unit.unit_id,
            }
        )
    if not points:
        raise ValueError("answer_points 为空（结构拒绝）")

    return {
        "status": payload.get("status", "generated"),
        "question": payload.get("question"),
        "paraphrases": payload.get("paraphrases"),
        "difficulty": payload.get("difficulty"),
        "evidence": evidence,
        "answer_points": points,
    }


__all__ = [
    "ANSWER_POINT_PROTOCOL",
    "EVIDENCE_UNIT_TEMPLATE_ID",
    "EVIDENCE_UNIT_TEMPLATE_VERSION",
    "EvidenceUnit",
    "EvidenceUnitIndex",
    "assign_short_ids",
    "backfill_from_units",
    "build_evidence_unit_index",
    "render_units_block",
    "render_units_block_short",
    "short_id_manifest",
]
