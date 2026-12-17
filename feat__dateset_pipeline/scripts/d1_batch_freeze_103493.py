"""103493：QA-D1 新生产批次离线冻结（零模型调用）。

产物（全部离线，不发任何 HTTP）：
  1. 登记树：受控根 registry_qad1/98689_registry/candidates.jsonl（98689 权威 39 题占号+去重）
  2. 批输入组：受控根 d1_batch_103493/input_g*/{seed_queue.jsonl, corpus.jsonl}
  3. est/指纹冻结：每任务 target_unit_ids 定位 + 真实渲染 prompt → est(ceil)/prompt_sha256
  4. 冻结授权清单：d1_batch_103493/frozen_manifest_103493.json（frozen_auth 格式）
  5. 独立额度账本：d1_batch_103493/quota_ledger.json（authorized=N，任务数授权）
  6. 预算校验：Σ(est+request_max_tokens+margin) ≤ 1,200,000（ceil 统一口径）

执行参数（用户授权 103493）：GLM-5.3 / temperature 0.0 / seed 20261029 /
reasoning low / max_tokens 8192 / SDK 重试 0。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103493"
DESIGN = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103493/task_design_103493.json")

MODEL = "GLM-5.3"
TEMPERATURE = 0.0
SEED = 20261029
REQUEST_MAX_TOKENS = 8192          # 103493 授权（覆盖 .env 4096——执行进程同样覆盖）
TOKENS_HARD_CAP = 1_200_000
AUTHORIZATION_ID = "auth-qad1-103493-20261201"
BATCH_ID = "B-2026-12-01-D1R2"
GROUP_SIZE = 10                      # _make_context 的 S1BatchReader max_seeds=10

os.environ["OPENKB_S2_LLM_REQUEST_MAX_TOKENS"] = str(REQUEST_MAX_TOKENS)
os.environ["OPENKB_S2_LLM_REASONING_EFFORT"] = "low"
# .env 载入（含 export 前缀形态；值只进进程环境，不打印不落盘）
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
from openkb_eval.datasets.builder.s2_generate.generate import render_units_prompt_with_map  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec, _make_context, _render_prompt_for_est  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402


def main() -> int:
    # --refreeze：spec 构造修正后重冻结（restriction_chunks 不再含目标 chunk——
    # 97190-② 语义：目标单元不得归入 non_goal）。T053 已按旧形态真实消耗 1 次
    # 授权（usage=1156，已 DONE 留痕）——按"每任务一次不补试"从清单剔除，
    # 77 授权 = T053 已用 1 次 + 新清单 76 任务。runs/ 与 quota_ledger 保留不动。
    REFREEZE = "--refreeze" in sys.argv
    EXCLUDE_TIDS = {"T053"} if REFREEZE else set()
    if "--clean" in sys.argv:  # 仅冻结未完成时的半成品清理（已有账本/清单时拒绝）
        if (BATCH / "frozen_manifest_103493.json").exists():
            print("冻结清单已存在——拒绝 --clean（保护已完成冻结）")
            return 1
        import shutil
        shutil.rmtree(BATCH, ignore_errors=True)
        print("cleaned:", BATCH)
        return 0
    budget_config, missing, allow = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)
    margin_ratio = float(budget_config.margin_ratio)
    assert int(budget_config.request_max_tokens) == REQUEST_MAX_TOKENS, \
        f"REQUEST_MAX_TOKENS 应为 {REQUEST_MAX_TOKENS}，实际 {budget_config.request_max_tokens}"
    print(f"预算口径: chars_per_token={cpt} margin_ratio={margin_ratio} request_max_tokens={budget_config.request_max_tokens}")

    design = json.loads(DESIGN.read_text(encoding="utf-8"))
    tasks = [t for t in design["tasks"] if t["tid"] not in EXCLUDE_TIDS]
    if EXCLUDE_TIDS:
        print(f"refreeze：剔除已消耗授权任务 {sorted(EXCLUDE_TIDS)}（真实调用 1 次已留痕，不补试）")
    print(f"任务设计: {len(tasks)} 项")

    # ① 98689 权威 39 题登记树（占号 + question 级去重登记；不进 git）
    reg_dir = ROOT / "registry_qad1" / "98689_registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    reg_file = reg_dir / "candidates.jsonl"
    if not reg_file.exists():
        import zipfile
        with zipfile.ZipFile(ROOT / "s4-handoff-20261126/original/实际题目交付_李悦审阅_98689.zip") as zf:
            rows = []
            for n in zf.namelist():
                if n.endswith("QA-D1_全部题目_最新完整版.jsonl"):
                    for line in zf.read(n).decode("utf-8").splitlines():
                        if line.strip():
                            r = json.loads(line)
                            q = r.get("question")
                            if not q or "假模型测试产出" in str(q):
                                continue
                            rows.append({"case": {
                                "case_id": r.get("case_id"), "dataset_id": "QA-D1",
                                "question": q, "paraphrases": r.get("paraphrases") or [],
                            }, "trace": {"source": f"98689zip/{n}", "registered_by": 103493}})
            reg_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n",
                                encoding="utf-8", newline="\n")
    reg_count = sum(1 for x in reg_file.read_text(encoding="utf-8").splitlines() if x.strip())
    print(f"登记树 98689: {reg_count} 题（{reg_file}）")

    # ② 批输入组（每组 ≤10 seed；corpus 全量复制——授权边界=受控根 batch_corpus）
    if REFREEZE:
        import shutil as _sh
        for g in BATCH.glob("input_g*"):
            _sh.rmtree(g)
        for f in ("frozen_manifest_103493.json", "est_plan_103493.json"):
            (BATCH / f).unlink(missing_ok=True)
        print("refreeze：重写输入组/清单/est 计划（runs/ 与 quota_ledger.json 保留）")
    src_corpus = (ROOT / "batch_corpus/corpus.jsonl").read_text(encoding="utf-8")
    corpus_lines = [json.loads(x) for x in src_corpus.splitlines() if x.strip()]
    by_cid = {r["chunk_id"]: r for r in corpus_lines}
    base_seed = json.loads((ROOT / "batch_corpus/seed_queue.jsonl").read_text(encoding="utf-8").splitlines()[0])
    n_groups = math.ceil(len(tasks) / GROUP_SIZE)
    for g in range(n_groups):
        gd = BATCH / f"input_g{g}"
        gd.mkdir(parents=True, exist_ok=True)
        (gd / "corpus.jsonl").write_text(src_corpus, encoding="utf-8")
        (gd / "seed_queue.jsonl").write_text("", encoding="utf-8")
    specs: list[TaskSpec] = []
    row_order = {r["chunk_id"]: i for i, r in enumerate(corpus_lines)}
    for t in tasks:
        i = design["tasks"].index(t)  # seed 编号锚定 design 原始序号（refreeze 过滤不变号）
        g = min(i // GROUP_SIZE, n_groups - 1)
        gd = BATCH / f"input_g{g}"
        seed_id = f"D1R103493-S{i+1:03d}"
        chunk_ids = [f"{t['doc']}#{t['target']}"] + [f"{t['doc']}#{c}" for c in t["ctx"]]
        # keep 按 corpus 行序（=原文序）排列——evidence index 的窗口邻接证明
        # （token_end-token_start）依赖原文序；target 位置由 restriction_chunks 标识
        keep = sorted(dict.fromkeys(chunk_ids), key=lambda c: row_order[c])
        for cid in keep:
            assert cid in by_cid, f"chunk 不存在: {cid}"
        sq = {
            "seed_id": seed_id, "chunk_ids": keep, "domain": base_seed["domain"],
            "track": base_seed["track"], "scenario": base_seed["scenario"],
            "target_datasets": ["QA-D1"],
            "quality_score": base_seed.get("quality_score"),
            "sampled_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(gd / "seed_queue.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(sq, ensure_ascii=False) + "\n")
        specs.append(TaskSpec(
            task_id=t["tid"], batch_dir=gd, seed_id=seed_id,
            run_id=f"run-103493-{t['tid']}", keep_chunks=keep,
            restriction_chunks=[],  # 103493 修正：目标 chunk 不入 RESTRICTIONS（97190-② non_goal 语义）
            contextual_chunks=[f"{t['doc']}#{c}" for c in t["ctx"]],
            knowledge_point=t["kp"], angle=t["angle"],
            manual=False, manual_reason="103493 冻结清单任务（授权不补试，每任务一次）",
        ))
    print(f"输入组: {n_groups} 组（{BATCH}/input_g*）")

    # ③ target_unit_ids 定位 + 真实渲染 → est + prompt 指纹
    manifest_tasks: dict[str, dict] = {}
    est_rows = []
    from openkb_eval.datasets.builder.s2_generate.evidence_units import _has_table_header  # noqa: E402

    def _nearest_header_chunk(doc_id: str, before_cid: str) -> str | None:
        """同 doc 内行序早于 before_cid 的最近表头 chunk（表格可解释性配套）。"""
        doc_chunks = [r for r in corpus_lines if r["doc_id"] == doc_id]
        target_pos = row_order[before_cid]
        cands = [r for r in doc_chunks
                 if row_order[r["chunk_id"]] < target_pos and _has_table_header(r["text"])]
        return cands[-1]["chunk_id"] if cands else None

    for spec in specs:
        _t_design = next(t for t in tasks if t["tid"] == spec.task_id)
        target_cid = f"{_t_design['doc']}#{_t_design['target']}"
        # 表格可解释性门（94865-③）：组合缺表头时补最近前置表头 chunk（限 1 个）
        # 再重建索引；仍失败即上抛（设计层面调整，不猜测拼接）
        for _attempt in range(2):
            try:
                ctx = _make_context(spec)
                idx = build_evidence_unit_index(ctx)
                break
            except ValueError as exc:
                if _attempt == 0 and "表头" in str(exc):
                    doc_id = target_cid.split("#")[0]
                    header = _nearest_header_chunk(doc_id, target_cid)
                    assert header, f"{spec.task_id}: 表格门失败且无前置表头可补——{exc}"
                    keep = sorted(set(spec.keep_chunks) | {header}, key=lambda c: row_order[c])
                    spec.keep_chunks = keep
                    spec.contextual_chunks = sorted(
                        set(spec.contextual_chunks) | {header}, key=lambda c: row_order[c])
                    # 同步追加到 seed_queue 行（重写该组 seed_queue 尾行）
                    gd = spec.batch_dir
                    lines = [x for x in (gd / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
                    hit = [j for j, x in enumerate(lines) if json.loads(x)["seed_id"] == spec.seed_id]
                    assert len(hit) == 1, f"{spec.task_id}: seed 行定位失败"
                    row = json.loads(lines[hit[0]])
                    row["chunk_ids"] = keep
                    lines[hit[0]] = json.dumps(row, ensure_ascii=False)
                    (gd / "seed_queue.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
                else:
                    raise ValueError(f"{spec.task_id}: {exc}") from exc
        doc_units = idx[target_cid.split("#")[0]]
        units_in_target = [u for u in doc_units.units if u.chunk_id == target_cid]
        assert units_in_target, f"{spec.task_id}: 目标 chunk 无证据单元 {target_cid}"
        spec.target_unit_ids = [u.unit_id for u in units_in_target]
        prompt = render_units_prompt_with_map(
            ctx, idx, frozenset(spec.restriction_chunks), frozenset(spec.contextual_chunks),
            spec.knowledge_point, spec.angle, frozenset(spec.target_unit_ids))
        est = math.ceil(len(prompt) / cpt)
        margin = max(1, math.ceil(est * margin_ratio))
        total = est + REQUEST_MAX_TOKENS + margin
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        manifest_tasks[spec.task_id] = {
            "prompt_sha256": prompt_sha, "model": MODEL,
            "temperature": TEMPERATURE, "seed": SEED, "attempt": 1,
        }
        est_rows.append({"task_id": spec.task_id, "seed_id": spec.seed_id, "doc": target_cid.split("#")[0],
                         "target_chunk": target_cid, "target_unit_ids": spec.target_unit_ids,
                         "prompt_chars": len(prompt), "est_input_tokens": est,
                         "margin_tokens": margin, "budget_total": total,
                         "prompt_sha256": prompt_sha})
        # est 核对入口一致性（run_batch est_verify 同口径）
        est_check = math.ceil(len(_render_prompt_for_est(spec)) / cpt)
        assert est_check == est, f"{spec.task_id}: est 不一致 {est} vs {est_check}"

    est_rows.sort(key=lambda r: r["budget_total"])
    planned = sum(r["budget_total"] for r in est_rows)
    assert planned <= TOKENS_HARD_CAP, f"规划预算 {planned} 超过硬上限 {TOKENS_HARD_CAP}"
    assert len(specs) <= 100, f"任务数 {len(specs)} 超 100 上限"

    # ④ 冻结授权清单
    manifest = {
        "schema_version": "d1-frozen-auth/1",
        "authorization_id": AUTHORIZATION_ID,
        "demand": 103493,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "execution_version": {
            "model": MODEL, "temperature": TEMPERATURE, "seed": SEED,
            "reasoning_effort": "low", "request_max_tokens": REQUEST_MAX_TOKENS,
            "sdk_max_retries": 0, "template": "qa_d1_evidence_units@0.2.4",
            "repo_commit": os.popen("git -C %s rev-parse HEAD" % REPO).read().strip(),
            "entry": "pack_runner.run_batch（每任务一次调用，不补试）",
        },
        "authorization": {
            "max_requests": len(specs), "tokens_hard_cap": TOKENS_HARD_CAP,
            "planned_budget_total": planned,
            "materials": "受控根 batch_corpus（187 chunks/10 docs，93156 授权口径）",
            "excludes": "探测/失败补试/正式验证调用不在授权内",
        },
        "tasks": manifest_tasks,
    }
    mf = BATCH / "frozen_manifest_103493.json"
    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

    # ⑤ 独立额度账本（authorized=任务数；其他历史暂停/额度不自动恢复）
    ledger = QuotaLedger(BATCH / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(len(specs) + len(EXCLUDE_TIDS))
    assert ledger._data["authorized"] == len(specs) + len(EXCLUDE_TIDS), \
        f"授权额度 {ledger._data['authorized']} 应=清单 {len(specs)}+已消耗 {len(EXCLUDE_TIDS)}"

    # est 明细落盘
    (BATCH / "est_plan_103493.json").write_text(
        json.dumps({"planned_budget_total": planned, "tasks": est_rows}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")

    print(f"任务数: {len(specs)}（≤100）")
    print(f"规划预算: {planned:,} ≤ 硬上限 {TOKENS_HARD_CAP:,}")
    print(f"est 分布: min={est_rows[0]['est_input_tokens']} max={est_rows[-1]['est_input_tokens']} "
          f"mean={sum(r['est_input_tokens'] for r in est_rows)//len(est_rows)}")
    print(f"冻结清单: {mf}")
    print(f"额度账本: {BATCH/'quota_ledger.json'} (authorized={len(specs)})")
    print("est 升序前 3:", [(r['task_id'], r['budget_total']) for r in est_rows[:3]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
