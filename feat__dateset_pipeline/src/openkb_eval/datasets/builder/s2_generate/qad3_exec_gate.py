"""D3 online 执行闸门与授权条件（需求 105518；零自动补试、零模型调用）。

106146 增补：条款边界修复（6459d1f——条款尾跳过引用形态）接入冻结与
恢复入口——build_excerpt 增加节选完整性校验（segment_is_complete：条款
段必须句读收尾），truncated=True 时冻结/预检/发送前一律停止该题。

106148 增补：两处段界缺陷修复——引用列举形态（『第X条、第Y条、…第Z条
规定』链式列举不再被当条款尾，N10 反例）与章级结构标题（条款段不吞入
『## 第X章』，N12 反例）；已发送题节选与指纹不受影响。

分层（与 105440 GATE_INVENTORY 口径一致，本模块只加**批次级**闸门，
不动 run_qad3_generation 内置门禁——预算 99433/身份守卫/防夹带等原样
保留并默认生效）：

- 白名单：仅 d3_final_12_105506.zip 冻结清单（task_id+canonical digest
  +prompt_sha256 三重锚定）内题目可发送；清单外请求一律拦截；
- 每题恰好 1 次请求（calls_per_task=1，零自动补试）；同题重复发送拦截；
- 整批硬上限 12 次请求（batch_calls_cap）；第 13 次请求拦截；
- 程序失败按实际原因留痕（outcome 原样透传 run_qad3_generation 的
  失败路径枚举），触发即暂停整批，等用户明确放行（release 带 token）；
- S3 修订重生成不在本闸门内——另行授权（105518 口径，run_revise_entry
  由授权方单独开放）。

预算口径（已验证的 D3 预算公式，check_budget 同式）：
    est_input_tokens = ceil(prompt_chars / chars_per_token)
    budget_total = est_input + request_max_tokens + ceil(margin_ratio × est_input)
    余量 = context_window − budget_total
chars_per_token / context_window / request_max_tokens / margin_ratio 全部
来自生产 profile 显式配置（OPENKB_S2_LLM_* 六变量，值不落交付件）；未
配置时 est=None 并登记 missing——批前必须配置（授权条件）。
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Callable

from openkb_eval.datasets.builder.s2_generate.budget import (
    BudgetConfig,
    check_budget,
)
from openkb_eval.datasets.builder.s2_generate.d3_mining import _ART_NUM_RE
from openkb_eval.datasets.builder.s2_generate.qad3 import build_qad3_gen_prompt

QAD3_EXEC_GATE_VERSION = "s2-qad3-exec-gate/1.3.0-106148"

#: 生产 profile 预算变量（授权条件；数值不写入交付件）
REQUIRED_BUDGET_ENVS = (
    "OPENKB_S2_LLM_CONTEXT_WINDOW",
    "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS",
    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS",
    "OPENKB_S2_LLM_CHARS_PER_TOKEN",
    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO",
    "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM",
)


class GateBlockedReason(str, Enum):
    NOT_IN_FREEZE_LIST = "not_in_freeze_list"      # 冻结清单外请求
    DUPLICATE_SEND = "duplicate_send"              # 同题重复发送
    BATCH_CAP_REACHED = "batch_cap_reached"        # 第 13 次请求（整批封顶）
    BATCH_PAUSED = "batch_paused"                  # 程序失败后暂停，等放行


class GateBlockedError(RuntimeError):
    """闸门拦截（不消耗请求次数，不产生任何发送）。"""

    def __init__(self, reason: GateBlockedReason, detail: str):
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass
class PlanEntry:
    """单题执行登记（渲染于真实生产入口 build_qad3_gen_prompt）。"""

    task_id: str
    seed_id: str
    chain_id: str
    canonical_digest: str
    doc_a_id: str
    doc_b_id: str
    prompt_sha256: str
    prompt_chars: int
    est_input_tokens: int | None          # chars_per_token 未配置时 None
    spec_digest_fields: tuple[str, ...] = ()
    budget_detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SendRecord:
    task_id: str
    call_index: int                        # 批内第几次请求（1..cap）
    prompt_sha256: str
    send_params: dict[str, Any]
    outcome: str                           # accepted / 程序失败原因（原样透传）
    model_reported: str | None = None
    identity_ok: bool = True


class BatchExecGate:
    """批次执行闸门：白名单 / 每题 1 次 / 整批 cap / 暂停-放行 / 身份守卫登记。"""

    def __init__(self, entries: list[PlanEntry], *, batch_calls_cap: int,
                 calls_per_task: int = 1):
        assert calls_per_task == 1, "105518 口径：每题恰好 1 次请求，零自动补试"
        self.entries = {e.task_id: e for e in entries}
        self.batch_calls_cap = batch_calls_cap
        self.calls_per_task = calls_per_task
        self.records: list[SendRecord] = []
        self.paused: bool = False
        self.paused_reason: str = ""
        self._release_token: str = ""
        self.block_log: list[dict[str, str]] = []

    # —— 授权检查（发送前；被拦不消耗次数） ——
    def authorize(self, task_id: str) -> None:
        if task_id not in self.entries:
            self._log_block(task_id, GateBlockedReason.NOT_IN_FREEZE_LIST)
            raise GateBlockedError(
                GateBlockedReason.NOT_IN_FREEZE_LIST,
                f"task {task_id} 不在冻结清单（白名单锚定 task_id+digest+prompt_sha256）")
        if self.paused:
            self._log_block(task_id, GateBlockedReason.BATCH_PAUSED)
            raise GateBlockedError(
                GateBlockedReason.BATCH_PAUSED,
                f"批已暂停：{self.paused_reason}——等用户明确放行（release）")
        if len(self.records) >= self.batch_calls_cap:
            # 第 cap+1 次请求：无论形式（重发/新题）一律按整批封顶拦截
            self._log_block(task_id, GateBlockedReason.BATCH_CAP_REACHED)
            raise GateBlockedError(
                GateBlockedReason.BATCH_CAP_REACHED,
                f"整批请求已达硬上限 {self.batch_calls_cap} 次")
        sent_tasks = [r.task_id for r in self.records]
        if task_id in sent_tasks:
            self._log_block(task_id, GateBlockedReason.DUPLICATE_SEND)
            raise GateBlockedError(
                GateBlockedReason.DUPLICATE_SEND,
                f"task {task_id} 已发送过（每题恰好 {self.calls_per_task} 次，零补试）")

    # —— 发送与留痕 ——
    def record_send(self, task_id: str, send_params: dict[str, Any], *,
                    outcome: str, model_reported: str | None = None) -> SendRecord:
        self.authorize(task_id)  # 复检（发送前一瞬状态）
        entry = self.entries[task_id]
        # 身份守卫与 run_qad3_generation/99433 同口径：仅大小写规范化
        # （glm-5.3 与 GLM-5.3 同模型；别名/异型号仍 MISMATCH）
        identity_ok = (model_reported is None
                       or str(model_reported).strip().lower()
                       == str(send_params.get("model", "")).strip().lower())
        rec = SendRecord(task_id=task_id, call_index=len(self.records) + 1,
                         prompt_sha256=entry.prompt_sha256,
                         send_params=send_params, outcome=outcome,
                         model_reported=model_reported, identity_ok=identity_ok)
        self.records.append(rec)
        if not identity_ok:
            # 保留既有身份守卫语义：model_reported ≠ 请求 model → 失败留痕并暂停
            self.fail(task_id, f"identity_mismatch: model_reported={model_reported}")
        return rec

    # —— 程序失败：按实际原因留痕 + 暂停整批 ——
    def fail(self, task_id: str, reason: str) -> None:
        self.paused = True
        self.paused_reason = f"task {task_id}: {reason}"
        self._release_token = hashlib.sha256(
            f"{task_id}:{reason}:{len(self.records)}".encode("utf-8")).hexdigest()[:12]

    # —— 用户明确放行（暂停后） ——
    def release(self, token: str) -> bool:
        if not self.paused or token != self._release_token:
            return False
        self.paused, self.paused_reason = False, ""
        self._release_token = ""
        return True

    @property
    def release_token(self) -> str:
        return self._release_token

    def _log_block(self, task_id: str, reason: GateBlockedReason) -> None:
        self.block_log.append({"task_id": task_id, "reason": reason.value})

    # —— 状态汇总 ——
    def summary(self) -> dict[str, Any]:
        return {
            "version": QAD3_EXEC_GATE_VERSION,
            "batch_calls_cap": self.batch_calls_cap,
            "calls_per_task": self.calls_per_task,
            "requests_sent": len(self.records),
            "accepted": sum(1 for r in self.records if r.outcome == "accepted"),
            "paused": self.paused, "paused_reason": self.paused_reason,
            "block_log": self.block_log,
        }


# ---------------------------------------------------------------------------
# 渲染与预算登记（真实生产入口；零模型调用）
# ---------------------------------------------------------------------------


def render_exec_plan(
    specs: list[dict[str, Any]], docs: dict[str, str], *,
    seed_id_of: Callable[[str], str],
    send_params: dict[str, Any],
    budget_config: BudgetConfig | None = None,
    digest_fields: tuple[str, ...] = ("task_id", "question", "hop1", "hop2",
                                      "bridge_anchor"),
    digest_of: Callable[[dict[str, Any]], str] | None = None,
    excerpt_of: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[list[PlanEntry], dict[str, Any]]:
    """逐题用 build_qad3_gen_prompt（生产入口）重渲染并登记。

    - excerpt_of：None=全文；否则 build_excerpt 同型构造器（105598——
      全文继续用于离线消融，生成 prompt 用可逐字回锚的原文节选）；
    - prompt SHA-256：完整渲染文本（含实际发送的 doc 文本）的 sha256；
    - est_input_tokens：check_budget 同式（配置缺失时 None + missing 登记）；
    - digest_of：规格 canonical digest 复算（默认用调用方传入的已核 digest）。
    返回 (entries, meta)——meta 含预算口径、missing 配置与发送参数登记。
    """
    entries: list[PlanEntry] = []
    for s in specs:
        if excerpt_of is not None:
            exc = excerpt_of(s)
            a_text, b_text = exc["a"], exc["b"]
        else:
            a_text, b_text = docs[s["doc_a_id"]], docs[s["doc_b_id"]]
        prompt = build_qad3_gen_prompt(
            seed_id_of(s["task_id"]), s["doc_a_id"], a_text,
            s["doc_b_id"], b_text)
        est: int | None = None
        detail: dict[str, Any] = {}
        if budget_config is not None:
            dec = check_budget(prompt, budget_config, [])
            est = dec.est_input_tokens
            detail = {"verdict": dec.verdict, "budget_total": dec.budget_total,
                      "request_max_tokens": dec.request_max_tokens,
                      "margin_tokens": dec.margin_tokens,
                      "context_window": dec.context_window,
                      "headroom": (dec.context_window - dec.budget_total)
                      if dec.budget_total is not None else None}
        digest = digest_of(s) if digest_of else s["canonical_digest"]
        entries.append(PlanEntry(
            task_id=s["task_id"], seed_id=seed_id_of(s["task_id"]),
            chain_id=s["chain_id"], canonical_digest=digest,
            doc_a_id=s["doc_a_id"], doc_b_id=s["doc_b_id"],
            prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            prompt_chars=len(prompt), est_input_tokens=est,
            spec_digest_fields=tuple(digest_fields), budget_detail=detail))
    meta = {
        "render_entry": "build_qad3_gen_prompt（生产入口；105598 起发送文本默认"
                        "为条款级逐字节选，全文仅用于离线消融）",
        "prompt_sha256_algorithm": "sha256 of full rendered prompt (utf-8)",
        "est_formula": "est_input = ceil(prompt_chars / chars_per_token)；"
                       "budget_total = est + request_max + ceil(margin_ratio×est)；"
                       "headroom = context_window − budget_total",
        "budget_config_present": budget_config is not None,
        "missing_budget_envs": list(REQUIRED_BUDGET_ENVS)
        if budget_config is None else [],
        "send_params": send_params,
    }
    return entries, meta


def estimate_tokens_for_chars(prompt_chars: int, chars_per_token: float) -> int:
    """check_budget 同式（ceil），供敏感性表与配置后复算。"""
    return math.ceil(prompt_chars / chars_per_token)


# ---------------------------------------------------------------------------
# 条款级可回锚节选（105598：99433/99813 同型——全文用于离线消融，
# 生成 prompt 优先用可逐字回锚的原文节选；题面及权威证据不改）
# ---------------------------------------------------------------------------

#: 单条款上限：超过即标记 truncated → 该题改走全文并单列（105598 口径）
EXCERPT_ARTICLE_CAP = 1_500

#: 条款段完整性句读集（106146）：完整条款以下一条款头前的正文自然收尾
#: （句读）。段尾非句读 = 句中截断——N6 旧算法曾把 66 条内『依照《药品
#: 管理法》第七十五条』的引用形态当条款尾，节选停在『《药品管理法》』
#: （尾字『》』不在句读集内），模型正确拒绝。『》』『：』刻意不入集。
_SENTENCE_END = "。！？…’”』」）)\""


def segment_is_complete(seg: str, kind: str) -> bool:
    """条款段是否覆盖预期的完整条款（冻结前完整性校验；106146）。

    仅校验 kind=article 段：span 由条款头切至下一**非引用**条号前，完整
    条款应自然收尾于句读；句读缺失即句中截断（引用形态误当条款尾、
    窗口越界等）→ False，冻结/预检/发送前停止该题。window 回退段本就
    非条款级策略（±400 窗口），不在本校验范围。"""
    if kind != "article":
        return True
    t = seg.rstrip()
    return bool(t) and t[-1] in _SENTENCE_END


def _looks_like_reference(doc: str, m: re.Match) -> bool:
    """条号匹配是否为引用形态（非条款头）：《法规名》第X条 / 违反本法
    第X条**的规定**——条号前一字符为『》』或条号后紧跟『的规定/规定』。

    106148 增补引用列举形态：『第X条、第Y条、…第Z条规定』链式列举——
    条号后紧跟『、』（或『和/或/至』）且紧随其后的又是条号匹配即列举项
    （N10：54 条内『违反本条例第十五条、第十六条、第十七条、…』曾被当
    条款尾，节选在列举中句中截断；链尾『第Z条规定/的规定』由原规则覆盖）。"""
    prev = doc[m.start() - 1] if m.start() > 0 else "\n"
    nxt = doc[m.end():m.end() + 3]
    if prev == "》" or nxt.startswith(("的规定", "规定")):
        return True
    if doc[m.end():m.end() + 1] == "、":
        return _ART_NUM_RE.match(doc, m.end() + 1) is not None
    if doc[m.end():m.end() + 2] in ("和第", "或第", "至第"):
        return _ART_NUM_RE.match(doc, m.end() + 1) is not None
    return False


#: 结构性章标题（106148）：条款段不得吞入『## 第X章』等章级标题——
#: N12：第五条段界曾越过『## 第二章安全生产条件和申请』吞到第六条前。
#: 语料转换后的标题多为段内 inline 形态（『。 ## 第二章…』），不锚定行首；
#: 仅匹配带 # 标记的标题（法规正文不含 #，无误切风险；无 # 的纯文本
#: 章名暂不识别——当前 12 题无该形态）。
_STRUCT_HEADING_RE = re.compile(
    r"#{1,6}[ \t]*第[零一二三四五六七八九十百千]+[章节编]")


def _article_span_for(doc: str, anchor: str) -> tuple[str, int, int, str] | None:
    """定位 anchor 所在完整条款：返回 (条款文本, start, end, 条号)。

    条款头=anchor 处或其前最近的**非引用**条号匹配（anchor 自身以条号
    开头时即其头；紧邻 anchor 的『《…》第X条』『本办法第X条的规定』引用
    形态跳过继续向前找）；条款尾=anchor 末尾之后的下一条号（保证 anchor
    全文完整入段；条号搜索起点至少越过条款头 30 字，防条款头附近正文
    引用误截）或文末。anchor 前无条号（总则定义段等）→ 回退 anchor
    前后 ±400 字窗口（kind 标注 window）。"""
    i = doc.find(anchor)
    if i < 0:
        return None
    anchor_end = i + len(anchor)
    heads = [m for m in _ART_NUM_RE.finditer(doc, 0, anchor_end)
             if m.start() <= i and not _looks_like_reference(doc, m)]
    if heads and i - heads[-1].start() <= 600:
        art = heads[-1]
        nxt = _ART_NUM_RE.search(
            doc, max(art.start() + len(art.group()) + 30, anchor_end))
        # 条款尾同样跳过引用形态（『《法》第X条』『第X条的规定』）——
        # N6 教训：66 条内『依照《药品管理法》第七十五条』曾被当条款尾，
        # 节选在引用处句中截断，模型正确拒绝（model_refused 留痕）
        while nxt and _looks_like_reference(doc, nxt):
            nxt = _ART_NUM_RE.search(doc, nxt.end())
        end = nxt.start() if nxt else len(doc)
        # 106148：章级结构标题同样是条款段界（N12——段界吞入『## 第X章』）
        hdr = _STRUCT_HEADING_RE.search(doc, anchor_end)
        if hdr is not None and hdr.start() < end:
            end = hdr.start()
        seg = doc[art.start():end]
        return seg, art.start(), end, art.group()
    lo, hi = max(0, i - 400), min(len(doc), anchor_end + 400)
    return doc[lo:hi], lo, hi, ""


def _chain_b_doc(spec: dict[str, Any], docs: dict[str, str]) -> str | None:
    """从 chain_id 解析链 B 文档（b_consume 所在 doc）。

    规格的 doc_a/doc_b 与链 A/B 映射分两型（N10/N12 链 A=doc_a；N1-N9/N11
    链 A=doc_b），不猜测——按 chain_id 中段短 id（doc_id 尾 8 字符）匹配。"""
    parts = (spec.get("chain_id") or "").split("|")
    if len(parts) < 4:
        return None
    b_short = parts[2]
    hits = [d for d in docs if d.endswith(b_short)]
    return hits[0] if len(hits) == 1 else None


def build_excerpt(spec: dict[str, Any], docs: dict[str, str]) -> dict[str, Any]:
    """单题双文档节选：锚点=hop1/hop2 权威证据 + 桥接句（不同条款时加段）。

    每段均为原 doc 的连续逐字子串（_article_span_for 直接切片，天然可回锚）；
    完整条款自带但书/项列举例外与适用前提。返回
    {"a": text, "b": text, "segments": [...], "truncated": bool,
     "truncation_details": [...]}——truncated=True 时冻结/预检/发送前必须
    停止该题（106146：article_cap=单段超上限改走全文；sentence_cut=条款段
    句中截断，完整性校验未过）。
    """
    a_id, b_id = spec["doc_a_id"], spec["doc_b_id"]
    hop1_ev = spec["hop1"].get("evidence_span", "")
    hop2_ev = spec["hop2"].get("evidence_span", "")
    chain = spec.get("chain") or {}
    bridge = chain.get("b_consume", "")[:60]
    out: dict[str, Any] = {"a": "", "b": "", "segments": [], "truncated": False,
                           "truncation_details": []}
    # 锚点归属：hop1_ev→doc_a、hop2_ev→doc_b；桥接句（b_consume）→链 B
    # 文档（按 chain_id 解析，不猜 doc_a/doc_b 与链 A/B 的映射方向）
    anchors_map: dict[str, list[str]] = {a_id: [hop1_ev], b_id: [hop2_ev]}
    b_doc = _chain_b_doc(spec, docs)
    if bridge and b_doc in anchors_map:
        anchors_map[b_doc].append(bridge)
    for doc_id in (a_id, b_id):
        doc = docs[doc_id]
        side = "a" if doc_id == a_id else "b"
        spans: dict[int, tuple[str, str, str, int]] = {}  # start → (seg, art, kind, end)
        for anc in anchors_map[doc_id]:
            if not anc:
                continue
            hit = _article_span_for(doc, anc)
            if hit is None:
                raise ValueError(f"{spec['task_id']}: 锚点未逐字命中 {doc_id}: {anc[:30]}")
            seg, s, e, art = hit
            assert doc.find(seg) == s, f"{spec['task_id']} 节选段非逐字切片（回锚失败）"
            if s not in spans or e > spans[s][3]:      # 同条款取更长段
                spans[s] = (seg, art, "article" if art else "window", e)
        ordered = [spans[k] for k in sorted(spans)]
        out[side] = "\n\n".join(seg for seg, _art, _kind, _end in ordered)
        for seg, art, kind, _end in ordered:
            out["segments"].append({"doc_id": doc_id, "article": art or "（窗口）",
                                    "chars": len(seg), "kind": kind})
            if len(seg) > EXCERPT_ARTICLE_CAP:
                out["truncated"] = True
                out["truncation_details"].append({
                    "doc_id": doc_id, "article": art or "（窗口）", "kind": kind,
                    "reason": "article_cap", "chars": len(seg)})
            elif not segment_is_complete(seg, kind):
                # 106146 冻结前完整性校验：条款段句中截断（非句读收尾）
                out["truncated"] = True
                out["truncation_details"].append({
                    "doc_id": doc_id, "article": art or "（窗口）", "kind": kind,
                    "reason": "sentence_cut", "tail_context": seg.rstrip()[-24:]})
    # 权威证据完整保留断言（题面及权威证据不改的发送侧保证）
    assert hop1_ev and hop1_ev in out["a"], f"{spec['task_id']} hop1 证据未入节选 A"
    assert hop2_ev and hop2_ev in out["b"], f"{spec['task_id']} hop2 证据未入节选 B"
    return out
