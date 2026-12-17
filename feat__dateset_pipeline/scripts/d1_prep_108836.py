# -*- coding: utf-8 -*-
"""108836：QA-D1 S1 新材料批次离线准备与冻结（零模型调用；35 条已绑定种子）。

任务来源：S1 全量交付包（108767 接收）全部批次 seed_queue 中 target 含
QA-D1 的 35 条种子（绑定批内可寻址 35/35 + quality 全覆盖——108767 盘点）。
每 seed 一任务：keep = seed.chunk_ids（token_start 原文序）；kp/angle 为
离线程序草案（首行标题锚+固定角度，S3 审阅可驳回）；F1-F7 预检复核；
est=ceil(prompt_chars/2.2)、margin=ceil(est×0.05)、total=est+8192+margin。

题号：统一登记根复扫（max=QAD1-0221）→ 新候选自 QAD1-0222 起。

产出：private_corpora/d1_batch_108836/{input_g*/,frozen_manifest,est_plan}
     + 项目根 d1_freeze_108836.zip（deterministic，无时间戳）
授权口径：本轮仅离线冻结（零调用）；独立账本在明确授权执行时建立。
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

os.environ.setdefault("OPENKB_S2_LLM_CONTEXT_WINDOW", "512000")
os.environ.setdefault("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_CHARS_PER_TOKEN", "2.2")
os.environ.setdefault("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05")
os.environ.setdefault("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens")

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec, _make_context, _render_prompt_for_est)
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (  # noqa: E402
    precheck_task_spec)

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
OUT = Path.home() / "maifast/private_corpora/d1_batch_108836"
REG_QAD1 = Path.home() / "maifast/private_corpora/registry_qad1/unified_registry"
GROUP_SIZE = 10  # S1BatchReader max_seeds=10
ANGLE_DRAFT = "基于所选证据单元归纳可核验答案要点（单文档）"


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def load_s1_seeds() -> tuple[list[dict], dict[str, dict]]:
    """35 条 QA-D1 种子（绑定+quality 校验）与各批 chunk 索引。"""
    assert sha_b(S1_ZIP.read_bytes()) == S1_ZIP_SHA, "S1 包 SHA 不符"
    seeds: list[dict] = []
    batch_chunks: dict[str, dict[str, dict]] = {}
    with zipfile.ZipFile(S1_ZIP) as zf:
        members = [n for n in zf.namelist()
                   if re.fullmatch(r"corpus_pool/B-[\d-]+/seed_queue\.jsonl", n)]
        for n in sorted(members):
            batch = n.split("/")[1]
            chunks: dict[str, dict] = {}
            for line in zf.read(f"corpus_pool/{batch}/corpus.jsonl") \
                    .decode("utf-8").splitlines():
                if line.strip():
                    c = json.loads(line)
                    chunks[c["chunk_id"]] = c
            batch_chunks[batch] = chunks
            for line in zf.read(n).decode("utf-8").splitlines():
                if not line.strip():
                    continue
                s = json.loads(line)
                if "QA-D1" not in (s.get("target_datasets") or []):
                    continue
                miss = [cid for cid in s["chunk_ids"] if cid not in chunks]
                assert not miss, f"{batch}/{s['seed_id']} chunk 不可寻址 {miss[:3]}"
                qs = [chunks[cid].get("quality_score") for cid in s["chunk_ids"]]
                assert all(q is not None for q in qs), \
                    f"{batch}/{s['seed_id']} quality 缺失"
                seeds.append({"batch": batch, "origin_seed_id": s["seed_id"],
                              "chunk_ids": s["chunk_ids"], "domain": s.get("domain"),
                              "track": s.get("track"), "scenario": s.get("scenario"),
                              "seed_quality": s.get("quality_score"),
                              "sampled_at": s.get("sampled_at")})
    return seeds, batch_chunks


def draft_kp(text: str) -> str:
    """首行标题锚（去 markdown 装饰；≥8 字；cap 48）。"""
    for line in text.splitlines():
        t = line.strip().lstrip("#").strip()
        t = re.sub(r"[#*`>]+", "", t).strip()
        if len(t) >= 8:
            return t[:48]
    return text.strip()[:48]


def main() -> int:
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)
    ratio = float(budget_config.margin_ratio)
    rmt = int(budget_config.request_max_tokens)

    seeds, batch_chunks = load_s1_seeds()
    # 同 chunk 集种子去重（保留首条）
    seen_sets: set[tuple] = set()
    uniq = []
    for s in seeds:
        key = (s["batch"], tuple(sorted(s["chunk_ids"])))
        if key in seen_sets:
            continue
        seen_sets.add(key)
        uniq.append(s)
    print(f"QA-D1 种子：{len(seeds)} 条（绑定+quality 全覆盖）；"
          f"chunk 集去重后 {len(uniq)} 条")

    # 题号复扫
    nums = []
    for line in (REG_QAD1 / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            m = re.fullmatch(r"QAD1-(\d+)", json.loads(line)["case"]["case_id"])
            assert m, "登记根存在非 QAD1-n 编号"
            nums.append(int(m.group(1)))
    assert max(nums) == 221, f"登记根 max={max(nums)} 异常（应为 221）"
    print(f"登记根复扫：{len(nums)} 行，max=QAD1-0221；新候选自 QAD1-0222 起")

    # 输入组（≤10 seed/组；corpus=该组 seed 引用 chunk，doc 内 token_start 原文序）
    import shutil
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    n_groups = math.ceil(len(uniq) / GROUP_SIZE)
    for g in range(n_groups):
        gd = OUT / f"input_g{g}"
        gd.mkdir()
        sel_chunks: list[dict] = []
        for i, s in enumerate(uniq):
            if min(i // GROUP_SIZE, n_groups - 1) != g:
                continue
            for cid in s["chunk_ids"]:
                sel_chunks.append(batch_chunks[s["batch"]][cid])
        doc_chunks: dict[str, list[dict]] = {}
        for c in sel_chunks:
            doc_chunks.setdefault(c["doc_id"], []).append(c)
        ordered: list[dict] = []
        for doc in sorted(doc_chunks):
            cs = doc_chunks[doc]
            cs.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
            ordered.extend(cs)
        (gd / "corpus.jsonl").write_text(
            "\n".join(json.dumps(c, ensure_ascii=False) for c in ordered) + "\n",
            encoding="utf-8", newline="\n")
        (gd / "seed_queue.jsonl").write_text("", encoding="utf-8")

    est_rows, manifest_tasks, binding_rows = [], {}, []
    for i, s in enumerate(uniq):
        g = min(i // GROUP_SIZE, n_groups - 1)
        gd = OUT / f"input_g{g}"
        seed_id = f"D1R108836-S{i + 1:03d}"
        chunks = [batch_chunks[s["batch"]][cid] for cid in s["chunk_ids"]]
        chunks.sort(key=lambda c: (c.get("token_start") or 0, c["chunk_id"]))
        keep = [c["chunk_id"] for c in chunks]
        sq = {"seed_id": seed_id, "chunk_ids": keep, "domain": s["domain"],
              "track": s["track"], "scenario": s["scenario"],
              "target_datasets": ["QA-D1"],
              "quality_score": s["seed_quality"],
              "sampled_at": s["sampled_at"],
              "origin": {"batch": s["batch"], "seed_id": s["origin_seed_id"]}}
        with open(gd / "seed_queue.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(sq, ensure_ascii=False) + "\n")
        kp = draft_kp(chunks[0].get("text") or "")
        spec = TaskSpec(
            task_id=f"D1R108836-T{i + 1:03d}", batch_dir=gd, seed_id=seed_id,
            run_id=f"run-d1-108836-T{i + 1:03d}", keep_chunks=keep,
            restriction_chunks=[], contextual_chunks=[],
            knowledge_point=kp, angle=ANGLE_DRAFT, manual=True,
            manual_reason="108836 S1 种子驱动正式 prep（kp/angle 离线程序草案，"
                          "S3 审阅可驳回；每任务一次，不补试）")
        try:
            ctx = _make_context(spec)
            idx = build_evidence_unit_index(ctx)
        except Exception as exc:  # noqa: BLE001
            est_rows.append({"task_id": spec.task_id, "seed_id": seed_id,
                             "status": "BUILD_FAILED", "detail": str(exc)[:160]})
            continue
        unit_ids = sorted({u.unit_id for ii in idx.values() for u in ii.units})
        assert unit_ids, f"{spec.task_id}: 零证据单元"
        spec.target_unit_ids = unit_ids
        tgt_text = "\n".join(u.text for ii in idx.values() for u in ii.units)
        chunk_text = {c["chunk_id"]: c.get("text", "")
                      for c in [batch_chunks[s["batch"]][cid] for cid in keep]}
        pre = precheck_task_spec(
            task_id=spec.task_id, knowledge_point=kp, angle=ANGLE_DRAFT,
            keep_chunks=keep, restriction_chunks=[], contextual_chunks=[],
            target_unit_ids=unit_ids, chunk_text=chunk_text.get,
            target_view_text=tgt_text)
        if not pre.ok:
            est_rows.append({"task_id": spec.task_id, "seed_id": seed_id,
                             "status": "PRECHECK_RETURNED",
                             "findings": pre.findings[:4]})
            continue
        prompt = _render_prompt_for_est(spec)
        est = math.ceil(len(prompt) / cpt)
        margin = max(1, math.ceil(est * ratio))
        total = est + rmt + margin
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        manifest_tasks[spec.task_id] = {
            "prompt_sha256": prompt_sha, "model": "GLM-5.3",
            "temperature": 0.0, "seed": 20261029, "attempt": 1}
        est_rows.append({
            "task_id": spec.task_id, "seed_id": seed_id, "group": gd.name,
            "batch": s["batch"], "origin_seed_id": s["origin_seed_id"],
            "doc": keep[0].split("#")[0], "keep_chunks": keep,
            "target_unit_ids": unit_ids, "kp": kp, "angle": ANGLE_DRAFT,
            "prompt_chars": len(prompt), "est_input_tokens": est,
            "margin_tokens": margin, "budget_total": total,
            "prompt_sha256": prompt_sha, "status": "READY_FOR_AUTHORIZATION"})
        binding_rows.append({
            "task_id": spec.task_id, "seed_id": seed_id,
            "origin": {"batch": s["batch"], "seed_id": s["origin_seed_id"]},
            "chunk_ids": keep, "seed_quality": s["seed_quality"]})

    ready = [r for r in est_rows if r.get("status") == "READY_FOR_AUTHORIZATION"]
    planned = sum(r["budget_total"] for r in ready)
    print(f"就绪 {len(ready)}/{len(uniq)} | Σest="
          f"{sum(r['est_input_tokens'] for r in ready):,} | Σbudget={planned:,}")

    manifest = {
        "schema_version": "qad1-108836-frozen-prep/1", "demand": 108836,
        "pack_version": "deterministic-1",
        "seed_basis": {
            "source_package": "S2全量交付包_池内全部批次_给祖堃_20261206.zip",
            "package_sha256": S1_ZIP_SHA,
            "qa_d1_seeds": len(seeds), "after_chunkset_dedup": len(uniq),
            "binding": "绑定批内可寻址 + quality 全覆盖（108767 盘点口径）"},
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
            "reasoning_effort": "low", "request_max_tokens": rmt,
            "sdk_max_retries": 0,
            "entry": "pack_runner.run_batch（freeze_precheck=True；每任务一次，不补试）"},
        "authorization": {
            "max_requests": len(ready),
            "planned_budget_total": planned,
            "status": "仅离线冻结——等 108836 后明确授权执行",
            "budget_basis": f"est=ceil(prompt_chars/{cpt}); "
                            f"margin=ceil(est×{ratio}); total=est+{rmt}+margin",
            "materials": "S1 全量交付包各批 QA-D1 种子（license 沿用各批 "
                         "provenance；PRIVATE/INTERNAL 语料不出库）"},
        "numbering": "登记根 max=QAD1-0221；新候选自 QAD1-0222 起"
                     "（执行时登记根复扫确认）",
        "ledger_preregister": {
            "path": "private_corpora/d1_batch_108836/quota_ledger.json",
            "authorized_on_execution": len(ready)},
        "model_calls": 0,
        "tasks": manifest_tasks}
    (OUT / "frozen_manifest_108836.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    (OUT / "est_plan_108836.json").write_text(
        json.dumps({"planned_budget_total": planned, "tasks": est_rows},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

    members = {
        "d1_freeze_108836_manifest.json": json.dumps(
            manifest, ensure_ascii=False, indent=1),
        "d1_freeze_108836_est_plan.json": json.dumps(
            {"planned_budget_total": planned, "tasks": est_rows},
            ensure_ascii=False, indent=1),
        "d1_freeze_108836_seed_binding.json": json.dumps(
            {"count": len(binding_rows), "seeds": binding_rows},
            ensure_ascii=False, indent=1)}
    freeze_zip = CWD / "d1_freeze_108836.zip"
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
    print(f"冻结包：{freeze_zip} sha256={sha_b(freeze_zip.read_bytes())}")
    print(f"输入组/清单：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
