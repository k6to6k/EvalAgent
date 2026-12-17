"""FORK-PATCH-3：NLI premise 构造对齐规范 §3.2（gold 文档原文做蕴含，逐 key_fact）。

问题（《评测集与金标准规范》第 455 行要求「对每个 key_fact 与 gold 文档原文做蕴含判定」）：
  原实现偏离两处：
    1) premise 只取证据里的**一句**（s3_evidence.select_evidence 返回单句），
       要点常跨句 → 原文支持却判 neutral（实测多数失败属此类）；
    2) verify() 把整篇 gold_answer 摘要也算进 nli_passed 的门槛，
       长摘要在 512 token 下几乎必判 neutral → 系统性假失败。

改法（不碰模型、阈值、无兜底）：
  - select_evidence_candidates()：候选 premise 列表，首项为旧实现的单句（保证不劣于旧行为），
    其余为字面最相近窗口及其与相邻窗口的拼接（拼接长度受 win_max 约束）。
  - LocalNliBackend.entail() 对候选逐个判定，取 entailment 优先、分数更高者。
  - run_batch 侧：nli_passed 只看 key_facts；gold_answer 单列记录，不作门槛。

同分取窗方向：按「分数降序、出现位置升序」排序，同分时取文档靠前的窗口。
  依据：同一表述常在附录/附件重复出现，取靠后位置会锚到附录而非正条
  （QAD5-0037 的实际失败模式即为此）。

已知口径影响（需在报告中声明，不是代码缺陷）：
  - 旧实现对「单句超 512 token」直接报 LOCAL_NLI_CONTEXT_OVERFLOW（记 ERROR/UNDETERMINED）；
    现实现若存在可容纳的窗口则给出判定。即：超长不再一律 fail-closed，而是改用窗口判定。
    这会减少 UNDETERMINED 数量，属于对「超长不截断」原约定的放宽，须经口径签认。
"""
from __future__ import annotations

import os
import re

WIN_MAX = 350
MAX_CANDIDATES = 5


def grams(text: str) -> set[str]:
    """二字组集合，用于字面相关性（与 s3_evidence 同口径）。"""
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text.casefold())
    return {text[i : i + 2] for i in range(len(text) - 1)}


def split_windows(evidence: str, win_max: int = WIN_MAX) -> list[str]:
    """句 → 窗口。超长句先按 ；，、 切，仍有超长片段时按长度硬切（不超过 win_max）。"""
    out: list[str] = []
    for s in re.split(r"(?<=[。！？])", evidence):
        s = s.strip()
        if not s:
            continue
        if len(s) <= win_max:
            out.append(s)
            continue
        buf = ""
        for piece in re.split(r"(?<=[；，、])", s):
            if len(buf) + len(piece) > win_max and buf:
                out.append(buf)
                buf = piece
            else:
                buf += piece
        if buf:
            out.append(buf)

    final: list[str] = []
    for w in out:
        if len(w) <= win_max:
            final.append(w)
        else:  # 单个分句自身超长：按长度硬切，避免整窗被 512 token 挡掉
            final.extend(w[i : i + win_max] for i in range(0, len(w), win_max))
    return final


def candidates_for(windows: list[str], hypothesis: str, k: int = 3) -> list[str]:
    """字面最相近的 k 个窗口 + 它们与相邻窗口的拼接，去重后最多 MAX_CANDIDATES 个。

    排序键 (分数降序, 位置升序)：同分时取靠前的出现位置，避免锚到附录/附件的重述。
    """
    if not windows:
        return []
    hb = grams(hypothesis)
    if not hb:  # 要点过短无法算字面相关，退回文档开头窗口，不猜
        return windows[:1]

    scored = [
        (len(hb & grams(w)) / len(hb), i) for i, w in enumerate(windows)
    ]
    policy = os.environ.get("S3_WINDOW_POLICY", "earliest")
    early = sorted(scored, key=lambda t: (-t[0], t[1]))[:k]
    if policy == "both":
        # 同分时首、尾两端的窗口都取，扩大候选覆盖，避免只押一端
        late = sorted(scored, key=lambda t: (-t[0], -t[1]))[:k]
        idx = sorted({i for _, i in early} | {i for _, i in late})
    else:
        idx = sorted(i for _, i in early)

    out: list[str] = []
    for i in idx:
        out.append(windows[i])
        for j in (i + 1, i - 1):
            if 0 <= j < len(windows):
                joined = windows[i] + "\n" + windows[j]
                if len(joined) <= WIN_MAX:  # 拼接同样受窗口上限约束，防止超 token 被丢弃
                    out.append(joined)

    seen: set[str] = set()
    uniq: list[str] = []
    for w in out:
        if w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq[:MAX_CANDIDATES]


def select_evidence_candidates(evidence: str, hypothesis: str) -> list[str]:
    """候选 premise 列表。首项为旧实现的单句（若可选出），整体不超过 MAX_CANDIDATES。"""
    from .s3_evidence import select_evidence

    out: list[str] = []
    single = select_evidence(evidence, hypothesis)
    if single.get("evidence"):
        out.append(str(single["evidence"]))

    for w in candidates_for(split_windows(evidence), hypothesis):
        if w not in out:
            out.append(w)
        if len(out) >= MAX_CANDIDATES:
            break
    return out[:MAX_CANDIDATES]