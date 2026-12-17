# -*- coding: utf-8 -*-
"""110869：QA-D1 出题与交付批次门（零模型调用的离线门）。

依据 S3 第一批整批核验（13169/13170/13171）落地四组修复：

G1 要点-证据块绑定（0117 反例：原文全文有依据、实际选块漏关键段必拦截）
G2 金标回指与文档版本绑定（0245 反例：S3 本地版本差 → 我方以现行版正文
   +doc_id/sha256/字数随批）
G3 长文档验证切分（691>512 限制：按要点切分保留上下文；任何要点未实际
   进入 NLI 的题不得计双验通过——BLOCKER，绝不静默跳过；0340 回归）
G4 收件字段门（domain/scenario/difficulty/relevance_grades 不得空缺
   或猜填；difficulty 启发式须标非人工）
G5 题面与查重（简洁性/重复问法/要点超题面/批内+历史 kp 去重）

G6/G7（111008 增补）：
G6 交付格式门（13202 §3）：trace_chunks 每块带非空 doc_id 且 ∈ gold_doc_ids；
   单题 JSON 显式 gold_doc_ids。
G7 措辞复核门：R1 否定/例外句式、R2 立法元数据、R3 措辞距离、R4 括注无据
   ——复核级：触发即阻断交付，逐点处置留痕后放行。

反向验证稳定性（0085/0116/0245）：first_run 与 retests 分开记录、互不
覆盖（reverse_stability_record）；单次 vs 重采样口径只报告不定规则。

入口：
  run_batch_gates(cases, corpus, history_kp_keys) -> {
    per_case: {case_id: {g1..g5 verdicts, blockers, warnings}},
    summary, ready_count}
cases 每条：{case_id, question, points:[{point, unit_ids, chunk_texts:
  [str]]], gold_spans:[{doc_id, span}], docs:{doc_id: text},
  fields:{domain, scenario, difficulty, difficulty_is_heuristic,
  relevance_grades, created_at}, kp_extra}

本模块为 S2 分支重建件（111257）：与 feat/dateset_pipeline 线 514a1cb/bd255f0
行为一致（G1-G7 逐字重建，含 0085/0116 正例误伤修复与 0117 fulltext 判据）。
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter

NUM = re.compile(r"\d+(?:\.\d+)?")
TOKEN_PER_CHAR = 1.633   # 99433/105312 D3 批口径
NLI_TOKEN_LIMIT = 512   # S3 反馈 691>512 序列长度限制
BIGRAM_JACCARD = 0.80   # 重复问法阈值
Q_MAX_CHARS = 150       # 题面简洁性上限（超长给 warning）


def n2(t: str) -> str:
    return re.sub(r"[\s*_#>|]+", "", t or "")


def est_tokens(text: str) -> int:
    return math.ceil(len(text or "") / TOKEN_PER_CHAR)


def sha_b(b) -> str:
    return hashlib.sha256(b if isinstance(b, bytes) else str(b)
                          .encode("utf-8")).hexdigest()


# ---------------- G1 要点-证据块绑定 ----------------
ASCII_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}")


def _content_tokens(point: str) -> list[str]:
    """要点内容成分：CJK 密集 4-gram（步长 1）+ ASCII 词（≥4 字符）。"""
    a = n2(point)
    toks = [a[i:i + 4] for i in range(max(1, len(a) - 3))] if len(a) >= 4 \
        else ([a] if a else [])
    toks += [w for w in ASCII_WORD.findall(point) if len(w) >= 4]
    return toks or ([a] if a else [])


def _coverage_ratio(point: str, haystack_norm: str) -> float:
    toks = _content_tokens(point)
    if not toks:
        return 0.0
    hit = sum(1 for t in toks if t in haystack_norm)
    return hit / len(toks)


def _point_bound(point: str, join_c: str) -> tuple[bool, str]:
    """绑定判据：verbatim 探针 或 内容成分覆盖 ≥0.6。"""
    a = n2(point)
    probe = a[:12] if len(a) >= 12 else a
    if probe and probe in join_c:
        return True, "verbatim"
    ratio = _coverage_ratio(point, join_c)
    if ratio >= 0.6:
        return True, f"content:{ratio:.2f}"
    return False, f"miss:{ratio:.2f}"


def g1_point_chunk_binding(case: dict) -> dict:
    """每条要点须绑定实际验证用证据块（不能仅全文可寻）。

    覆盖判据（要点→选块并集）：verbatim 12 字探针，或内容成分
    （CJK 4-gram 步长 1 + ASCII 词）覆盖 ≥0.6。
    fulltext_hit=全文可寻（成分/数值在全文）而选块不可寻 → 拦截
    （0117 形态：版本链段未入选块）；两者皆不可寻 → 同码拦截。
    """
    chunks = case.get("chunk_texts") or []
    join_c = n2("".join(chunks))
    join_f = n2(case.get("fulltext", ""))
    rows, blockers = [], []
    for i, p in enumerate(case.get("points") or []):
        text = p["point"]
        # 新包必须携带实际选块映射。逐点只查已声明的单元，不能从其它选块
        # 或全文借命中；没有映射的旧版审计保留旧口径，不假装已经逐点核对。
        ids = p.get("unit_ids")
        unit_map = case.get("unit_map")
        if unit_map is None:
            bound, how = _point_bound(text, join_c)
        elif not isinstance(ids, list) or not ids or not all(
            isinstance(uid, str) and uid in unit_map and unit_map[uid] in chunks
            for uid in ids
        ):
            bound, how = False, "invalid_selected_unit_binding"
        else:
            bound, how = _point_bound(text, n2("".join(unit_map[uid] for uid in ids)))
        nums = set(x for x in NUM.findall(text) if len(x) >= 2)
        if join_f:
            bound_f, _ = _point_bound(text, join_f)
            nums_f = bool(nums) and nums <= set(NUM.findall(join_f))
            in_f = bound_f or nums_f
        else:
            in_f = False
        if not bound:
            code = ("EVIDENCE_POINT_UNBOUND:fulltext_hit"
                    if in_f else "EVIDENCE_POINT_UNBOUND")
            blockers.append(f"G1[{i}]:{code}")
        rows.append({"point": text, "unit_ids": p.get("unit_ids"),
                     "bound_to_chunk": bound, "binding": how,
                     "fulltext_only": bool(in_f and not bound)})
    return {"gate": "G1", "rows": rows, "blockers": blockers,
            "pass": not blockers}


# ---------------- G2 金标回指与版本绑定 ----------------
def g2_span_anchor(case: dict) -> dict:
    docs = case.get("docs") or {}
    spans = case.get("gold_spans") or []
    blockers, warns = [], []
    rows = []
    for i, s in enumerate(spans):
        did, sp = s["doc_id"], s["span"]
        anchored = n2(sp) in n2(docs.get(did, ""))
        if not anchored:
            blockers.append(f"G2[{i}]:SPAN_NOT_ANCHORED@{did}")
        rows.append({"doc_id": did, "anchored": anchored})
    for did in case.get("doc_ids") or []:
        if did not in docs:
            blockers.append(f"G2:DOC_MISSING:{did}")
    versions = [{"doc_id": d, "corpus": "109196 现行版（S1_POOL_CURRENT）",
                 "sha256": sha_b(docs[d]), "chars": len(docs[d])}
                for d in (case.get("doc_ids") or []) if d in docs]
    return {"gate": "G2", "rows": rows, "doc_versions": versions,
            "blockers": blockers, "pass": not blockers}


# ---------------- G3 长文档验证切分 ----------------
def g3_long_doc_split(case: dict) -> dict:
    """按要点切分保留上下文；切分后任何要点无 ≤limit 块 → BLOCKER。

    BLOCKER（NOT_NLI_VERIFIABLE）意味着该题不得计双验通过；绝不静默
    跳过。块 = 绑定选块原样（≤limit）或按要点窗口切分（句子边界对齐，
    含 ±80 字上下文）。
    """
    plans, blockers = [], []
    chunks = case.get("chunk_texts") or []
    for i, p in enumerate(case.get("points") or []):
        bound = [c for c in chunks if _point_in_block(p["point"], c)]
        if not bound:
            blockers.append(f"G3[{i}]:NO_BOUND_BLOCK")
            plans.append({"point": p["point"], "blocks": [],
                          "status": "BLOCKER"})
            continue
        blocks = []
        for b in bound:
            if est_tokens(b) <= NLI_TOKEN_LIMIT:
                blocks.append({"unit": _unit_of(case, b), "tokens":
                               est_tokens(b), "text_len": len(b),
                               "kind": "as_is"})
                continue
            for w in _split_by_point(b, p["point"]):
                if est_tokens(w) <= NLI_TOKEN_LIMIT:
                    blocks.append({"unit": _unit_of(case, b),
                                   "tokens": est_tokens(w),
                                   "text_len": len(w), "kind": "split"})
        if not any(x["kind"] == "as_is" for x in blocks) and not blocks:
            blockers.append(f"G3[{i}]:SPLIT_EXCEEDS_LIMIT")
        plans.append({"point": p["point"], "blocks": blocks,
                      "status": "OK" if blocks else "BLOCKER"})
    return {"gate": "G3", "plans": plans, "blockers": blockers,
            "pass": not blockers}


def _point_in_block(point: str, block: str) -> bool:
    bound, _ = _point_bound(point, n2(block))
    return bound


def _unit_of(case: dict, block: str) -> str:
    for u, t in (case.get("unit_map") or {}).items():
        if t == block:
            return u
    return ""


def _split_by_point(block: str, point: str) -> list[str]:
    """按要点数值/关键词锚在块内切出 ≤limit 窗口（含 ±80 字上下文）。"""
    out = []
    b = block
    a = n2(point)
    anchors = [x for x in NUM.findall(point) if len(x) >= 2][:6] or \
        [a[:6]] if a else []
    hits = [b.find(x) for x in anchors if x and b.find(x) >= 0]
    if not hits:
        return [b[: int(NLI_TOKEN_LIMIT * TOKEN_PER_CHAR)]]
    lo = max(0, min(hits) - 80)
    hi = min(len(b), max(hits) + int(NLI_TOKEN_LIMIT * TOKEN_PER_CHAR) * 0.6)
    out.append(b[lo:int(hi)])
    return out


# ---------------- G4 收件字段门 ----------------
def g4_fields(case: dict) -> dict:
    f = case.get("fields") or {}
    blockers, warns = [], []
    for k in ("domain", "scenario", "difficulty", "relevance_grades",
              "created_at"):
        if not f.get(k):
            blockers.append(f"G4:{k.upper()}_ABSENT")
    if f.get("difficulty") and not f.get("difficulty_is_heuristic"):
        warns.append("G4:DIFFICULTY_NOT_MARKED_HEURISTIC")
    if f.get("relevance_grades") and not _rg_complete(f["relevance_grades"]):
        blockers.append("G4:RELEVANCE_GRADES_INCOMPLETE")
    if f.get("created_at") and not re.search(
            r"[+-]\d{2}:\d{2}$|Z$", f["created_at"]):
        blockers.append("G4:CREATED_AT_NO_TZ")
    return {"gate": "G4", "blockers": blockers, "warnings": warns,
            "pass": not blockers}


def _rg_complete(rg) -> bool:
    if not isinstance(rg, list) or not rg:
        return False
    return all(e.get("doc_id") and e.get("grade") is not None
               for e in rg if isinstance(e, dict)) and \
        any(isinstance(e, dict) for e in rg)


# ---------------- G5 题面与查重 ----------------
def _bigrams(t: str) -> set:
    a = n2(t)
    return {a[i:i + 2] for i in range(len(a) - 1)} or {a}


def g5_surface(case: dict, batch_others: list[dict],
               history_kp_keys: set) -> dict:
    q = case.get("question") or ""
    warns, blockers = [], []
    if len(q) > Q_MAX_CHARS:
        warns.append(f"G5:Q_TOO_LONG:{len(q)}")
    qb = _bigrams(q)
    for other in batch_others:
        if other["case_id"] == case["case_id"]:
            continue
        ob = _bigrams(other.get("question") or "")
        j = len(qb & ob) / len(qb | ob) if qb | ob else 0.0
        if j >= BIGRAM_JACCARD:
            blockers.append(f"G5:DUPLICATE_QUESTION:{other['case_id']}"
                            f":{j:.2f}")
    nums_q = set(x for x in NUM.findall(q) if len(x) >= 2)
    # 111257：证据数字集合取自**原始拼接**（非 n2 归一化）——n2 剥离表格
    # 管道符/空白会把相邻单元格数字并串（"| 338.40 | 535.40 |" →
    # "338.40535.40"），NUM 无法再分离出 338.40/535.40，造成假阳性
    # POINT_NUM_OUTSIDE_QUESTION_EVIDENCE（0360/0364 实证）。原始文本中
    # 管道符/空白天然充当数字边界。
    ev_all = "".join(case.get("chunk_texts") or [])
    for i, p in enumerate(case.get("points") or []):
        pn = set(x for x in NUM.findall(p["point"]) if len(x) >= 2)
        ev = nums_q | set(NUM.findall(ev_all))
        off = sorted(pn - ev)
        if off:
            blockers.append(f"G5[{i}]:POINT_NUM_OUTSIDE_QUESTION_EVIDENCE:"
                            f"{off[:6]}")
    key = case.get("kp_key")
    if key and key in history_kp_keys:
        blockers.append("G5:KP_COLLIDE_HISTORY")
    return {"gate": "G5", "blockers": blockers, "warnings": warns,
            "pass": not blockers}


# ---------------- 反向稳定性记录（不覆盖） ----------------
def reverse_stability_record(first_run: dict, retests: list[dict]) -> dict:
    """分开记录生成作答与比对；first_run 与 retests 并列留痕、不覆盖。

    first_run: {answer_text, coverage, contradicts, pointwise}
    retests:   [{run, answer_text(optional), coverage, contradicts}]
    """
    return {"recording_rule": "first_run 与 retests 并列留痕；复测不覆盖"
                              "首轮；单次/重采样口径未定（待确认，未写入规则）",
            "first_run": first_run, "retests": retests}


# ---------------- 批次门 ----------------
def run_batch_gates(cases: list[dict], corpus_docs: dict[str, str],
                    history_kp_keys: set | None = None) -> dict:
    history_kp_keys = history_kp_keys or set()
    per, ready = {}, []
    for idx, c in enumerate(cases):
        c = dict(c)
        c.setdefault("docs", {d: corpus_docs.get(d, "") for d in
                              c.get("doc_ids") or []})
        g1 = g1_point_chunk_binding(c)
        g2 = g2_span_anchor(c)
        g3 = g3_long_doc_split(c)
        g4 = g4_fields(c)
        g5 = g5_surface(c, cases, history_kp_keys)
        blockers = g1["blockers"] + g2["blockers"] + g3["blockers"] + \
            g4["blockers"] + g5["blockers"]
        verdict = {"case_id": c["case_id"], "g1": g1, "g2": g2, "g3": g3,
                   "g4": g4, "g5": g5, "blockers": blockers,
                   "ready": not blockers}
        if verdict["ready"]:
            ready.append(c["case_id"])
        per[c["case_id"]] = verdict
    return {"per_case": per, "summary": {
        "total": len(cases), "ready": len(ready), "ready_ids": ready,
        "blocked": {k: v["blockers"] for k, v in per.items() if
                    v["blockers"]}, }, }


# ---------------- G6/G7（111008 增补：格式门与措辞复核门） ----------------
NEG_MARK = re.compile(r"不含|不得|不予|除外|不进行|无需|之外")
META_MARK = re.compile(r"于\d{4}年\d{1,2}月\d{1,2}日.{0,30}(通过|修订|施行)"
                       r"|制定本(细则|条例|办法|规程)"
                       r"|自\d{4}年\d{1,2}月\d{1,2}日起施行")
ANNOT = re.compile(r"（[^）]{2,}）")


def g6_delivery_format(case: dict) -> dict:
    """交付格式门（硬拦，13202 §3）：

    - trace_chunks 每块必须带非空 doc_id，且 ∈ gold_doc_ids；
    - 单题 JSON 必须显式包含 gold_doc_ids（非空列表）。
    """
    blockers = []
    gdi = case.get("gold_doc_ids")
    if not isinstance(gdi, list) or not gdi:
        blockers.append("G6:GOLD_DOC_IDS_ABSENT")
    for i, c in enumerate(case.get("trace_chunks") or []):
        did = c.get("doc_id") if isinstance(c, dict) else None
        if not did:
            blockers.append(f"G6[{i}]:CHUNK_DOC_ID_ABSENT")
        elif gdi and did not in gdi:
            blockers.append(f"G6[{i}]:CHUNK_DOC_ID_FOREIGN:{did}")
    return {"gate": "G6", "blockers": blockers, "pass": not blockers}


def g7_reword_review(case: dict) -> dict:
    """措辞复核门（111008：拦第二批暴露的生成质量问题）。

    触发即列入强制复核（阻断交付，逐点给出处置：改写直引/题面收窄/
    人工放行留痕）：
      R1 否定/例外句式要点（NLI 对否定句蕴含分数低——0275/0276/0284/
         0295/0338 实证）；
      R2 立法元数据要点（日期通过/施行/制定本X——0117/0324/0327/0328/
         0331 实证）；
      R3 非逐字且内容覆盖 <0.8（措辞距离——0284/0328/0331 实证）；
      R4 括注成分不在证据内（别名/推断性括注——0290 实证）。
    正例保护：34 通过题中 5 题会触发——按复核级处理（人工放行留痕后
    可交付），不硬杀。
    """
    chunks = case.get("chunk_texts") or []
    join_c = n2("".join(chunks))
    review = []
    for i, p in enumerate(case.get("points") or []):
        t = p["point"]
        if NEG_MARK.search(t):
            review.append(f"G7[{i}]:R1_NEGATION_EXCEPTION")
        if META_MARK.search(t):
            review.append(f"G7[{i}]:R2_LEGAL_METADATA")
        a = n2(t)
        probe = a[:12] if len(a) >= 12 else a
        if not (probe and probe in join_c) and \
                _coverage_ratio(t, join_c) < 0.8:
            review.append(f"G7[{i}]:R3_WORDING_DISTANCE")
        for b in ANNOT.finditer(t):
            if n2(b.group(0)) not in join_c:
                review.append(f"G7[{i}]:R4_ANNOTATION_UNEVIDENCED")
                break
    return {"gate": "G7", "review": review, "pass": not review,
            "semantics": "REVIEW（复核级）：触发即阻断交付，逐点处置留痕"
                         "（改写/收窄/人工放行）后可放行"}
