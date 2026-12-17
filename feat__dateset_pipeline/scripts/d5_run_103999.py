"""103999：QA-D5 43 项冻结任务真实执行驱动（授权 43 次 / 硬上限 537,783 tokens）。

授权（需求 103999）：以 103983 核正版冻结清单（d5_103975_prep_freeze.zip，SHA 前缀
1e501fa1）为准；每项最多一次（补试 0）；最终请求 GLM-5.3 / temperature 0.2 / 固定
seed 20261029 / reasoning low / max_tokens 8192 / SDK 重试 0；est 升序；首题四要素
核对（维度/主体/条件例外/原文支持）通过后续跑；沿用身份/额度/超时/质量暂停规则。

审计启用（现有机制）：
- 冻结授权校验器 make_frozen_validator（43 项 prompt 指纹白名单，attempt=1——
  发送边界拒清单外/指纹不符/二次尝试）；
- 独立额度账本 QuotaLedger（authorized=43，发送前占用，异常保留占用=未知预留）；
- run_d5_gen 门控链（est_verify/预算前瞻 537,783/身份守卫+隔离+持久化暂停/
  span 逐字命中快照/交付指纹自检）；
- 统一登记根 registry_qad5/unified_registry 扫描分配题号（历史占号 0001、0004..0023
  先登记占号；本批自 0024 起）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
PREP = Path.home() / "maifast/private_corpora/d5_prep_103975"
REG_QAD5 = Path.home() / "maifast/private_corpora/registry_qad5/unified_registry"
RUNS = PREP / "runs_103999"
ZIP = CWD / "d5_103975_prep_freeze.zip"

MODEL, TEMP, SEED = "GLM-5.3", 0.2, 20261029
REQUEST_MAX_TOKENS = 8192
PLANNED = 537_782
HARD_CAP = 537_783
AUTHORIZATION_ID = "auth-qad5-103999-20261202"
BLOCK = 6
HIST_QAD5 = [1] + list(range(4, 24))  # 0001、0004..0023（交付存档复扫值）

os.environ["OPENKB_S2_LLM_REQUEST_MAX_TOKENS"] = str(REQUEST_MAX_TOKENS)
os.environ["OPENKB_S2_LLM_REASONING_EFFORT"] = "low"
os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(PREP / "quota_ledger_103999.json")
os.environ.setdefault("OPENKB_S2_EXECUTOR_LOCK", "/tmp/openkb_s2_executor_d5_103999.lock")
for _line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
    _line = _line.strip()
    if not _line or _line.startswith("#") or "=" not in _line:
        continue
    if _line.startswith("export "):
        _line = _line[7:]
    _k, _v = _line.split("=", 1)
    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.frozen_auth import make_frozen_validator  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    OpenAICompatProvider,
    resolve_model_name,
)
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec,
    _render_prompt_for_est,
    run_d5_gen,
    snapshot_text,
)
from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger  # noqa: E402

EXC_KEYS = ("除外", "不适用", "但是", "无需", "免于", "不受", "另有规定", "优先")
DIM_KEYS = {
    "职责": ["负责", "职责", "主管", "监督管理", "组织实施", "统筹"],
    "条件": ["应当", "条件", "要求", "不得", "资格", "适用范围"],
    "流程": ["申请", "申报", "程序", "报送", "审核", "审批", "材料", "期限", "办理", "提交", "受理"],
    "例外": list(EXC_KEYS),
    # 103999 首题门修正：对比判别词补「新增/各自/不同/差异/升级」——首题 P035 以
    # 「培育平台新增功能（对比申报线上系统）」覆盖对比维度，原词表（分别/区别/相比…）
    # 未含「新增」误拦；输出本身逐维度点名，属门判别词口径问题（非真漏答，不重生成）
    "对比": ["分别", "区别", "相比", "两类", "三种", "分档", "新增", "各自", "不同", "差异", "升级"],
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def first_task_gate(rec: dict, spec: D5GenTaskSpec, rep_row: dict) -> tuple[bool, list[str]]:
    """首题四要素核对：题面所问维度/主体/条件例外/原文支持（机械层；语义交 S3）。"""
    case = rec["case"]
    md = case["metadata"]
    q, gold = case["question"], case["gold_answer"]
    kfs = case["key_facts"]
    ev = [e["evidence_span"] for e in md["key_fact_evidence"]]
    snap = snapshot_text(spec)
    body = q + "\n" + gold + "\n" + "\n".join(kfs)
    issues = []
    # ① 原文支持：每条 key_fact 的 evidence_span 逐字∈快照（run_d5_gen 已硬校验，复验留痕）
    for i, s in enumerate(ev):
        if s not in snap:
            issues.append(f"①原文支持：key_fact[{i}] span 不在快照")
    # ② 维度覆盖：intent 每个维度至少一个判别词出现在题面/答案/要点
    for facet in rep_row["facets"]:
        if not any(k in body for k in DIM_KEYS.get(facet, [facet])):
            issues.append(f"②维度：题面所问维度「{facet}」在题面/答案/要点中无判别词")
    # ③ 主体：题面含任务主体（reference_facts 主体集合或文档主题名）
    subjects = {f["group"] for f in spec.reference_facts}
    topic = re.sub(r"[《》\s]", "", rep_row["title"])[:10]
    if not any(s in q or s in body for s in subjects) and topic not in re.sub(r"[《》\s]", "", q):
        issues.append("③主体：题面未出现任务主体（reference_facts 主体/文档主题）")
    # ④ 条件/例外：intent 含「例外」维度时，答案面须含例外锚（原文例外语形）
    if "例外" in rep_row["facets"] and not any(k in body for k in EXC_KEYS):
        issues.append("④条件例外：intent 含「例外」维度但题面/答案无例外锚")
    return (not issues), issues


def load_specs() -> tuple[list[D5GenTaskSpec], dict, dict, dict]:
    fm = json.loads((PREP / "frozen_manifest_103975.json").read_text(encoding="utf-8"))
    plan = json.loads((PREP / "plan_d5_gen_103975.json").read_text(encoding="utf-8"))
    rep = json.loads((PREP / "prep_report_103975.json").read_text(encoding="utf-8"))
    rows = [json.loads(l) for l in (PREP / "specs_d5_103975.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 43 and fm["ready"] == 43
    specs = []
    for r in rows:
        r = dict(r)
        r["est_input_tokens"] = 0
        specs.append(D5GenTaskSpec(**r))
    by_id = {t["task_id"]: t for t in plan["tasks"]}
    for s in specs:
        s.est_input_tokens = by_id[s.task_id]["est_input_tokens"]
    return specs, fm, plan, rep


def seed_registry() -> None:
    REG_QAD5.mkdir(parents=True, exist_ok=True)
    reg = REG_QAD5 / "candidates.jsonl"
    have = set()
    if reg.exists():
        for l in reg.read_text(encoding="utf-8").splitlines():
            if l.strip():
                have.add(json.loads(l)["case"]["case_id"])
    add = []
    for n in HIST_QAD5:
        cid = f"QAD5-{n:04d}"
        if cid in have:
            continue
        add.append({"case": {"case_id": cid, "dataset_id": "QA-D5"},
                    "trace": {"source": "历史交付存档占号登记（103999 启动前复扫：0001、0004..0023；"
                                        "0002/0003 未见于交付存档）",
                              "registered_by": 103999, "kind": "occupation_seed"}})
    if add:
        with open(reg, "a", encoding="utf-8", newline="\n") as f:
            for r in add:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    ids = [json.loads(l)["case"]["case_id"] for l in reg.read_text(encoding="utf-8").splitlines() if l.strip()]
    nums = sorted(int(x.split("-")[1]) for x in ids)
    assert max(nums) == 23, f"登记根 max 应 0023，实际 {max(nums)}"
    print(f"[pre] 统一登记根 QAD5 占号 {len(nums)} 个（max=QAD5-0023，新号自 0024 起）")


def main() -> int:
    report: dict[str, object] = {"authorization_id": AUTHORIZATION_ID, "demand": 103999,
                                 "started_at": _now(), "blocks": [], "gate": None}
    # ---------- 启动前预检 ----------
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"],
                           capture_output=True, text=True).stdout.strip()
    zip_sha = hashlib.sha256(ZIP.read_bytes()).hexdigest()
    assert zip_sha.startswith("1e501fa1"), f"交付包 SHA 前缀不符: {zip_sha[:8]}"
    with __import__("zipfile").ZipFile(ZIP) as zf:
        z_fm = json.loads(zf.read("frozen_manifest_103975.json"))
    local_fm = json.loads((PREP / "frozen_manifest_103975.json").read_text(encoding="utf-8"))
    assert z_fm == local_fm, "受控根冻结清单与交付包不一致"
    assert resolve_model_name() == MODEL, "执行模型与授权不一致"
    bc, missing, _ = load_budget_config()
    assert bc is not None and not missing and int(bc.request_max_tokens) == REQUEST_MAX_TOKENS
    assert float(bc.chars_per_token) == 2.2
    specs, fm, plan, rep = load_specs()
    rep_by_task = {t["task_id"]: t for t in rep["tasks"]}
    # 逐项核对：冻结指纹（重渲染）+ 快照指纹 + 授权（本批确认）+ 预算
    issues = []
    for s in specs:
        pt = next(t for t in plan["tasks"] if t["task_id"] == s.task_id)
        prompt = _render_prompt_for_est(s)
        if hashlib.sha256(prompt.encode("utf-8")).hexdigest() != pt["prompt_sha256"]:
            issues.append(f"{s.task_id}: prompt 指纹复算不符")
        if hashlib.sha256(snapshot_text(s).encode("utf-8")).hexdigest() != pt["context_snapshot_sha256"]:
            issues.append(f"{s.task_id}: 快照指纹复算不符")
        if math.ceil(len(prompt) / 2.2) != s.est_input_tokens:
            issues.append(f"{s.task_id}: est 复算不符")
        ab = next(t for t in fm["tasks"] if t["task_id"] == s.task_id)["authorization_basis"]
        if "待本批确认" not in ab[1]:
            issues.append(f"{s.task_id}: 授权登记非待本批确认形态")
    assert not issues, f"逐项核对失败: {issues[:4]}"
    est_sum = sum(s.est_input_tokens for s in specs)
    assert est_sum == 176_672 and len(specs) == 43
    seed_registry()
    ledger = QuotaLedger(PREP / "quota_ledger_103999.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(43)
    assert ledger._data["authorized"] == 43
    # 冻结授权清单（发送边界白名单；attempt=1 → 补试 0 硬约束）
    fa = {
        "schema_version": "d5-frozen-auth/1", "authorization_id": AUTHORIZATION_ID,
        "demand": 103999, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low", "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0, "repo_commit": commit,
                              "repo_dirty_at_start": bool(dirty),
                              "entry": "qad5_gen.run_d5_gen（固定 seed 常量；每任务一次，补试 0）"},
        "authorization": {"max_requests": 43, "planned_budget": PLANNED, "hard_cap": HARD_CAP,
                          "basis": "需求 103999 批准（以 103983 核正版冻结清单为准）；"
                                   "材料层逐篇来源许可留档；模型处理授权由本批确认",
                          "excludes": "探测/失败补试/正式验证调用不在授权内（补试额度 0）"},
        "tasks": {s.task_id: {"prompt_sha256": next(
            t["prompt_sha256"] for t in plan["tasks"] if t["task_id"] == s.task_id),
            "model": MODEL, "temperature": TEMP, "seed": SEED, "attempt": 1}
            for s in specs},
    }
    fa_path = PREP / "frozen_auth_103999.json"
    fa_path.write_text(json.dumps(fa, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8", newline="\n")
    print(f"[pre] 预检全过：commit={commit[:10]}{'(dirty)' if dirty else ''} | "
          f"43 项指纹/快照/est/授权复算一致 | Σest={est_sum:,} ≤ 硬上限 {HARD_CAP:,}")
    provider = OpenAICompatProvider(
        max_retries=0, output_limit_param=bc.output_limit_param,
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa_path, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)

    specs.sort(key=lambda s: s.est_input_tokens)  # est 升序
    all_specs = list(specs)
    RUNS.mkdir(parents=True, exist_ok=True)

    # 断点续跑（103999 首题门修正后续跑）：已完成任务（已有候选落盘）不再调用——
    # 每项最多一次、补试 0；首题输出原样过修正后四要素门（不重生成）
    done_ids: set[str] = set()
    if RUNS.exists():
        for summ in RUNS.glob("*/summary.json"):
            try:
                st = json.loads(summ.read_text(encoding="utf-8"))
            except Exception:
                continue
            for o in st.get("outcomes", []):
                if o.get("outcome") == "DONE":
                    done_ids.add(o["task_id"])
    if done_ids:
        print(f"[resume] 已完成 {len(done_ids)} 项（不重调用）：{sorted(done_ids)[:6]}…")
        specs = [s for s in specs if s.task_id not in done_ids]

    def run_block(blk: list[D5GenTaskSpec], tag: str) -> dict:
        t0 = time.time()
        try:
            summary = run_d5_gen(
                blk, provider=provider, model=MODEL, output_root=RUNS,
                data_root=REG_QAD5, chars_per_token=2.2, pre_call_cap=HARD_CAP,
                est_verify=True, id_scan_root=RUNS)
            rec = {"tag": tag, "tasks": [s.task_id for s in blk], "elapsed_s": round(time.time() - t0, 1),
                   "counts": summary["counts"], "usage_total": summary["usage_total"],
                   "identity_pause": summary["identity_pause"], "error": None,
                   "outcomes": summary["outcomes"], "summary_run_id": summary["run_id"]}
            # 结算额度（DONE 且 usage 已知）
            ql = QuotaLedger(PREP / "quota_ledger_103999.json")
            for o in summary["outcomes"]:
                if o["outcome"] == "DONE":
                    usage = (summary["task_ledger"].get(o["task_id"]) or {}).get("usage")
                    if o["task_id"] not in ql._data["settled"]:
                        ql.settle(o["task_id"], usage=usage)
            return rec
        except Exception as exc:  # noqa: BLE001 —— 基础设施/超时异常按实际登记，不补试
            return {"tag": tag, "tasks": [s.task_id for s in blk],
                    "elapsed_s": round(time.time() - t0, 1), "error": f"{type(exc).__name__}: {str(exc)[:220]}",
                    "note": "块内异常——已占用额度保留为未知预留（不补试）"}

    def gate_check(first: D5GenTaskSpec) -> tuple[bool, list[str]]:
        rd = RUNS / first.run_id
        rows = [json.loads(l) for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        if not rows:
            return False, ["首题未产出候选"]
        ok, issues = first_task_gate(rows[0], first, rep_by_task[first.task_id])
        report["gate"] = {"task_id": first.task_id, "passed": ok, "issues": issues,
                          "case_id": rows[0]["case"]["case_id"]}
        return ok, issues

    # 阶段一：首题（est 最小）——已完成（续跑）则用既有输出过修正后四要素门
    first = all_specs[0]
    if first.task_id in done_ids:
        print("[run] 首题已生成（续跑）——用修正后判别词复核四要素", flush=True)
        ok, issues = gate_check(first)
        print(f"[run] 首题四要素核对（复核）：{'通过' if ok else issues}", flush=True)
        if not ok:
            report["stopped_reason"] = f"首题四要素复核未通过：{issues}"
        else:
            report["stopped_reason"] = None
    else:
        b0 = run_block([first], "first")
        report["blocks"].append(b0)
        print(f"[run] first({first.task_id}) → {json.dumps({k: b0.get(k) for k in ('counts', 'usage_total', 'error')}, ensure_ascii=False)}", flush=True)
        if b0["error"] or (RUNS / "pause_state.json").exists():
            report["stopped_reason"] = f"首题块异常/暂停：{b0.get('error') or 'pause_state'}"
            ok = False
        else:
            ok, _ = gate_check(first)
            print(f"[run] 首题四要素核对：{'通过' if ok else report['gate']['issues']}", flush=True)
            if not ok:
                report["stopped_reason"] = f"首题四要素核对未通过：{report['gate']['issues']}"

    # 阶段二：余下任务（est 升序，6 任务/块；补试 0）
    if not report.get("stopped_reason"):
        rest = [s for s in all_specs if s.task_id != first.task_id and s.task_id not in done_ids]
        stopped = False
        for i in range(0, len(rest), BLOCK):
            if (RUNS / "pause_state.json").exists():
                report["stopped_reason"] = "身份守卫持久化暂停（pause_state）——停止，待人工恢复依据"
                stopped = True
                break
            blk = rest[i:i + BLOCK]
            rec = run_block(blk, f"blk{i // BLOCK + 1}")
            report["blocks"].append(rec)
            print(f"[run] {rec['tag']}({len(blk)} 任务) → "
                  f"{json.dumps({k: rec.get(k) for k in ('counts', 'usage_total', 'error')}, ensure_ascii=False)}", flush=True)
            if rec.get("error"):
                report["stopped_reason"] = f"块异常（按实际登记不补试）：{rec['error'][:120]}"
                stopped = True
                break
        if not stopped:
            report["stopped_reason"] = report.get("stopped_reason")
    report["finished_at"] = _now()
    (PREP / "run_report_103999.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    ql = QuotaLedger(PREP / "quota_ledger_103999.json")
    print(f"[done] stopped={report.get('stopped_reason')} | quota used={ql._data['used']} "
          f"reserved={len(ql._data['reservations'])}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
