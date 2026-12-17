"""103965：QA-D1 补产批次离线冻结（零模型调用）。

授权（需求 103965）：主清单 28 项（103948 frozen_draft READY_FOR_AUTHORIZATION）+
备用 7 项（103964 backup_draft BACKUP_READY，按冻结顺序替补）；本批最多 35 次请求；
规划预算 323,681 tokens；考虑前瞻门在等于上限时拦截，执行硬上限 323,682。
执行参数沿用：GLM-5.3 / temperature 0.0 / seed 20261029 / reasoning low /
max_tokens 8192 / SDK 重试 0。

产物（全部离线，不发任何 HTTP）：
  1. 批输入组：受控根 d1_batch_103965/input_g*/{seed_queue.jsonl, corpus.jsonl}
  2. est/指纹复算：每任务 target_unit_ids 定位 + 真实渲染 prompt →
     est(ceil, 生产配置 chars_per_token=2.2)/prompt_sha256/prompt_chars 与冻结草案核对
  3. F1-F7 预检复核（target 单元视图；全部须 PASS——草案登记口径）
  4. 文档授权核对：全部 keep chunk 取自 93156 授权语料 batch_corpus（per_doc 白名单）
  5. 冻结授权清单：d1_batch_103965/frozen_manifest_103965.json（独立授权 ID）
  6. 独立额度账本：d1_batch_103965/quota_ledger.json（authorized=35）
  7. 预算校验：Σbudget_total（生产口径复算）≤ 323,681（授权规划值）
  8. 统一登记根复扫：max 占号=QAD1-0193，无 0193 之后占号（新号自 0194 起）
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103965"
SCR = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103965")

MODEL = "GLM-5.3"
TEMPERATURE = 0.0
SEED = 20261029
REQUEST_MAX_TOKENS = 8192           # 103965 授权（沿用 103493 执行参数）
PLANNED_BUDGET = 323_681            # 授权规划预算（主 257,905 + 备 65,776）
TOKENS_HARD_CAP = 323_682           # 前瞻门 >= 拦截 → 设 323,682 使 =323,681 可执行
AUTHORIZATION_ID = "auth-qad1-103965-20261202"
GROUP_SIZE = 10                     # _make_context 的 S1BatchReader max_seeds=10

os.environ["OPENKB_S2_LLM_REQUEST_MAX_TOKENS"] = str(REQUEST_MAX_TOKENS)
os.environ["OPENKB_S2_LLM_REASONING_EFFORT"] = "low"
os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(BATCH / "quota_ledger.json")
for _line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
    _line = _line.strip()
    if not _line or _line.startswith("#") or "=" not in _line:
        continue
    if _line.startswith("export "):
        _line = _line[7:]
    _k, _v = _line.split("=", 1)
    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.evidence_units import build_evidence_unit_index  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    _make_context,
    _render_prompt_for_est,
)
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import precheck_task_spec  # noqa: E402


def main() -> int:
    if "--clean" in sys.argv:
        if (BATCH / "frozen_manifest_103965.json").exists():
            print("冻结清单已存在——拒绝 --clean（保护已完成冻结）")
            return 1
        import shutil
        shutil.rmtree(BATCH, ignore_errors=True)
        print("cleaned:", BATCH)
        return 0

    budget_config, missing, _allow = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)
    margin_ratio = float(budget_config.margin_ratio)
    assert int(budget_config.request_max_tokens) == REQUEST_MAX_TOKENS
    print(f"预算口径(生产): chars_per_token={cpt} margin_ratio={margin_ratio} "
          f"request_max_tokens={budget_config.request_max_tokens}")

    # 任务来源：28 主 + 7 备（冻结草案登记）
    fd = json.loads((SCR / "from_103948" / "frozen_draft_35_103948.json").read_text(encoding="utf-8"))
    bd = json.loads((SCR / "from_103964" / "backup_draft_103964.json").read_text(encoding="utf-8"))
    main_rows = [t for t in fd["tasks"] if t.get("status") == "READY_FOR_AUTHORIZATION"]
    backup_rows = [t for t in bd["tasks"] if t.get("status") == "BACKUP_READY"]
    backup_rows.sort(key=lambda t: t["backup_no"])  # 冻结顺序（B1..B7）
    assert len(main_rows) == 28, f"主清单应 28 项，实际 {len(main_rows)}"
    assert len(backup_rows) == 7, f"备用应 7 项，实际 {len(backup_rows)}"
    tasks: list[dict] = []
    for t in main_rows:
        tasks.append({"task_id": t["task_id"], "list": "main", "keep": [t["chunk_id"]],
                      "kp": t["kp"], "angle": t["angle"], "draft": t})
    for t in backup_rows:
        tasks.append({"task_id": f"B{t['backup_no']:03d}", "list": "backup",
                      "keep": list(t["keep_chunks"]), "kp": t["kp"], "angle": t["angle"],
                      "draft": t})
    assert len(tasks) == 35

    # 授权语料（93156 口径 batch_corpus 全量）与 per_doc 白名单
    src_corpus = (ROOT / "batch_corpus/corpus.jsonl").read_text(encoding="utf-8")
    corpus_lines = [json.loads(x) for x in src_corpus.splitlines() if x.strip()]
    row_order = {r["chunk_id"]: i for i, r in enumerate(corpus_lines)}
    base_seed = json.loads((ROOT / "batch_corpus/seed_queue.jsonl").read_text(encoding="utf-8").splitlines()[0])
    audit = json.loads((ROOT / "d1_batch_103493" / "doc_authorization_audit_103695.json").read_text(encoding="utf-8"))
    auth_docs = {d["doc_id"] for d in audit["per_doc"] if "授权语料内" in str(d.get("coverage", ""))}
    assert len(auth_docs) == 10, f"授权 doc 应 10，实际 {len(auth_docs)}"

    # 统一登记根复扫（题号占位核对：max=0193，无之后占号）
    uni = ROOT / "registry_qad1/unified_registry/candidates.jsonl"
    nums = []
    for line in uni.read_text(encoding="utf-8").splitlines():
        if line.strip():
            m = re.fullmatch(r"QAD1-(\d+)", json.loads(line)["case"]["case_id"])
            assert m, "登记根存在非 QAD1-n 编号"
            nums.append(int(m.group(1)))
    assert max(nums) == 193 and not [n for n in nums if n > 193], \
        f"登记根占号异常: max={max(nums)}"
    print(f"登记根复扫: {len(nums)} 行，max=QAD1-0193，无 0193 之后占号（新号自 0194 起）")

    # 输入组（35 任务 → 4 组，每组 ≤10 seed）
    BATCH.mkdir(parents=True, exist_ok=True)
    n_groups = math.ceil(len(tasks) / GROUP_SIZE)
    for g in range(n_groups):
        gd = BATCH / f"input_g{g}"
        gd.mkdir(parents=True, exist_ok=True)
        (gd / "corpus.jsonl").write_text(src_corpus, encoding="utf-8")
        (gd / "seed_queue.jsonl").write_text("", encoding="utf-8")
    print(f"输入组: {n_groups} 组 → {BATCH}/input_g*")

    manifest_tasks: dict[str, dict] = {}
    est_rows: list[dict] = []
    drift: list[dict] = []
    for i, t in enumerate(tasks):
        g = min(i // GROUP_SIZE, n_groups - 1)
        gd = BATCH / f"input_g{g}"
        seed_id = f"D1R103965-S{i+1:03d}"
        keep = sorted(dict.fromkeys(t["keep"]), key=lambda c: row_order[c])
        for cid in keep:
            assert cid in row_order, f"{t['task_id']}: chunk 不在授权语料 {cid}"
            assert cid.split("#")[0] in auth_docs, f"{t['task_id']}: doc 未授权 {cid}"
        sq = {
            "seed_id": seed_id, "chunk_ids": keep, "domain": base_seed["domain"],
            "track": base_seed["track"], "scenario": base_seed["scenario"],
            "target_datasets": ["QA-D1"], "quality_score": base_seed.get("quality_score"),
            "sampled_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(gd / "seed_queue.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(sq, ensure_ascii=False) + "\n")
        spec = TaskSpec(
            task_id=t["task_id"], batch_dir=gd, seed_id=seed_id,
            run_id=f"run-103965-{t['task_id']}", keep_chunks=keep,
            restriction_chunks=[], contextual_chunks=[],
            knowledge_point=t["kp"], angle=t["angle"], manual=True,
            manual_reason="103965 冻结清单任务（主清单/备用；每任务一次，不补试）",
        )
        ctx = _make_context(spec)
        idx = build_evidence_unit_index(ctx)
        unit_ids = sorted({u.unit_id for ii in idx.values() for u in ii.units})
        assert unit_ids, f"{t['task_id']}: 零证据单元"
        spec.target_unit_ids = unit_ids
        tgt_text = "\n".join(u.text for ii in idx.values() for u in ii.units)
        prompt = _render_prompt_for_est(spec)
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        # 生产口径复算（与 run_batch est_verify 同公式）
        est = math.ceil(len(prompt) / cpt)
        margin = max(1, math.ceil(est * margin_ratio))
        total = est + REQUEST_MAX_TOKENS + margin
        # F1-F7 预检复核（草案登记 PASS——复算仍须 PASS）
        pre = precheck_task_spec(
            task_id=spec.task_id, knowledge_point=t["kp"], angle=t["angle"],
            keep_chunks=keep, restriction_chunks=[], contextual_chunks=[],
            target_unit_ids=unit_ids, chunk_text={c["chunk_id"]: c.get("text", "")
                                                  for c in corpus_lines}.get,
            target_view_text=tgt_text,
        )
        assert pre.ok, f"{t['task_id']}: F1-F7 复检未过 {pre.findings}"
        # 与冻结草案核对（指纹/参数/预算复算）
        d = t["draft"]
        assert len(prompt) == d["prompt_chars"], \
            f"{t['task_id']}: prompt_chars 复算 {len(prompt)} ≠ 草案 {d['prompt_chars']}"
        assert len(unit_ids) == d["target_unit_count"], \
            f"{t['task_id']}: target_unit_count 复算 {len(unit_ids)} ≠ 草案 {d['target_unit_count']}"
        if (est, margin, total) != (d["est_input_tokens"], d["margin_tokens"], d["budget_total"]):
            drift.append({"task_id": t["task_id"],
                          "draft": [d["est_input_tokens"], d["margin_tokens"], d["budget_total"]],
                          "recomputed": [est, margin, total]})
        manifest_tasks[spec.task_id] = {
            "prompt_sha256": prompt_sha, "model": MODEL,
            "temperature": TEMPERATURE, "seed": SEED, "attempt": 1,
        }
        est_rows.append({
            "task_id": spec.task_id, "list": t["list"], "seed_id": seed_id,
            "group": gd.name, "doc": keep[0].split("#")[0], "target_chunk": keep[0],
            "keep_chunks": keep, "target_unit_ids": unit_ids,
            "kp": t["kp"], "angle": t["angle"],
            "prompt_chars": len(prompt), "est_input_tokens": est,
            "margin_tokens": margin, "budget_total": total,
            "prompt_sha256": prompt_sha,
        })

    main_budget = sum(r["budget_total"] for r in est_rows if r["list"] == "main")
    backup_budget = sum(r["budget_total"] for r in est_rows if r["list"] == "backup")
    planned = main_budget + backup_budget
    assert planned <= PLANNED_BUDGET, \
        f"复算规划预算 {planned} 超授权 {PLANNED_BUDGET}——停止冻结（不得上调）"
    est_rows.sort(key=lambda r: (r["list"] != "main", r["budget_total"]))
    print(f"主清单 Σbudget={main_budget:,}（草案登记 257,905） | "
          f"备用 Σbudget={backup_budget:,}（草案登记 65,776）")
    print(f"合计 {planned:,} ≤ 授权规划 {PLANNED_BUDGET:,} | est 漂移任务数={len(drift)}")

    manifest = {
        "schema_version": "d1-frozen-auth/1",
        "authorization_id": AUTHORIZATION_ID,
        "demand": 103965,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "execution_version": {
            "model": MODEL, "temperature": TEMPERATURE, "seed": SEED,
            "reasoning_effort": "low", "request_max_tokens": REQUEST_MAX_TOKENS,
            "sdk_max_retries": 0, "template": "qa_d1_evidence_units@0.2.4",
            "repo_commit": os.popen("git -C %s rev-parse HEAD" % REPO).read().strip(),
            "entry": "pack_runner.run_batch（freeze_precheck=True；每任务一次调用，不补试）",
        },
        "authorization": {
            "max_requests": 35, "tokens_hard_cap": TOKENS_HARD_CAP,
            "planned_budget_total": planned,
            "policy": "主清单 28 项先行；缺口按备用冻结顺序（B001..B007）替补至净新增 28 道；"
                      "累计净新增 28 道即停；本条授权不含探测/失败补试/正式验证调用",
            "materials": "受控根 batch_corpus（93156 授权口径，10 docs 白名单已核对）",
            "sources": {"main": "103948 frozen_draft READY_FOR_AUTHORIZATION 28 项",
                        "backup": "103964 backup_draft BACKUP_READY 7 项（冻结顺序替补）"},
            "budget_basis": {
                "draft_registered": {"main": 257905, "backup": 65776, "sum": 323681},
                "recomputed_production": {"main": main_budget, "backup": backup_budget,
                                          "sum": planned},
                "formula": f"est=ceil(prompt_chars/{cpt}); margin=ceil(est×{margin_ratio}); "
                           f"total=est+{REQUEST_MAX_TOKENS}+margin",
            },
        },
        "tasks": manifest_tasks,
    }
    mf = BATCH / "frozen_manifest_103965.json"
    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
                  encoding="utf-8", newline="\n")

    ledger = QuotaLedger(BATCH / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(35)
    assert ledger._data["authorized"] == 35

    (BATCH / "est_plan_103965.json").write_text(
        json.dumps({"planned_budget_total": planned,
                    "planned_budget_main": main_budget,
                    "planned_budget_backup": backup_budget,
                    "draft_drift": drift, "tasks": est_rows},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

    print(f"任务数: {len(specs := est_rows)}（主 28 + 备 7）")
    print(f"冻结清单: {mf}")
    print(f"额度账本: {BATCH / 'quota_ledger.json'} (authorized=35)")
    print("est 升序前 3:", [(r["task_id"], r["budget_total"]) for r in est_rows[:3]])
    if drift:
        print("漂移明细（生产公式 2.2/0.1 vs 草案反推中位 2.1992/0.1003）:")
        for d in drift:
            print("  ", d["task_id"], d["draft"], "→", d["recomputed"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
