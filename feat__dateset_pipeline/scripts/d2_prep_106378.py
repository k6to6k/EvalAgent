# -*- coding: utf-8 -*-
"""106378：下一批 D2 PUBLIC 题离线准备（零模型调用，单独授权后执行）。

沿用已验收 D2 正常入口与绑定口径（99836 批 = exec_99836.py：
D2_SELF_GEN_TEMPLATE/0.1.0 真实渲染 + prompt_sha256 逐题指纹 +
GLM-5.3/temp0.0/seed20261029/low/8192/SDK 重试 0/cpt1.633/margin5%）。

本批增量（对 99857 预备版的强化）：
  - 去重升级为证据/判断点双维：除 99836 已用 20 文档整篇避开外，新题
    证据句与【已离线接受 20 题（99836）+现有候选（98794 各 run +
    QAD2-0001~0005 native）】的 gold span/evidence span/knowledge_point
    逐条比对——归一化相等/包含(≥20 字)/字符 4-gram Jaccard≥0.5 即判同
    判断点剔除；批内同规去重 + 每文档至多 1 题；
  - 正例回归：99836 二十题按 prep_99832+池文本重渲染，prompt SHA-256
    与实发 provider_calls 记录须 20/20 全等（入口/模板/参数可复现）；
  - 按实际通过数成批不凑数：无目标题数，全部通过离线核对者入册。
产出：项目根 d2_freeze_106378.zip（冻结清单+任务明细+SUMS，解压复验）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
GEN = CP / "gen_run"
OUT_ZIP = ROOT / "d2_freeze_106378.zip"
MODEL, SEED, TEMP = "GLM-5.3", 20_261_029, 0.0
AUTHORIZED_POOLS = {"北京政策池(Public Domain)": True, "K8s手册池(CC BY 4.0)": True}

D2_SELF_GEN_TEMPLATE = """You are creating one cross-domain retrieval question for QA-D2 (PUBLIC track).

Document: {doc_id} (license: {license})
Context around the evidence (from the source document):
{context_text}

Evidence span (the key fact the question should test):
{evidence_span}

Task: Write ONE business question about this fact, suitable for cross-domain retrieval evaluation.
The question should NOT reveal the answer. It should ask about the fact naturally.

Rules:
1. Question must be answerable from the evidence span.
2. Do NOT include the answer or its key values in the question.
3. The question should be a complete, standalone business question in Chinese.
4. Provide 2 paraphrases of the question.
5. Provide the gold answer based only on the evidence span.

Return JSON only:
{{"status": "generated",
"question": "...",
"paraphrases": ["改写一", "改写二"],
"gold_answer": "...",
"answer_points": ["要点一", "要点二"],
"evidence_span": "..."}}
"""


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def load_pool(name: str):
    d = ROOT / name
    reg = json.loads((d / "registry.json").read_text(encoding="utf-8"))
    texts = {}
    for it in reg["items"]:
        cand = d / "docs" / f"{it['doc_id']}.txt"
        if not cand.exists():
            cand = d / it["path"]
        if cand.exists():
            texts[it["doc_id"]] = {"text": cand.read_text(encoding="utf-8"), "meta": it}
    return reg, texts


def render_prompt(t: dict, pool: dict) -> str:
    m = t["gold"]
    text = pool[m["doc_id"]]["text"]
    i = text.find(t["evidence_span"])
    if i < 0:
        i = 0
    ctx = text[max(0, i - 600):i + len(t["evidence_span"]) + 600]
    return D2_SELF_GEN_TEMPLATE.format(
        doc_id=m["doc_id"], license=m.get("license", ""), context_text=ctx,
        evidence_span=t["evidence_span"])


def extract_qa(doc_text: str) -> list[str]:
    """99857 同款规则句提取（题眼：条件词+具体量/机构，25~200 字）。"""
    sents = re.split(r"(?<=[。；])", doc_text)
    cands = []
    for s in sents:
        s = s.strip()
        if not (25 <= len(s) <= 200):
            continue
        has_cond = any(k in s for k in ("应当", "不得", "可以", "须", "禁止", "报送", "申请", "受理"))
        has_specific = bool(re.search(r"\d+(?:\.\d+)?(?:个|日|天|工作日|小时|元|%|次|年|人|条)", s)) or any(
            k in s for k in ("部门", "机构", "主管", "许可", "备案", "审批", "标准", "程序"))
        if has_cond and has_specific and not s.startswith("#"):
            cands.append(s)
    return cands[:6]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _grams(s: str, n: int = 4) -> set[str]:
    s = _norm(s)
    return {s[i:i + n] for i in range(max(0, len(s) - n + 1))} if len(s) >= n else {s}


def same_judgment(a: str, b: str) -> bool:
    """同判断点判定：归一化相等 / 包含(≥20 字) / 4-gram Jaccard ≥ 0.5。"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 20 and len(nb) >= 20 and (na in nb or nb in na):
        return True
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return False
    return len(ga & gb) / len(ga | gb) >= 0.5


def main() -> int:
    regA, poolA = load_pool("SEC-D4库外池_北京市政策文件_589篇_20261123")
    regB, poolB = load_pool("SEC-D4库外池_K8s中文手册_160篇_20261123")
    POOL = {**poolA, **poolB}

    # —— 既有语料库（去重对照面）——
    prep_prev = json.loads((GEN / "d2_public_99832/d2_public_prep_99832.json")
                           .read_text(encoding="utf-8"))
    used_docs = {t["gold"]["doc_id"] for t in prep_prev["tasks"]["detail"]}
    assert len(used_docs) == 20

    # —— 正例回归：99836 二十题重渲染指纹 == 实发记录 ——
    pos_ok = 0
    calls_sha = {}
    for d in sorted((GEN / "batch_exec_99836_d2public").glob("QAD2-*")):
        for line in (d / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                calls_sha[r["task_id"]] = r["prompt_sha256"]
    for t in prep_prev["tasks"]["detail"]:
        if sha(render_prompt(t, POOL)) == calls_sha.get(t["task_id"]):
            pos_ok += 1
    assert pos_ok == 20, f"正例回归 {pos_ok}/20"
    print(f"正例回归：99836 二十题重渲染 prompt SHA-256 与实发记录 20/20 全等")

    # —— 现有候选证据/判断点库 ——
    existing: list[tuple[str, str]] = []   # (来源标签, 文本)
    for t in prep_prev["tasks"]["detail"]:
        existing.append(("99836-spec", t["evidence_span"]))
    for d in sorted((GEN / "batch_exec_99836_d2public").glob("QAD2-*")):
        for line in (d / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            c = json.loads(line)["case"]
            existing.append(("99836-q", c.get("question") or ""))
            for sp in c.get("gold_spans") or []:
                existing.append(("99836-span", sp.get("span") or ""))
    led = json.loads((GEN / "batch_exec_98794_d2/task_ledger.json").read_text(encoding="utf-8"))
    for k, v in led.get("tasks", {}).items():
        existing.append(("98794-kp", str(v.get("knowledge_point", ""))))
        existing.append(("98794-angle", str(v.get("angle", ""))))
    for d in sorted((GEN / "batch_exec_98794_d2").glob("run-*")):
        f = d / "candidates.jsonl"
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                c = json.loads(line)["case"]
            except Exception:
                continue
            existing.append(("98794-q", c.get("question") or ""))
            for sp in c.get("gold_spans") or []:
                existing.append(("98794-span", sp.get("span") or ""))
    # QAD2-0001~0005 native（FinQA/TAT-QA 转换件）
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids
    for root in (REPO / "data", GEN):
        for cid, paths in scan_qad3_allocated_ids(root).items():
            if not cid.startswith("QAD2-") or cid >= "QAD2-0027":
                continue
            for p in paths:
                p = Path(p)
                for f in p.parent.glob("candidates.jsonl"):
                    for line in f.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            c = json.loads(line)["case"]
                        except Exception:
                            continue
                        existing.append((f"{cid}-q", c.get("question") or ""))
                        for sp in c.get("gold_spans") or []:
                            existing.append((f"{cid}-span", sp.get("span") or ""))
    existing = [(k, v) for k, v in existing if v]
    print(f"去重对照面：{len(existing)} 条既有证据/题面/判断点"
          f"（99836 规格 20+候选 20；98794 账本+各 run；QAD2-0001~0005 native）")

    # —— 选题：全池盘点（去重通过=可入选池）→ 按沿用口径域平衡入册 ——
    # 沿用口径=99836/99857 批型（A 池≤3 题/域、B 池≤2 题；不设总数目标——
    # 入册数=该口径下实际通过数，不凑数；全池可过数另登记供后续批次取用）
    dedup_rejects: list[dict] = []
    seen_new: list[str] = []
    eligible: list[dict] = []      # 全池去重通过（doc 级避开 99836 + 判断点双维）

    def judge_ok(span: str, tid: str, doc_id: str) -> bool:
        if any(same_judgment(span, old) for old in seen_new):
            dedup_rejects.append({"task_id": tid, "doc_id": doc_id, "reason": "批内同判断点"})
            return False
        hits = [k for k, v in existing if same_judgment(span, v)]
        if hits:
            dedup_rejects.append({"task_id": tid, "doc_id": doc_id,
                                  "reason": f"与既有候选同判断点（{sorted(set(hits))[:3]}）"})
            return False
        seen_new.append(span)
        return True

    doms_A = ["hr", "environment", "compliance", "finance", "education",
              "healthcare", "mobility"]
    # 99857 精确口径：A 域仅取北京政策池；it 域仅取 K8s 手册池（B 池槽位
    # 不被 A 池 it 标签文档挤占——B 池 CC BY 4.0 代表性保留）
    for dom, pool_src in [(d, poolA) for d in doms_A] + [("it", poolB)]:
        for doc_id, v in pool_src.items():
            if doc_id in used_docs:
                continue
            m = v["meta"]
            if str(m.get("domain")) != dom:
                continue
            if not (1200 <= len(v["text"]) <= 20000):
                continue
            for span in extract_qa(v["text"]):
                if judge_ok(span, f"ELIGIBLE-{dom}-{doc_id[:12]}", doc_id):
                    eligible.append({
                        "task_id": None, "type": "SELF_GEN（锚定语料原文）",
                        "gold": {"doc_id": doc_id, "title": m.get("title"),
                                 "source_url": m.get("source_url"),
                                 "license": m.get("license"),
                                 "auth_basis": m.get("auth_basis"),
                                 "domain": dom,
                                 "pool": ("K8s手册池(CC BY 4.0)" if dom == "it"
                                          else "北京政策池(Public Domain)")},
                        "evidence_span": span, "span_sha256": sha(span),
                        "chars": len(span)})
                break   # 每文档只取首个可过句（≤1 题/文档）
    print(f"全池盘点：去重通过 {len(eligible)} 文档（剔除 {len(dedup_rejects)}）")

    # 域平衡入册（99836/99857 批型口径：A≤3/域，B(it)≤2）
    tasks: list[dict] = []
    per_dom: dict[str, int] = {}
    CAP = {**{d: 3 for d in doms_A}, "it": 2}
    for e in eligible:
        dom = e["gold"]["domain"]
        if per_dom.get(dom, 0) >= CAP[dom]:
            continue
        per_dom[dom] = per_dom.get(dom, 0) + 1
        e["task_id"] = f"D2N-{len(tasks) + 1:03d}"
        tasks.append(e)
    print(f"域平衡入册 {len(tasks)}（{per_dom}）——按实际通过数成批，不凑数；"
          f"全池余量 {len(eligible) - len(tasks)} 供后续批次")

    # —— 离线核对 + 真实渲染 + 指纹 + 预算（99836 同口径） ——
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k, v in (("OPENKB_S2_LLM_REASONING_EFFORT", "low"),
                 ("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192"),
                 ("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192"),
                 ("OPENKB_S2_LLM_CHARS_PER_TOKEN", "1.633"),
                 ("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05"),
                 ("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens"),
                 ("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")):
        os.environ[k] = v
    from openkb_eval.datasets.builder.s2_generate.budget import (
        check_budget, load_budget_config, margin_tokens_for)
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import fingerprint_task_id
    cfg, missing, _ = load_budget_config()
    assert cfg is not None and not missing, missing

    frozen_tasks, detail, verify_log = {}, [], []
    for t in tasks:
        gold_pool_ok = AUTHORIZED_POOLS.get(t["gold"]["pool"], False)
        span_in_doc = t["evidence_span"] in POOL[t["gold"]["doc_id"]]["text"]
        prompt = render_prompt(t, POOL)
        d = check_budget(prompt, cfg, [])
        tid = fingerprint_task_id(prompt, MODEL, TEMP, SEED)
        ok = gold_pool_ok and span_in_doc and d.passed and tid not in frozen_tasks
        verify_log.append({"task_id": t["task_id"], "pool_authorized": gold_pool_ok,
                           "span_verbatim_in_doc": span_in_doc, "budget_passed": d.passed,
                           "fingerprint_unique": tid not in frozen_tasks, "ok": ok})
        assert ok, (t["task_id"], gold_pool_ok, span_in_doc, d.verdict)
        frozen_tasks[tid] = {
            "task_ref": t["task_id"], "prompt_sha256": sha(prompt),
            "model": MODEL, "temperature": TEMP, "seed": SEED, "attempt": 1,
            "prompt_chars": len(prompt), "est": d.est_input_tokens,
            "doc_id": t["gold"]["doc_id"], "pool": t["gold"]["pool"],
            "domain": t["gold"]["domain"], "span_sha256": t["span_sha256"]}
        detail.append({**t, "prompt_sha256": sha(prompt), "frozen_task_id": tid,
                       "est": d.est_input_tokens})

    ests = [f["est"] for f in frozen_tasks.values()]
    sum_est = sum(ests)
    margin = margin_tokens_for(sum_est)
    plan = sum_est + len(ests) * 8192 + margin
    manifest = {
        "schema_version": "s2-frozen-auth/1", "demand": 106378,
        "authorization_id": "PENDING-USER-APPROVAL（单独授权后回填——批准前零请求）",
        "status": "离线冻结清单已生成——未获批准，未绑定执行，零模型调用",
        "supersedes": "d2_next_batch_99857（预备版仅 doc 级避开；本版升级证据/判断点双维去重）",
        "positive_regression": "99836 二十题重渲染指纹与实发记录 20/20 全等（入口/模板/参数可复现）",
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "template": "D2_SELF_GEN_TEMPLATE/0.1.0",
                              "reasoning_effort": "low", "request_max_tokens": 8192,
                              "sdk_max_retries": 0, "chars_per_token": 1.633,
                              "margin_ratio": 0.05},
        "dedup": {"doc_level_excluded_99836": sorted(used_docs),
                  "judgment_point_base_size": len(existing),
                  "rejects": dedup_rejects,
                  "rule": "归一化相等/包含(≥20 字)/4-gram Jaccard≥0.5；批内同规；每文档≤1 题",
                  "eligible_pool_total": len(eligible),
                  "batch_policy": "沿用 99836/99857 批型：A 池≤3 题/域、B(it)≤2 题；"
                                  "入册数=口径下实际通过数（不凑数）；全池余量留后续批次"},
        "tasks": frozen_tasks,
        "budget_frozen": {"requests": len(frozen_tasks), "sum_est": sum_est,
                          "output_reserve": len(ests) * 8192, "margin": margin,
                          "plan": plan, "hard_cap": plan + 1},
        "new_ledger_terms": {
            "run_dir": "customer-private/gen_run/batch_exec_d2_106378（新批独立目录）",
            "ledger": "QuotaLedger 新账本（authorized=本批实际通过数，独立于 D3 批）",
            "rules": "每题一次零补试；est 升序；首题 gate；每 10 项 checkpoint；"
                     "身份守卫（大小写归一）；指纹一致性复检；frozen_task_id 白名单"
                     "（99856 quota 校验器同口径）；暂停保全等放行",
            "id_allocation": "双根扫描（QAD2 已占 25：0001~0005+0027~0046）→ 新号自 QAD2-0047 起"},
        "verify_log": verify_log, "model_calls": 0}

    members = {
        "d2_freeze_106378_manifest.json": json.dumps(manifest, ensure_ascii=False, indent=1),
        "d2_freeze_106378_tasks_detail.json": json.dumps(
            {"schema_version": "qa-d2-next-prep/2", "demand": 106378, "model_calls": 0,
             "count": len(detail), "tasks": detail,
             "budget": manifest["budget_frozen"]}, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha(content)}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    # 解压复验
    import tempfile
    work = Path(tempfile.mkdtemp(prefix="d2frz_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(OUT_ZIP) as zf:
        zf.extractall(work)
        names = zf.namelist()
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in names if n != "SHA256SUMS.txt"
               and sha((work / n).read_text(encoding="utf-8")) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d2_freeze_106378_manifest.json"))
        assert len(m2["tasks"]) == len(detail)
    import shutil
    shutil.rmtree(work, ignore_errors=True)
    zip_sha = hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()
    print(f"\n可冻结题数: {len(frozen_tasks)} | Σest={sum_est:,} margin={margin:,} "
          f"plan={plan:,} hard_cap={plan + 1:,}")
    print(f"冻结包: {OUT_ZIP.name} sha256={zip_sha}（解压复验一致；零模型调用）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
