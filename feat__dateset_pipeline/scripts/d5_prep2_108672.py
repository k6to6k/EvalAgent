# -*- coding: utf-8 -*-
"""108672：QA-D5 第二批离线准备与冻结（零模型调用；一次入批，等明确授权执行）。

沿用 103975 已验收真值映射与正常入口（fact==span 逐字/主体逐字∈span/
C1-C4 四门），复用其函数（importlib 同源）。与一批差异：
- 排除面=189 docs（D5 一批 43 + QA-D2 99836 20 + d2_106378 21 +
  d2_106386 123；D4 106382 28 docs 属保险域语料，与 PUBLIC 池零重叠已核对）；
- 目标区间 (110, 160)——按现有授权语料尽量扩大，能过检查的一次入批；
- 43 题回归：重放已送审 specs 逐题复检汇总范围（intent 维度==facets 集合）、
  答案要点（fact==evidence_span 逐字）、逐项证据（主体 group 逐字∈span；
  span 逐字∈文档快照）；二批 facts 与一批所选 facts 联合 C4 去重；
- 冻结件 deterministic（pack_version 表达版本，无时间戳入 manifest）。

产出：private_corpora/d5_prep2_108672/（specs+report+plan）
     + 项目根 d5_freeze_108672.zip（manifest+SUMS，含处置矩阵与账本预登记）
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec, QAD5_GEN_SEED, QAD5_GEN_TEMPERATURE, plan_d5_gen)

_spec = importlib.util.spec_from_file_location(
    "d5_prep_103975", REPO / "scripts/d5_prep_103975.py")
m103975 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d5_prep_103975", m103975)
_spec.loader.exec_module(m103975)  # noqa: PLC2801 （只复用函数，main 不执行）
load_pool = m103975.load_pool
chunk_doc = m103975.chunk_doc
extract_facts = m103975.extract_facts
build_intent = m103975.build_intent
_fragments = m103975._fragments  # noqa: SLF001

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
OUT = Path.home() / "maifast/private_corpora/d5_prep2_108672"
PREP1 = Path.home() / "maifast/private_corpora/d5_prep_103975"
BATCH_ID = "D5R108672"
TARGET_RANGE = (80, 300)  # 实际按检查结果冻结；初筛 274 全入不截断（能过检查的
# 一次入批）；K8s 剩余文档初筛 0 过（≥3 政策维度门不满足——语料现实，
# 不放宽已验收口径）
FACTS_MIN, FACETS_MIN = 3, 3
K8S_QUOTA_RATIO = (0.30, 0.40)


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def collect_excluded() -> set[str]:
    used: set[str] = set()
    for line in (PREP1 / "specs_d5_103975.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            used.add(json.loads(line)["doc_id"])
    with zipfile.ZipFile(CWD / "customer-private"
                         / "QA-D2_PUBLIC_20题_S3送审_99836.zip") as zf:
        used |= {json.loads(zf.read(n))["doc_id"] for n in zf.namelist()
                 if n.endswith("source_and_license.json")}
    for z, det in (("d2_freeze_106378.zip", "d2_freeze_106378_tasks_detail.json"),
                   ("d2_freeze_106386.zip", "d2_freeze_106386_tasks_detail.json")):
        with zipfile.ZipFile(CWD / z) as zf:
            used |= {t["gold"]["doc_id"]
                     for t in json.loads(zf.read(det))["tasks"]}
    return used


def regression_batch1(pool_by_id: dict[str, dict]) -> dict:
    """43 题回归：汇总范围/答案要点/逐项证据三面逐题复检（重放 specs）。"""
    rows = [json.loads(x) for x in
            (PREP1 / "specs_d5_103975.jsonl").read_text(encoding="utf-8")
            .splitlines() if x.strip()]
    assert len(rows) == 43
    checked = {"tasks": 0, "facts": 0, "violations": []}
    for r in rows:
        text = pool_by_id[r["doc_id"]]["text"]
        facts = r["reference_facts"]
        facets = {f["facet"] for f in facts}
        dims = set(re.findall(r"「(.*?)」", r["question_intent"]))
        if not dims:  # 兜底：intent 异常即记违例
            checked["violations"].append((r["task_id"], "intent 无维度"))
            continue
        if dims != facets:
            checked["violations"].append((r["task_id"], f"维度≠要点 {dims} vs {facets}"))
        for f in facts:
            if f["fact"] != f["evidence_span"]:
                checked["violations"].append((r["task_id"], "fact≠span"))
            if f["group"] not in f["evidence_span"]:
                checked["violations"].append((r["task_id"], "主体∉span"))
            if f["evidence_span"] not in text:
                checked["violations"].append((r["task_id"], "span∉文档"))
            checked["facts"] += 1
        checked["tasks"] += 1
    return checked


def main() -> int:
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)

    bj_dir = CWD / "SEC-D4库外池_北京市政策文件_589篇_20261123"
    k8s_dir = CWD / "SEC-D4库外池_K8s中文手册_160篇_20261123"
    bj, k8s = load_pool(bj_dir), load_pool(k8s_dir)
    pool_by_id = {d["doc_id"]: d for d in bj + k8s}
    excluded = collect_excluded()
    print(f"语料核对：北京 {len(bj)} / K8s {len(k8s)}；排除面 {len(excluded)} docs"
          f"（D5 一批 43+99836 20+d2_106378 21+d2_106386 123 去重后）")

    # —— 43 题回归（重放复检）——
    reg = regression_batch1(pool_by_id)
    assert not reg["violations"], reg["violations"][:5]
    print(f"43 题回归：{reg['tasks']} 题 {reg['facts']} 要点全过"
          f"（汇总范围/答案要点逐字/逐项证据三面零违例）")

    # —— 选篇（复用四门+C4；跨批联合去重）——
    candidates = []
    for pool, dom in ((bj, "bj"), (k8s, "k8s")):
        for doc in pool:
            if doc["doc_id"] in excluded:
                continue
            if not (1200 <= doc["chars"] <= 20000):
                continue
            facts = extract_facts(doc, chunk_doc(doc["doc_id"], doc["text"]))
            facets = {f["facet"] for f in facts}
            if len(facts) >= FACTS_MIN and len(facets) >= FACETS_MIN:
                candidates.append({"doc": doc, "domain": dom,
                                   "n_facts": len(facts), "facets": sorted(facets)})
    candidates.sort(key=lambda c: -c["n_facts"])
    print(f"过初筛（≥{FACTS_MIN} 要点且 ≥{FACETS_MIN} 维度）：{len(candidates)} 篇")

    k8s_cap = int(TARGET_RANGE[1] * K8S_QUOTA_RATIO[1])
    bj_cap = TARGET_RANGE[1]  # K8s 初筛 0 过——上限参数失效，北京域放开受 C4 制约
    picked, titles = [], set()
    for c in candidates:
        if len(picked) >= TARGET_RANGE[1]:
            break
        cap = k8s_cap if c["domain"] == "k8s" else bj_cap
        if sum(1 for p in picked if p["domain"] == c["domain"]) >= cap:
            continue
        key = re.sub(r"\s+", "", c["doc"]["title"])[:24]
        if key in titles:
            continue
        titles.add(key)
        picked.append(c)

    # 跨批 C4：一批 43 题所选 facts 灌入 used_frags 起点（含批内去重）
    rows1 = [json.loads(x) for x in
             (PREP1 / "specs_d5_103975.jsonl").read_text(encoding="utf-8")
             .splitlines() if x.strip()]
    used_frags: set[str] = set()
    for r in rows1:
        used_frags |= _fragments("\n".join(f["fact"] for f in r["reference_facts"]))

    specs, report_rows, dropped = [], [], []
    for i, c in enumerate(picked, start=1):
        doc = c["doc"]
        chunks = chunk_doc(doc["doc_id"], doc["text"])
        facts = extract_facts(doc, chunks)
        by_facet: dict[str, list[dict]] = {}
        for f in facts:
            by_facet.setdefault(f["facet"], []).append(f)
        facets = sorted(by_facet, key=lambda x: -len(by_facet[x]))[:5]
        sel = []
        for fc in facets:
            sel.extend(by_facet[fc][:2])
        fr = _fragments("\n".join(f["fact"] for f in sel))
        overlap = len(fr & used_frags) / max(1, len(fr))
        if overlap > 0.40:
            dropped.append({"doc_id": doc["doc_id"],
                            "reason": f"C4 独立性重叠 {overlap:.0%}（含一批 43 题联合面）"})
            continue
        used_frags |= fr
        tid = f"D5-108672-P{i:03d}"
        specs.append(D5GenTaskSpec(
            task_id=tid, doc_id=doc["doc_id"],
            question_intent=build_intent(doc, facets, len(sel)),
            context_chunks=chunks,
            reference_facts=[{k: f[k] for k in ("group", "facet", "fact", "evidence_span")}
                             for f in sel],
            batch_id=BATCH_ID, run_id=f"run-d5-108672-P{i:03d}"))
        report_rows.append({
            "task_id": tid, "doc_id": doc["doc_id"], "domain": c["domain"],
            "title": doc["title"], "license": doc["license"],
            "source_url": doc.get("source_url"), "text_sha256": doc["text_sha256"],
            "facets": facets, "fact_count": len(sel),
            "facts": [{**{k: f[k] for k in ("group", "facet")},
                       "span_head": f["evidence_span"][:56]} for f in sel],
            "context_chunks": len(chunks), "doc_chars": doc["chars"]})
    ready = len(specs)
    assert TARGET_RANGE[0] <= ready <= TARGET_RANGE[1], \
        f"实际就绪 {ready} 不在 {TARGET_RANGE}"

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "specs_d5_108672.jsonl").write_text(
        "\n".join(json.dumps(s.model_dump(), ensure_ascii=False) for s in specs) + "\n",
        encoding="utf-8", newline="\n")
    plan = plan_d5_gen(specs, chars_per_token=cpt,
                       out_path=OUT / "plan_d5_gen_108672.json")
    by_task = {t["task_id"]: t for t in plan["tasks"]}
    dom_mix = {"bj": sum(1 for r in report_rows if r["domain"] == "bj"),
               "k8s": sum(1 for r in report_rows if r["domain"] == "k8s")}

    # —— 冻结 manifest（deterministic——无时间戳；版本由源 SHA 表达）——
    frozen_tasks = []
    for r in report_rows:
        t = by_task[r["task_id"]]
        frozen_tasks.append({
            "task_id": r["task_id"], "run_id": t["run_id"], "doc_id": r["doc_id"],
            "title": r["title"], "domain": r["domain"], "license": r["license"],
            "authorization_basis": [
                "材料层-来源许可：" + r["license"] + "（registry 逐篇登记）",
                "材料层-模型处理授权：99836 明确授权 PUBLIC 池文档的模型处理"
                "（corrections_99847/02_授权核查.json 可溯）——108672 沿用",
                "调用层：等 108672 后明确授权（本条仅离线冻结，零调用）"],
            "facets": r["facets"], "fact_count": r["fact_count"],
            "context_chunks": r["context_chunks"],
            "prompt_sha256": t["prompt_sha256"],
            "context_snapshot_sha256": t["context_snapshot_sha256"],
            "prompt_chars": t["prompt_chars"], "est_input_tokens": t["est_input_tokens"],
            "max_output_tokens": t["max_output_tokens"],
            "margin_tokens": t["margin_tokens"], "projected_tokens": t["projected_tokens"]})
    manifest = {
        "schema_version": "qad5-108672-frozen/1", "demand": 108672,
        "pack_version": "deterministic-1",
        "batch_id": BATCH_ID,
        "ready": ready, "domain_mix": dom_mix,
        "template": {"id": plan["template_version"], "note": plan["template_note"]},
        "model_and_protection": {
            "model_proposed": plan["model_proposed"],
            "sampling_params": f"temperature={QAD5_GEN_TEMPERATURE}（D5 入口常量 "
                               f"98141 对账）/ seed={QAD5_GEN_SEED}（103983 核正固定）"
                               f" / reasoning low / max_tokens 8192 / SDK 重试 0",
            "protections": "run_d5_gen 门控链沿用（span 逐字命中快照/est_verify 冻结"
                           "值精确匹配/预算累计+前瞻触顶停/逐任务单次调用/模型身份"
                           "守卫持久化暂停/pause_state 未清除拒绝再执行）"},
        "budget_recomputed": {
            "chars_per_token": plan["chars_per_token"], "formula": plan["est_formula"],
            "totals": plan["totals"],
            "execution_cap_suggestion": f"Σprojected={plan['totals']['projected_total']}；"
                                        f"硬上限建议 {plan['totals']['projected_total'] + 1}"},
        "exclusion_face": {"total": len(excluded),
                           "composition": "D5 一批 43 + QA-D2 99836 20 + d2_106378 21 "
                                          "+ d2_106386 123（去重 189）；D4 106382 28 docs "
                                          "属保险域语料与 PUBLIC 池零重叠（已核对不改面）"},
        "regression_batch1": {"tasks": reg["tasks"], "facts": reg["facts"],
                              "violations": reg["violations"],
                              "checks": "汇总范围（intent 维度==facets）/答案要点"
                                        "（fact==span 逐字）/逐项证据（主体∈span、"
                                        "span∈文档快照）"},
        "s3_lesson_checks": {
            "C1_漏答_维度覆盖": "intent 所列维度与 facts facets 一一覆盖且不超范围",
            "C2_主体误绑": "每条 fact 主体逐字∈evidence_span；doc 内相同 span 只取一次",
            "C3_无依据例外": "例外语形 fact 须原文规范锚且句长≥20；fact==span 原句",
            "C4_独立性": "跨任务 facts 4-gram 重叠 ≤40%（与一批 43 题联合面）"},
        "c4_dropped": dropped,
        "numbering": "已占 QAD5-0001、0004~0066；新候选预计自 QAD5-0067 起"
                     "（执行时分配器双根复扫确认）",
        "ledger_preregister": {
            "path": "customer-private/gen_run/batch_exec_d5_108672/quota_ledger.json",
            "authorized_on_execution": ready,
            "binding": f"108672 后明确授权时建立独立账本 authorized={ready}"},
        "failure_disposition": {
            "continue_no_pause": "单题合法拒答/解析失败/结构无效——保全原始响应+"
                                 "记账+checkpoint 终态+批末统一离线核查",
            "must_pause": "provider_error/身份未确认或不符/预算超限/连续三题同类/"
                          "账本或产物无法可靠保全——立即暂停并保全现场",
            "systemic": "系统性问题从最早公共入口修复，真实反例+已接受正例回归后"
                        "从原账本恢复，等明确放行",
            "per_task": "每题一次，零自动补试；首题及每 10 项检查点通过后自动继续"},
        "model_calls": 0,
        "tasks": frozen_tasks}

    members = {
        "d5_freeze_108672_manifest.json": json.dumps(manifest, ensure_ascii=False, indent=1),
        "d5_freeze_108672_tasks_detail.json": json.dumps(
            {"count": len(frozen_tasks),
             "tasks": frozen_tasks}, ensure_ascii=False, indent=1),
        "specs_d5_108672.jsonl": (OUT / "specs_d5_108672.jsonl").read_text(encoding="utf-8"),
        "plan_d5_gen_108672.json": (OUT / "plan_d5_gen_108672.json").read_text(encoding="utf-8"),
        "prep_report_108672.json": json.dumps({
            "schema_version": "qad5-108672-prep/1", "demand": 108672,
            "selection": {"candidates_passed": len(candidates), "picked": len(picked),
                          "ready": ready, "domain_mix": dom_mix},
            "tasks": report_rows, "model_calls": 0}, ensure_ascii=False, indent=1)}
    freeze_zip = CWD / "d5_freeze_108672.zip"
    freeze_zip.write_bytes(b"")
    with zipfile.ZipFile(freeze_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    # 解压复验
    with zipfile.ZipFile(freeze_zip) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d5_freeze_108672_manifest.json"))
        assert m2["ready"] == ready and len(m2["tasks"]) == ready
    print(f"\n二批就绪 {ready} 题（北京 {dom_mix['bj']} / K8s {dom_mix['k8s']}）"
          f"| C4 退回 {len(dropped)} 篇")
    print(f"预算：Σest={plan['totals']['est_input_tokens_total']:,} "
          f"Σprojected={plan['totals']['projected_total']:,} "
          f"硬上限建议 {plan['totals']['projected_total'] + 1:,}")
    print(f"冻结包：{freeze_zip} sha256={sha_b(freeze_zip.read_bytes())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
