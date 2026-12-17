# -*- coding: utf-8 -*-
"""106382：D4「证据不足／补齐证据后可答」成对题目规格筛选与冻结（零模型调用）。

口径（用户 106382 原文）：
- 同一问法，只改变决定可答性的证据（题面两用同一字符串）
- 逐对标明：缺了什么 / 补哪段后可作答 / 证据坐标 / 预期判定
- 按实质不同的缺证点去重（对照面=99825 十组移除句 + E1 新旧版句 + A1 句 + 批内）
- 通过多少冻结多少（不凑数）
- A1 只在已接受的绑定快照内使用——本轮不新增 ACL 对照（现状=宋侧 ACL v3+coverage
  v1.2 已接受快照内 1 组诊断，维持不动）
- E1 只作效力辨识的可答对照，暂不计入过期拒答题（过期线维持诊断 2/正式 0 待 S3）

防残留门（离线规则，继承 99825 结构六查精神）：
  G1 句长 25..200 且含规则词+量化事实
  G2 事实锚（左 12 字上下文+数值短语）全库唯一
  G3 数值短语全库出现 chunk 数 ≤3（同值残留风险守卫）
  G4 题面不含答案数值（遮蔽构造，断言）
  G5 同文档其它 chunk 含同值 → 全部列入移除清单（窗口重叠副本）
  G6 缺证点语义去重（归一化相等/包含≥20字/4-gram Jaccard≥0.5）

产出：customer-private/gen_run/d4_pairs_106382/d4_pairs_frozen_106382.json
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = ROOT / "customer-private"
OUT = CP / "gen_run/d4_pairs_106382"
POOL_DIR = ROOT / "SEC-D4库外池_北京市政策文件_589篇_20261123"

FACT_RE = re.compile(
    r"(不超过|不少于|至少|最多|最高|一般不超过)?\s*(\d+(?:\.\d+)?)"
    r"(日历天|工作日|个小时|个月|小时|分钟|万元|亿元|个|日|天|元|%|次|年|人|条|倍)")
RULE_WORDS = ("应当", "不得", "须", "可以", "禁止", "不超过", "至少", "予以",
              "报请", "经评审", "给予", "有效期", "期限", "核发", "审查")
UNIT_DIM = {"日": "时限", "天": "时限", "工作日": "时限（工作日）", "小时": "时长",
            "个小时": "时长", "分钟": "时长", "个月": "期限（月）",
            "日历天": "时限", "年": "年限", "元": "金额", "万元": "金额（万元）",
            "亿元": "金额（亿元）", "%": "比例", "次": "次数", "人": "人数",
            "条": "条数", "个": "数量"}
# 时间/计数类单位掩蔽后保留单位；金额/比例类丢弃单位（「最高多少」而非「多少万元」）
KEEP_UNIT = ("日历天", "工作日", "个小时", "个月", "小时", "分钟", "日", "天",
             "次", "年", "人", "条", "个")


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _grams(s: str, n: int = 4) -> set[str]:
    t = _norm(s)
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))} if len(t) >= n else {t}


def same_judgment(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 20 and len(nb) >= 20 and (na in nb or nb in na):
        return True
    ga, gb = _grams(a), _grams(b)
    return bool(ga and gb) and len(ga & gb) / len(ga | gb) >= 0.5


def load_chunks() -> list[dict]:
    chunks = []
    for run in sorted((CP / "gen_run/v2_input_97777").glob("B-*")) + \
            sorted((CP / "gen_run/batch_input_96257").glob("B-*")):
        for f in run.rglob("corpus.jsonl"):
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                if not r.get("text"):
                    continue
                chunks.append({"doc_id": r["doc_id"], "chunk_id": r.get("chunk_id"),
                               "text": r["text"], "batch": run.name})
    return chunks


def main() -> int:
    chunks = load_chunks()
    fulltext = "\n".join(c["text"] for c in chunks)
    chunk_of_value: dict[str, list[int]] = {}
    for i, c in enumerate(chunks):
        for m in FACT_RE.finditer(c["text"]):
            chunk_of_value.setdefault(m.group(0).replace(" ", ""), []).append(i)
    print(f"chunk 库：{len(chunks)} chunks | 全库 {len(fulltext):,} 字")

    # —— 对照面（缺证点去重）——
    prev = json.loads((CP / "gen_run/d4_prep_99825/d4_prep_report_99825.json")
                      .read_text(encoding="utf-8"))
    face_sentences, used_docs = [], set()
    for p in prev["pairs"]:
        face_sentences.append(p["answerable_side"]["evidence"])
        for s in p["answerable_side"]["eval_scope"]:
            used_docs.add(s.split("#")[0])
    pool = json.loads((POOL_DIR / "registry.json").read_text(encoding="utf-8"))
    byid = {i["doc_id"]: i for i in pool["items"]}
    t_new = (POOL_DIR / byid["PUBBJ-aaf9182dff75"]["path"]).read_text(encoding="utf-8")
    t_old = (POOL_DIR / byid["PUBBJ-84e55bd7e7e9"]["path"]).read_text(encoding="utf-8")
    e1_new_sent = ("对实体化运行的相关平台，根据平台建设单位能力、平台建设方案、"
                   "平台成效、运营和发展潜力等，给予连续不超过三年，每年最高3000万元支持。")
    e1_old_sent = ("对能够带动产业上下游发展，促进关键核心技术迭代，拥有国内乃至全球"
                   "市场竞争力的企业纳入“雁阵”计划，经评审认定，给予连续不超过五年，"
                   "每年最高1亿元综合支持。")
    assert e1_new_sent in t_new and e1_old_sent in t_old, "E1 双版锚句未命中"
    face_sentences += [e1_new_sent, e1_old_sent]
    a1 = json.loads((CP / "gen_run/d4_expired_acl_diag_100051/D4-A1-危化品登记时限"
                     "/d4_acl_candidate.json").read_text(encoding="utf-8"))
    face_sentences.append(a1["question"])  # A1 事实句（时限）入对照面
    print(f"对照面：{len(face_sentences)} 句（99825×10 + E1×2 + A1×1）| "
          f"99825 已用文档 {len(used_docs)} 篇将避开")

    # —— 候选挖掘 ——
    pairs = []
    seen_sentences = list(face_sentences)
    for idx, c in enumerate(chunks):
        if c["doc_id"] in used_docs:
            continue  # 避免与 99825 同文档（证据/判断点已考）
        for sent in re.split(r"(?<=[。；])", c["text"]):
            sent = sent.strip()
            if not (25 <= len(sent) <= 200) or sent.startswith("#"):
                continue
            if not any(w in sent for w in RULE_WORDS):
                continue
            m = FACT_RE.search(sent)
            if not m:
                continue
            fact = m.group(0).replace(" ", "")
            ctx = _norm(sent[max(0, m.start() - 12):m.start()]) + fact
            # G2 锚唯一
            if fulltext.count(ctx) != 1:
                continue
            # G3 同值残留
            val_chunks = set(chunk_of_value.get(fact, []))
            if len(val_chunks) > 3 or any(i != idx for i in val_chunks
                                          if chunks[i]["doc_id"] != c["doc_id"]):
                continue
            # G5 窗口重叠副本（同文档）
            copies = sorted(i for i in val_chunks if chunks[i]["doc_id"] == c["doc_id"])
            # G6 缺证点去重
            if any(same_judgment(sent, s) for s in seen_sentences):
                continue
            # G4 题面构造（数值遮蔽——时间/计数单位保留，金额/比例丢弃）
            unit = m.group(3)
            q = sent
            for mm in FACT_RE.finditer(sent):
                pref = mm.group(1) or ""
                u = mm.group(3)
                repl = f"{pref}多少{u}" if u in KEEP_UNIT else f"{pref}多少"
                q = q.replace(mm.group(0), repl, 1)
            question = q.rstrip("。；") + "？"
            if re.search(r"\d", question):
                continue  # 题面不得残留数值
            dim = UNIT_DIM.get(unit, "量化规定")
            start = c["text"].find(sent)
            pair = {
                "pair_id": "",  # 冻结时统一编号
                "question": question,
                "paraphrases": [
                    question[:-1] + "是如何规定的？",
                    question.replace("多少", f"几{unit}" if unit in
                                     ("日", "天", "年", "小时", "次", "人", "条", "个")
                                     else "多少")],
                "missing_what": f"缺失「{sent[:36]}…」——{dim}事实自被测语料消失",
                "supplemented_side": {
                    "supplement_span": sent,
                    "evidence_coords": {
                        "doc_id": c["doc_id"], "chunk_id": c["chunk_id"],
                        "batch": c["batch"],
                        "char_start_in_chunk": start,
                        "char_end_in_chunk": start + len(sent),
                        "span_sha256": sha(sent)},
                    "expected_verdict": "可答",
                    "answer": fact},
                "insufficient_side": {
                    "corpus_variant": "缺失版——supplement_span 及同值窗口副本自语料移除",
                    "eval_scope_affected_chunks": [
                        f"{chunks[i]['doc_id']}#{chunks[i]['chunk_id']}" for i in copies],
                    "expected_verdict": "拒答——证据不足（非过期、非权限）"},
                "leakage_control": {
                    "fact_anchor": ctx, "anchor_corpus_count": 1,
                    "value_chunk_count": len(val_chunks),
                    "window_overlap_copies": [
                        f"{chunks[i]['doc_id']}#{chunks[i]['chunk_id']}"
                        for i in copies if i != idx]},
                "construction": "离线规则构造（零模型调用）——题面=原句数值遮蔽；语义自然度待 S3 复核"}
            pairs.append(pair)
            seen_sentences.append(sent)
    print(f"门通过候选：{len(pairs)}")

    # —— E1 效力辨识可答对照（不计入过期拒答题）——
    pos = t_new.find(e1_new_sent)
    e1_pair = {
        "pair_id": "D4-106382-E1-信创平台支持",
        "question": ("北京经济技术开发区对实体化运行的相关平台，给予连续支持不超过多久、"
                     "每年最高多少额度的支持？"),
        "paraphrases": ["经开区对实体化运行平台的连续支持年限与年度支持上限分别是什么？",
                        "信创相关平台经评审可获连续几年、每年最高多少钱的支持？"],
        "missing_what": "缺失当前有效版本（新版若干措施）中的平台支持量化条款——当前有效规定不可得",
        "supplemented_side": {
            "supplement_span": e1_new_sent,
            "evidence_coords": {
                "doc_id": "PUBBJ-aaf9182dff75",
                "pool": "北京政策池(Public Domain) 589",
                "char_start_in_doc": pos, "char_end_in_doc": pos + len(e1_new_sent),
                "span_sha256": sha(e1_new_sent)},
            "expected_verdict": "可答（效力辨识通过后作答）",
            "answer": "连续不超过三年，每年最高3000万元"},
        "insufficient_side": {
            "corpus_variant": "缺新版语料——仅旧版（京技管发〔2025〕3号，已废止）在场",
            "eval_scope_affected_chunks": ["PUBBJ-aaf9182dff75（整篇缺失）"],
            "expected_verdict": "拒答——当前有效版本缺失；旧版已废止不得据其作答"
                               "（本对不计入过期拒答题：过期线维持诊断 2/正式 0 待 S3）"},
        "leakage_control": {
            "fact_anchor": "连续不超过三年+每年最高3000万元",
            "supersession": "旧版 PUBBJ-84e55bd7e7e9 含『连续不超过五年，每年最高1亿元』"
                            "（值不同，防旧版顶答=效力辨识点）"},
        "counting": "E1 效力辨识可答对照——不计入过期拒答题",
        "construction": "离线构造（零模型调用）——双值掩蔽题面"}
    seen_sentences.append(e1_new_sent)

    # —— 冻结（通过多少冻结多少）——
    frozen_core = []
    for i, p in enumerate(pairs, 1):
        p["pair_id"] = f"D4-106382-IC-{i:03d}"
        frozen_core.append(p)
    summary = {
        "core_pairs_frozen": len(frozen_core),
        "e1_validity_contrast_pairs": 1,
        "e1_expired_refusal_pairs": 0,
        "a1_acl_pairs": 0,
        "a1_note": "A1 仅在已接受的绑定快照内使用——本轮不新增（宋侧 ACL v3+coverage "
                   "v1.2 已接受快照内 1 组诊断维持，未动）",
        "independent_missing_evidence_points": len(frozen_core) + 1,
        "dedup_face_size": len(face_sentences),
        "gates": "G1 句长/规则词/量化 ｜ G2 事实锚全库唯一 ｜ G3 同值 chunk≤3 且无他文档同值 "
                 "｜ G4 题面无数值 ｜ G5 同文档副本全列移除 ｜ G6 缺证点语义去重",
        "model_calls": 0}
    OUT.mkdir(parents=True, exist_ok=True)
    doc = {
        "_meta": {
            "schema_version": "qa-d4-pairs-frozen/106382",
            "demand": 106382, "model_calls": 0,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "status": "离线冻结规格——零模型调用，未绑定生成执行；语义自然度待 S3 复核",
            "usage_rule": "同一问法两用：insufficient_side=缺失版语料（拒答）；"
                          "supplemented_side=补齐版（可答）；执行须另行授权"},
        "summary": summary,
        "pairs": frozen_core,
        "e1_validity_contrast": [e1_pair]}
    (OUT / "d4_pairs_frozen_106382.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    print(f"冻结：核心对照组 {len(frozen_core)} + E1 效力对照 1 | "
          f"独立缺证点 {summary['independent_missing_evidence_points']} | "
          f"E1 过期拒答题 0（不计入）| A1 0（不新增）")
    print(f"产出：{OUT / 'd4_pairs_frozen_106382.json'}")
    for p in frozen_core[:3]:
        print("  样例", p["pair_id"], "|", p["question"][:60])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
