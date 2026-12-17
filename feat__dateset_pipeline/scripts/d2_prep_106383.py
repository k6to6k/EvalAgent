# -*- coding: utf-8 -*-
"""106383：D2 剩余授权语料大批量新规格冻结方案（零模型调用）。

口径（用户 106383 原文）：
- 从 D2 剩余授权语料一次筛出较大批量的新规格
- 按证据、独立判断点和预算通过后的实际数量给冻结方案（放开 106378 的
  99857 批型域帽 A≤3/it≤2——全池去重通过即入册，每文档仍 ≤1 题，不凑数）
- 首题检查和定期检查点保留，通过后自动往下跑
- 批前列清失败处置矩阵（保全/离线回收/跳过继续 vs 必须暂停）
- 每题一次、零补试；系统性问题从最早公共入口修+真实反例/正例回归+账本断点恢复

对照面升级：99836 全量 + 98794 全量 + native 5 + 106378 冻结 21 span +
106381 批 10 候选题面/span（QAD2-0047~0056，含 0056 离线回收件）。
正例回归：99836 20 题重渲染==实发 sha + 106378 21 题重渲染==冻结件 sha。
解析层基线：parse_model_json（strict=False 控制字符修复，106383）。

产出：项目根 d2_freeze_106383.zip（manifest+tasks_detail+SUMS，解压复验）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN = ROOT / "customer-private/gen_run"
OUT_ZIP = ROOT / "d2_freeze_106383.zip"
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20_261_029
AUTHORIZED_POOLS = {"北京政策池(Public Domain)": True, "K8s手册池(CC BY 4.0)": True}

# 复用 106378 已验收函数（选题/渲染/去重同规）
_spec = importlib.util.spec_from_file_location("d2_prep_106378",
                                               REPO / "scripts/d2_prep_106378.py")
_p78 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d2_prep_106378", _p78)
_spec.loader.exec_module(_p78)
load_pool, extract_qa, render_prompt, same_judgment = (
    _p78.load_pool, _p78.extract_qa, _p78.render_prompt, _p78.same_judgment)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def main() -> int:
    regA, poolA = load_pool("SEC-D4库外池_北京市政策文件_589篇_20261123")
    regB, poolB = load_pool("SEC-D4库外池_K8s中文手册_160篇_20261123")
    POOL = {**poolA, **poolB}

    # —— 文档级排除：99836 20 + 106378 冻结 21 ——
    prep_prev = json.loads((GEN / "d2_public_99832/d2_public_prep_99832.json")
                           .read_text(encoding="utf-8"))
    used_docs = {t["gold"]["doc_id"] for t in prep_prev["tasks"]["detail"]}
    with zipfile.ZipFile(ROOT / "d2_freeze_106378.zip") as zf:
        det378 = json.loads(zf.read("d2_freeze_106378_tasks_detail.json"))["tasks"]
        mani378 = json.loads(zf.read("d2_freeze_106378_manifest.json"))
    used_docs |= {t["gold"]["doc_id"] for t in det378}
    print(f"文档级排除：99836×20 + 106378×21 = {len(used_docs)} 篇已用")

    # —— 正例回归 1：99836 二十题重渲染==实发 ——
    calls_sha = {}
    for d in sorted((GEN / "batch_exec_99836_d2public").glob("QAD2-*")):
        for line in (d / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                calls_sha[r["task_id"]] = r["prompt_sha256"]
    pos1 = sum(1 for t in prep_prev["tasks"]["detail"]
               if sha(render_prompt(t, POOL)) == calls_sha.get(t["task_id"]))
    assert pos1 == 20, f"99836 正例回归 {pos1}/20"
    # —— 正例回归 2：106378 二十一题重渲染==冻结件 ——
    pos2 = sum(1 for t in det378
               if sha(render_prompt(t, POOL)) == t["prompt_sha256"])
    assert pos2 == 21, f"106378 正例回归 {pos2}/21"
    print(f"正例回归：99836 20/20 全等 + 106378 21/21 全等（入口/模板/参数可复现）")

    # —— 判断点对照面（106378 全量 + 106378 冻结 21 + 106381 批 10 候选）——
    existing: list[tuple[str, str]] = []
    for t in prep_prev["tasks"]["detail"]:
        existing.append(("99836-spec", t["evidence_span"]))
    for d in sorted((GEN / "batch_exec_99836_d2public").glob("QAD2-*")):
        for line in (d / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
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
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids
    for root in (REPO / "data", GEN):
        for cid, paths in scan_qad3_allocated_ids(root).items():
            if not cid.startswith("QAD2-") or cid >= "QAD2-0027":
                continue
            for p in paths:
                for f in Path(p).parent.glob("candidates.jsonl"):
                    for line in f.read_text(encoding="utf-8").splitlines():
                        if line.strip():
                            try:
                                c = json.loads(line)["case"]
                            except Exception:
                                continue
                            existing.append((f"{cid}-q", c.get("question") or ""))
                            for sp in c.get("gold_spans") or []:
                                existing.append((f"{cid}-span", sp.get("span") or ""))
    for t in det378:
        existing.append(("106378-span", t["evidence_span"]))
    for d in sorted((GEN / "batch_exec_d2_106378").glob("QAD2-*")):
        f = d / "candidates.jsonl"
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)["case"]
                existing.append(("106381-q", c.get("question") or ""))
                for sp in c.get("gold_spans") or []:
                    existing.append(("106381-span", sp.get("span") or ""))
    existing = [(k, v) for k, v in existing if v]
    print(f"去重对照面：{len(existing)} 条（99836/98794/native/106378 冻结/106381 批含回收）")

    # —— 全池选题：放开域帽——去重通过即入册（每文档 ≤1 题）——
    dedup_rejects, seen_new, tasks = [], [], []
    doms_A = ["hr", "environment", "compliance", "finance", "education",
              "healthcare", "mobility"]

    def judge_ok(span: str, tid: str) -> bool:
        if any(same_judgment(span, old) for old in seen_new):
            dedup_rejects.append({"probe": tid, "reason": "批内同判断点"})
            return False
        hits = [k for k, v in existing if same_judgment(span, v)]
        if hits:
            dedup_rejects.append({"probe": tid,
                                  "reason": f"与既有同判断点（{sorted(set(hits))[:3]}）"})
            return False
        seen_new.append(span)
        return True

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
                if judge_ok(span, f"{dom}-{doc_id[:12]}"):
                    tasks.append({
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
                break  # 每文档只取首个可过句（≤1 题/文档）
    for i, t in enumerate(tasks, 1):
        t["task_id"] = f"D2B-{i:03d}"
    import collections
    per_dom = collections.Counter(t["gold"]["domain"] for t in tasks)
    print(f"大批量入册：{len(tasks)}（{dict(per_dom)}）——去重剔除 {len(dedup_rejects)}"
          f"；按实际通过数成批，不凑数")

    # —— 真实渲染 + est + 指纹 + 预算 ——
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

    frozen_tasks, detail = {}, []
    for t in tasks:
        prompt = render_prompt(t, POOL)
        d = check_budget(prompt, cfg, [])
        tid = fingerprint_task_id(prompt, MODEL, TEMP, SEED)
        ok = (AUTHORIZED_POOLS.get(t["gold"]["pool"], False)
              and t["evidence_span"] in POOL[t["gold"]["doc_id"]]["text"]
              and d.passed and tid not in frozen_tasks)
        assert ok, t["task_id"]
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
        "schema_version": "s2-frozen-auth/1", "demand": 106383,
        "authorization_id": "PENDING-USER-APPROVAL（单独授权后回填——批准前零请求）",
        "status": "离线冻结方案已生成——未获批准，未绑定执行，零模型调用",
        "positive_regression": "99836 20/20 + 106378 21/21 重渲染指纹全等",
        "parser_baseline": "parse_model_json（106383 strict=False 控制字符修复，"
                          "回归 4 测+全套 842 过）——parse_failed 可走已验证离线回收路径",
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "template": "D2_SELF_GEN_TEMPLATE/0.1.0",
                              "reasoning_effort": "low", "request_max_tokens": 8192,
                              "sdk_max_retries": 0, "chars_per_token": 1.633,
                              "margin_ratio": 0.05},
        "dedup": {
            "doc_level_excluded": {"99836": 20, "106378": 21},
            "judgment_point_base_size": len(existing),
            "rejects_count": len(dedup_rejects), "rejects_sample": dedup_rejects[:10],
            "rule": "归一化相等/包含(≥20 字)/4-gram Jaccard≥0.5；批内同规；每文档≤1 题",
            "batch_policy": "106383 大批量口径：放开 99857 批型域帽（A≤3/it≤2），"
                            "全池双维去重通过即入册——入册数=实际通过数（不凑数）"},
        "failure_disposition": {
            "continue_no_pause": {
                "model_refused": "status≠generated 合法拒绝——计一次实发、保全原始响应、"
                                 "跳过继续（零补试）",
                "parse_failed": "解析失败——计一次实发、保全原始响应、跳过继续；批末走"
                                "106383 已验证离线回收路径（R1-R5 验过入原题号；"
                                "截断类不可回收则登记）",
                "invalid_structure": "解析通过但必需字段缺失——保全、跳过继续、批末登记"
                                     "（字段本身缺失，不可离线回收）"},
            "must_pause": {
                "provider_error": "网络/HTTP 异常——reservation 挂起保持未知状态，"
                                  "零自动补试，等明确放行",
                "identity_unconfirmed_or_mismatch": "身份守卫未确认/不符——系统性风险，"
                                                    "立即暂停",
                "budget_forward_exceeded": "est 前向超 plan 或 usage+预留超 hard_cap——"
                                           "暂停等放行",
                "consecutive_3_same_failure": "refused/parse/structure 任一连续 3 题——"
                                              "升级系统性疑点：暂停→从最早公共入口修→"
                                              "真实反例+已接受正例回归→账本断点恢复"},
            "invariants": "每题一次零补试；首题 gate（首题命中 must_pause 即停批）；"
                          "每 10 项 checkpoint；est 升序；通过后自动往下跑"},
        "tasks": frozen_tasks,
        "budget_frozen": {"requests": len(frozen_tasks), "sum_est": sum_est,
                          "output_reserve": len(ests) * 8192, "margin": margin,
                          "plan": plan, "hard_cap": plan + 1},
        "new_ledger_terms": {
            "run_dir": "customer-private/gen_run/batch_exec_d2_106383（新批独立目录）",
            "ledger": "QuotaLedger 新账本（authorized=本批实际入册数，独立账本）",
            "rules": "每题一次零补试；est 升序；首题 gate；每 10 项 checkpoint；"
                     "身份守卫；指纹一致性复检；frozen_task_id 白名单；"
                     "失败按 failure_disposition 分级处置",
            "id_allocation": "双根扫描（QAD2 已占 35：0001~0005+0027~0056，"
                             "含 0056 离线回收件）→ 新号自 QAD2-0057 起"},
        "model_calls": 0}

    members = {
        "d2_freeze_106383_manifest.json": json.dumps(manifest, ensure_ascii=False, indent=1),
        "d2_freeze_106383_tasks_detail.json": json.dumps(
            {"schema_version": "qa-d2-next-prep/3", "demand": 106383, "model_calls": 0,
             "count": len(detail), "tasks": detail,
             "budget": manifest["budget_frozen"]}, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha(content)}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    work = Path(tempfile.mkdtemp(prefix="d2frz383_", dir=str(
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
        m2 = json.loads(zf.read("d2_freeze_106383_manifest.json"))
        assert len(m2["tasks"]) == len(detail) == m2["budget_frozen"]["requests"]
    import shutil
    shutil.rmtree(work, ignore_errors=True)
    zip_sha = hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()
    print(f"\n可冻结题数: {len(frozen_tasks)} | Σest={sum_est:,} margin={margin:,} "
          f"plan={plan:,} hard_cap={plan + 1:,}")
    print(f"冻结件: {OUT_ZIP.name} sha256={zip_sha}（解压复验+SUMS 逐成员复算通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
