# -*- coding: utf-8 -*-
"""108836：QA-D5 第三批离线准备与冻结（零模型调用；S1 新材料，等明确授权执行）。

语料：S1 全量交付包（108767 接收）B-2026-11-20 enterprise_mgmt 域 93 docs
（净新增；title 取 provenance.native_id；license=INTERNAL/PRIVATE track）。
沿用 103975 已验收真值映射与四门（C1 维度覆盖/C2 主体逐字∈span/C3 例外
规范锚/C4 跨任务 4-gram 重叠≤40%），复用其函数（importlib 同源）。

与一/二批联合去重：
- 排除面沿用 189 docs（D5 一批 43 + QA-D2 99836 20 + d2_106378 21 +
  d2_106386 123）——与 S1 11-20 池交集应为 0（断言）；
- C4 联合面 = 一批 43 题 specs facts + 二批 197 题冻结 specs facts
  （d5_freeze_108672.zip 成员 specs_d5_108672.jsonl）全部灌入 used_frags。

题号：统一登记根+运行目录双根复扫（已占 max=QAD5-0255；0256~0263 留给
二批 8 题失败件回收）→ 新候选自 QAD5-0264 起。

产出：private_corpora/d5_prep3_108836/{specs,plan,prep_report}
     + 项目根 d5_freeze_108836.zip（deterministic，无时间戳入 manifest）
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

# 离线预算口径（非密钥；与 108672/108833 执行配置一致）
os.environ.setdefault("OPENKB_S2_LLM_CONTEXT_WINDOW", "512000")
os.environ.setdefault("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_CHARS_PER_TOKEN", "2.2")
os.environ.setdefault("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05")
os.environ.setdefault("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens")

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec, QAD5_GEN_SEED, QAD5_GEN_TEMPERATURE, plan_d5_gen)

_spec = importlib.util.spec_from_file_location(
    "d5_prep_103975", REPO / "scripts/d5_prep_103975.py")
m103975 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d5_prep_103975", m103975)
_spec.loader.exec_module(m103975)  # noqa: PLC2801 （只复用函数，main 不执行）
chunk_doc = m103975.chunk_doc
extract_facts = m103975.extract_facts
build_intent = m103975.build_intent
_fragments = m103975._fragments  # noqa: SLF001

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
OUT = Path.home() / "maifast/private_corpora/d5_prep3_108836"
PREP1 = Path.home() / "maifast/private_corpora/d5_prep_103975"
REG_QAD5 = Path.home() / "maifast/private_corpora/registry_qad5/unified_registry"
RUN_D5_2 = CWD / "customer-private/gen_run/batch_exec_d5_108672"
BATCH_ID = "D5R108836"
FACTS_MIN, FACETS_MIN = 3, 3
FIRST_CASE_NUM = 264  # QAD5-0264 起（0256~0263 留给二批 8 题回收）


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_s1_enterprise() -> list[dict]:
    """S1 包 11-20 enterprise 域 docs（title=provenance.native_id）。"""
    assert sha_b(S1_ZIP.read_bytes()) == S1_ZIP_SHA, "S1 包 SHA 不符"
    docs: dict[str, list[dict]] = {}
    with zipfile.ZipFile(S1_ZIP) as zf:
        for line in zf.read("corpus_pool/B-2026-11-20/corpus.jsonl") \
                .decode("utf-8").splitlines():
            if not line.strip():
                continue
            c = json.loads(line)
            docs.setdefault(c["doc_id"], []).append(c)
    out = []
    for did, cs in docs.items():
        cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
        text = "".join(c.get("text") or "" for c in cs)
        prov = cs[0].get("provenance") or {}
        out.append({
            "doc_id": did, "title": prov.get("native_id") or did,
            "text": text, "chars": len(text),
            "license": prov.get("license"),
            "visibility": prov.get("classification"),
            "track": cs[0].get("track"),
            "text_sha256": cs[0].get("text_sha256"),
            "n_chunks": len(cs),
        })
    return out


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


def scan_registry_nums() -> set[int]:
    nums: set[int] = set()
    for p in [REG_QAD5 / "candidates.jsonl"] + list(
            RUN_D5_2.glob("**/candidates*.jsonl")):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                cid = json.loads(line)["case"]["case_id"]
            except Exception:  # noqa: BLE001
                continue
            if cid.startswith("QAD5-"):
                nums.add(int(cid.rsplit("-", 1)[1]))
    return nums


def batch2_specs() -> list[dict]:
    with zipfile.ZipFile(CWD / "d5_freeze_108672.zip") as zf:
        return [json.loads(x) for x in zf.read("specs_d5_108672.jsonl")
                .decode("utf-8").splitlines() if x.strip()]


def main() -> int:
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)

    pool = load_s1_enterprise()
    excluded = collect_excluded()
    overlap = {d["doc_id"] for d in pool} & excluded
    assert not overlap, f"S1 11-20 池与历史排除面重叠：{sorted(overlap)[:5]}"
    lic = sorted({str(d["license"]) for d in pool})
    print(f"语料核对：S1 11-20 enterprise {len(pool)} docs（净新增；license={lic}）；"
          f"排除面 {len(excluded)} docs 零重叠")

    # 题号复扫（登记根+二批运行目录双根）
    nums = scan_registry_nums()
    assert max(nums) == 255, f"登记根 max={max(nums)} 异常（应为 255）"
    print(f"题号双根复扫：占号 {len(nums)} 个，max=QAD5-0255；"
          f"0256~0263 留给二批 8 题回收；新候选自 QAD5-{FIRST_CASE_NUM:04d} 起")

    # 选篇：四门初筛 + title 去重
    candidates = []
    for doc in pool:
        if not (1200 <= doc["chars"] <= 20000):
            continue
        facts = extract_facts(doc, chunk_doc(doc["doc_id"], doc["text"]))
        facets = {f["facet"] for f in facts}
        if len(facts) >= FACTS_MIN and len(facets) >= FACETS_MIN:
            candidates.append({"doc": doc, "n_facts": len(facts),
                               "facets": sorted(facets)})
    candidates.sort(key=lambda c: -c["n_facts"])
    picked, titles = [], set()
    for c in candidates:
        key = re.sub(r"\s+", "", c["doc"]["title"])[:24]
        if key in titles:
            continue
        titles.add(key)
        picked.append(c)
    print(f"过初筛（≥{FACTS_MIN} 要点且 ≥{FACETS_MIN} 维度且 1200≤chars≤20000）："
          f"{len(candidates)} 篇；title 去重后 {len(picked)} 篇"
          f"（108767 初筛口径 56）")

    # 跨批 C4：一批 43 题 + 二批 197 题 facts 联合灌入 used_frags
    used_frags: set[str] = set()
    n_joint = 0
    for rows in ([json.loads(x) for x in (PREP1 / "specs_d5_103975.jsonl")
                  .read_text(encoding="utf-8").splitlines() if x.strip()],
                 batch2_specs()):
        for r in rows:
            used_frags |= _fragments("\n".join(f["fact"] for f in r["reference_facts"]))
            n_joint += 1
    assert n_joint == 43 + 197, f"联合去重面任务数 {n_joint} ≠ 240"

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
        overlap_ratio = len(fr & used_frags) / max(1, len(fr))
        if overlap_ratio > 0.40:
            dropped.append({"doc_id": doc["doc_id"],
                            "reason": f"C4 独立性重叠 {overlap_ratio:.0%}"
                                      f"（含一批 43+二批 197 联合面）"})
            continue
        used_frags |= fr
        tid = f"D5-108836-P{i:03d}"
        specs.append(D5GenTaskSpec(
            task_id=tid, doc_id=doc["doc_id"],
            question_intent=build_intent(doc, facets, len(sel)),
            context_chunks=chunks,
            reference_facts=[{k: f[k] for k in ("group", "facet", "fact", "evidence_span")}
                             for f in sel],
            batch_id=BATCH_ID, run_id=f"run-d5-108836-P{i:03d}"))
        report_rows.append({
            "task_id": tid, "doc_id": doc["doc_id"], "title": doc["title"],
            "license": doc["license"], "visibility": doc["visibility"],
            "track": doc["track"], "text_sha256": doc["text_sha256"],
            "facets": facets, "fact_count": len(sel),
            "facts": [{**{k: f[k] for k in ("group", "facet")},
                       "span_head": f["evidence_span"][:56]} for f in sel],
            "context_chunks": len(chunks), "doc_chars": doc["chars"]})
    ready = len(specs)

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "specs_d5_108836.jsonl").write_text(
        "\n".join(json.dumps(s.model_dump(), ensure_ascii=False) for s in specs) + "\n",
        encoding="utf-8", newline="\n")
    plan = plan_d5_gen(specs, chars_per_token=cpt,
                       out_path=OUT / "plan_d5_gen_108836.json")
    by_task = {t["task_id"]: t for t in plan["tasks"]}

    frozen_tasks = []
    for r in report_rows:
        t = by_task[r["task_id"]]
        frozen_tasks.append({
            "task_id": r["task_id"], "run_id": t["run_id"], "doc_id": r["doc_id"],
            "title": r["title"], "license": r["license"],
            "visibility": r["visibility"], "track": r["track"],
            "authorization_basis": [
                "材料层-来源许可：" + str(r["license"])
                + "（S1 全量交付包 11-20 enterprise 授权快照，"
                  "provenance.authorization_ref 逐篇登记）",
                "材料层-模型处理授权：S1 交付为语料授权；模型处理授权随执行授权"
                "一并确认（本条仅离线冻结，零调用）",
                "调用层：等 108836 后明确授权（D5_EXEC 语义，独立账本）"],
            "facets": r["facets"], "fact_count": r["fact_count"],
            "context_chunks": r["context_chunks"],
            "prompt_sha256": t["prompt_sha256"],
            "context_snapshot_sha256": t["context_snapshot_sha256"],
            "prompt_chars": t["prompt_chars"], "est_input_tokens": t["est_input_tokens"],
            "max_output_tokens": t["max_output_tokens"],
            "margin_tokens": t["margin_tokens"], "projected_tokens": t["projected_tokens"]})
    manifest = {
        "schema_version": "qad5-108836-frozen/1", "demand": 108836,
        "pack_version": "deterministic-1",
        "batch_id": BATCH_ID,
        "ready": ready,
        "corpus_source": {
            "package": "S2全量交付包_池内全部批次_给祖堃_20261206.zip",
            "package_sha256": S1_ZIP_SHA, "member": "corpus_pool/B-2026-11-20",
            "docs": len(pool), "domain": "enterprise_mgmt",
            "note": "108767 全量盘点净新增面；title 取 provenance.native_id"},
        "template": {"id": plan["template_version"], "note": plan["template_note"]},
        "model_and_protection": {
            "model_proposed": plan["model_proposed"],
            "sampling_params": f"temperature={QAD5_GEN_TEMPERATURE}（D5 入口常量）/ "
                               f"seed={QAD5_GEN_SEED}（103983 核正固定）"
                               f" / reasoning low / max_tokens 8192 / SDK 重试 0",
            "protections": "run_d5_gen 门控链沿用（span 逐字命中快照/est_verify/"
                           "预算前瞻/逐任务单次/身份守卫/pause_state）"},
        "budget_recomputed": {
            "chars_per_token": plan["chars_per_token"], "formula": plan["est_formula"],
            "totals": plan["totals"],
            "execution_cap_suggestion": f"Σprojected={plan['totals']['projected_total']}；"
                                        f"硬上限建议 {plan['totals']['projected_total'] + 1}"},
        "exclusion_face": {"total": len(excluded),
                           "composition": "D5 一批 43 + QA-D2 99836 20 + d2_106378 21 "
                                          "+ d2_106386 123（去重 189）；与 S1 11-20 池"
                                          "零重叠（断言通过）"},
        "joint_dedup_face": {"tasks": n_joint,
                             "composition": "D5 一批 43 specs + 二批 197 冻结 specs "
                                            "facts 全量灌入 C4 used_frags"},
        "s3_lesson_checks": {
            "C1_漏答_维度覆盖": "intent 所列维度与 facts facets 一一覆盖且不超范围",
            "C2_主体误绑": "每条 fact 主体逐字∈evidence_span；doc 内相同 span 只取一次",
            "C3_无依据例外": "例外语形 fact 须原文规范锚且句长≥20；fact==span 原句",
            "C4_独立性": "跨任务 facts 4-gram 重叠 ≤40%（与一批 43+二批 197 联合面）"},
        "c4_dropped": dropped,
        "numbering": "已占 QAD5-0001、0004~0255（一批 43+二批 189 候选）；"
                     "0256~0263 留给二批 8 题失败件回收；新候选自 QAD5-0264 起"
                     "（执行时分配器双根复扫确认）",
        "ledger_preregister": {
            "path": "customer-private/gen_run/batch_exec_d5_108836/quota_ledger.json",
            "authorized_on_execution": ready,
            "binding": "108836 后明确授权时建立独立账本"},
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
        "d5_freeze_108836_manifest.json": json.dumps(manifest, ensure_ascii=False, indent=1),
        "d5_freeze_108836_tasks_detail.json": json.dumps(
            {"count": len(frozen_tasks), "tasks": frozen_tasks},
            ensure_ascii=False, indent=1),
        "specs_d5_108836.jsonl": (OUT / "specs_d5_108836.jsonl").read_text(encoding="utf-8"),
        "plan_d5_gen_108836.json": (OUT / "plan_d5_gen_108836.json").read_text(encoding="utf-8"),
        "prep_report_108836.json": json.dumps({
            "schema_version": "qad5-108836-prep/1", "demand": 108836,
            "selection": {"corpus_docs": len(pool), "candidates_passed": len(candidates),
                          "after_title_dedup": len(picked), "ready": ready,
                          "c4_dropped": len(dropped)},
            "tasks": report_rows, "model_calls": 0}, ensure_ascii=False, indent=1)}
    freeze_zip = CWD / "d5_freeze_108836.zip"
    freeze_zip.write_bytes(b"")
    with zipfile.ZipFile(freeze_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    with zipfile.ZipFile(freeze_zip) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d5_freeze_108836_manifest.json"))
        assert m2["ready"] == ready and len(m2["tasks"]) == ready

    print(f"\n三批就绪 {ready} 题（enterprise_mgmt；S1 净新增）| C4 退回 {len(dropped)} 篇")
    print(f"预算：Σest={plan['totals']['est_input_tokens_total']:,} "
          f"Σprojected={plan['totals']['projected_total']:,} "
          f"硬上限建议 {plan['totals']['projected_total'] + 1:,}")
    print(f"冻结包：{freeze_zip} sha256={sha_b(freeze_zip.read_bytes())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
