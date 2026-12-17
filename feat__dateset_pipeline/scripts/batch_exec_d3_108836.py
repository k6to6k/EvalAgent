# -*- coding: utf-8 -*-
"""109185：QA-D3 新批（S1 新材料独立链）复核定批 + 执行入口（总分支）。

零模型调用（本轮=离线预检+复核定批）；过门任务等明确授权后一次开跑：
  预检即止：python3 scripts/batch_exec_d3_108836.py（缺省=复核+预检）
  授权执行：明确授权后 D3_EXEC=1 运行（独立账本 authorized=过门数随授权建立）

复核面（109185 指示，对 109168 定批 258 链逐题）：
  ① 题面泄露：P2 词表 + hop2 证据核心片段（≥12 连续字）不得出现在题面；
  ② 两跳必要性：P1/P1b 两侧全文消融（单篇自足即拦）；
  ③ 证据支持同一结论：hop1 结论 a_yields 被 a_criterion 支撑
     （数字锚全命中或 LCS≥60%——复用送审前核对 clause_supported）；
     a_criterion/b_consume 逐字∈原文（P3）；
  ④ 109168 文本检查：review_question_hygiene（异常标点/邻接重词/括号重述/
     整段重复/代码围栏/繁体残字/内部字段名串入）；
  ⑤ 实际 prompt 与冻结指纹核对：重渲染 sha == 109168 冻结 prompt_sha256；
     hop excerpt 逐字节复用且逐字∈现场原文。
问题逐题登记（issue_registry）；按最终过门数量成批 → d3_batch_final_109185.zip
（deterministic；执行绑定本件）。题号：QAD3 复扫 gen_run（max=0028）→
新号自 QAD3-0029 起。执行参数：GLM-5.3 / temperature 0.0 / seed 20261110
（run_qad3_generation D3 既有口径）/ reasoning low / max_tokens 8192 /
SDK 重试 0；每 10 项检查点；每题一次零补试。
运行目录/独立账本：
  customer-private/gen_run/batch_exec_d3_108836/{quota_ledger.json,checkpoint.json,...}
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = CWD / "customer-private"
GEN_RUN = CP / "gen_run"
RUN_DIR = GEN_RUN / "batch_exec_d3_108836"
SPECS_IN = CWD / "d3_specs_109168.zip"
SPECS_IN_SHA = ("35ad6c9a92c1aa9b14acd4363cb98f720d588847bf2efedae6303a0c177"
                "1dc21")
#: 109491 最终冻结件（220 题=T087/T154 按 109185 证据完整性门退回；S1 定版
#: 语料复验坐标/实发 prompt 全过；确定性容器）。109185 件（222 题，
#: 6abf262b…）保留于 CWD 原 path 及 .preserved_109196 快照，历史复核路径
#: review_and_freeze() 仍指向旧件（仅供追溯，预检不再调用）。
FREEZE_OUT_109185 = CWD / "d3_batch_final_109185.zip"
FREEZE_OUT = CWD / "d3_batch_final_109491.zip"
S1_ZIP = CWD / "S2全量交付包_池内全部批次_给祖堃_20261206.zip"
S1_ZIP_SHA = ("ed94a5577e796a3aa9629511ecebe22480abeb9a4a5181b57ac59fea37"
              "46f656")
CACHE = CP / "gen_run/d3_pipeline_105440/chain_cache_v1.json"

DEMAND = 108836
MODEL, TEMP, SEED = "GLM-5.3", 0.0, 20261110  # D3 既有口径（run_qad3_generation 默认）
REQUEST_MAX_TOKENS = 8192
CHECKPOINT_EVERY = 10
#: 定批件确定性容器指纹（109191 修复：zipfile 缺省写当前时间戳致 SHA 漂移；
#: 成员内容自 SHA 断言输入纯函数推导、连跑字节一致——固定 date_time 后
#: 全件 SHA 可复现。首版 b922ed45… 系当时时间戳容器，不可复现，已停跑
#: 待授权方改绑本常量）。
#: 109491：T087/T154 退回后按 220 题重打最终件（S1 定版语料复验过），
#: 常量改绑 109491 件。
FREEZE_SHA256 = ("0e01ee42d844fdd3f7419f23d76ee7832c312f20ac6f378c5b730f5d4"
                 "1abd072")

os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", str(REQUEST_MAX_TOKENS))
os.environ.setdefault("OPENKB_S2_LLM_REASONING_EFFORT", "low")
os.environ.setdefault("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
os.environ.setdefault("OPENKB_S2_LLM_BUDGET_MARGIN_RATIO", "0.05")
os.environ.setdefault("OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM", "max_tokens")
os.environ.setdefault("OPENKB_S2_LLM_TIMEOUT_SECONDS", "120")
_ENVF = REPO / ".env"
if _ENVF.exists():
    for _line in _ENVF.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        if _line.startswith("export "):
            _line = _line[7:]
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    BridgeChain, _key_fragments, pre_freeze_checks,
    mine_explicit_reference_chains, mine_term_definition_chains)
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported, review_question_hygiene)
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt, scan_qad3_allocated_ids)
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    ChainReviewCache, corpus_fingerprint, per_doc_fingerprints)

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m109168 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m109168)
_spec.loader.exec_module(m109168)  # noqa: PLC2801 （只复用 load_corpus）
load_corpus = m109168.load_corpus


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def scan_qad3_max() -> int:
    ids = [c for c in scan_qad3_allocated_ids(GEN_RUN) if c.startswith("QAD3-")]
    return max(int(c.rsplit("-", 1)[1]) for c in ids) if ids else 0


def scan_history_prompt_shas() -> set[str]:
    shas: set[str] = set()
    for f in GEN_RUN.glob("**/provider_calls.jsonl"):
        if RUN_DIR in f.parents:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                shas.add(json.loads(line).get("prompt_sha256") or "")
            except Exception:  # noqa: BLE001
                continue
    shas.discard("")
    return shas


def load_specs_in() -> list[dict]:
    assert sha_b(SPECS_IN.read_bytes()) == SPECS_IN_SHA, "109168 定批件 SHA 不符"
    with zipfile.ZipFile(SPECS_IN) as zf:
        man = json.loads(zf.read("d3_specs_109168_manifest.json"))
        tasks = json.loads(zf.read("d3_specs_109168_tasks_detail.json"))["tasks"]
    assert len(tasks) == 258 and man["corpus"]["chain_pool_recheck"] == {
        "explicit_reference": 317, "term_definition": 1296}
    return tasks


def review_and_freeze() -> tuple[list[dict], dict]:
    """复核 258 链（泄露/两跳/证据支撑/文本检查/指纹）→ 定批冻结件。"""
    docs = load_corpus()
    assert len(docs) == 1023
    ref_chains = mine_explicit_reference_chains(docs)
    def_chains = mine_term_definition_chains(docs)
    assert (len(ref_chains), len(def_chains)) == (317, 1296)
    tasks = load_specs_in()

    pass_tasks, issues = [], []
    for t in tasks:
        tid, q = t["task_id"], t["question"]
        row = {"task_id": tid, "chain_id": t["chain_id"], "issues": []}
        a_text, b_text = docs.get(t["doc_a_id"], ""), docs.get(t["doc_b_id"], "")
        # ⑤ 指纹核对
        prompt = build_qad3_gen_prompt(tid, t["doc_a_id"], t["hop1_excerpt"],
                                       t["doc_b_id"], t["hop2_excerpt"])
        if sha(prompt) != t["prompt_sha256"] \
                or t["hop1_excerpt"] not in a_text or t["hop2_excerpt"] not in b_text:
            row["issues"].append({"gate": "FINGERPRINT", "level": "hard"})
        # ②③ P1/P1b/P3/P4/P5/P6（题面在场）
        ch = BridgeChain(chain_id=t["chain_id"], a_doc_id=t["doc_a_id"],
                         b_doc_id=t["doc_b_id"], bridge_source=t["bridge_source"],
                         a_yields=t["a_yields"], a_criterion=t["a_criterion"],
                         b_consume=t["b_consume"], bridge_key=t["bridge_key"])
        task_view = {
            "task_id": tid, "question": q,
            "doc_a_id": t["doc_a_id"], "doc_b_id": t["doc_b_id"],
            "hop1": {"sub_question": "该情形如何认定？",
                     "evidence_span": t["a_criterion"], "step_result": t["a_yields"]},
            "hop2": {"sub_question": "该情形如何处理？",
                     "evidence_span": t["b_consume"], "step_result": ""},
            "bridge_anchor": [t["bridge_key"]] if t["bridge_key"]
                              and len(t["bridge_key"]) <= 24 else [],
            "hop2_consumption": t["b_consume"],
            "chain": dataclasses.asdict(ch)}
        pre = pre_freeze_checks(task_view, docs)
        for h in pre["hard"]:
            row["issues"].append({"gate": h["gate"], "level": "hard",
                                  "detail": h["reason"][:60]})
        # ① 泄露：P2 之外，hop2 证据核心片段不得出现在题面
        for frag in _key_fragments(t["b_consume"]):
            if frag and frag in q:
                row["issues"].append({"gate": "HOP2_FRAGMENT_LEAK", "level": "hard",
                                      "detail": frag[:24]})
                break
        # ③ a_yields ← a_criterion 支撑
        sup = clause_supported(t["a_yields"], t["a_criterion"],
                               __import__("re").sub(r"[\s\*|#>`]+", "", t["a_criterion"]))
        if not sup["supported"]:
            row["issues"].append({"gate": "HOP1_CONCLUSION_UNSUPPORTED", "level": "hard",
                                  "detail": sup["anchor"]})
        # ④ 109168 文本检查
        for f in review_question_hygiene(q):
            row["issues"].append({"gate": f.code, "level": f.severity,
                                  "detail": f.message[:60]})
        hard = [i for i in row["issues"] if i["level"] in ("hard", "BLOCK")]
        if hard:
            row["hard_count"] = len(hard)
            issues.append(row)
        else:
            pass_tasks.append(t)
            if row["issues"]:
                issues.append(row)  # 仅 S2_REVIEW 级：登记但不剔除

    n = len(pass_tasks)
    plan = sum(t["budget_total"] for t in pass_tasks)
    hard_cap = plan + 1
    first_num = scan_qad3_max() + 1
    last_num = first_num + n - 1
    manifest = {
        "schema_version": "qad3-109185-final/1", "demand": 109185,
        "pack_version": "deterministic-1",
        "source_specs": {"zip": "d3_specs_109168.zip", "sha256": SPECS_IN_SHA,
                         "tasks": 258},
        "review_gates": "①题面泄露（P2+hop2 核心片段≥12 字不得入题面）②两跳必要"
                        "（P1/P1b 消融）③证据支持同一结论（a_yields←a_criterion "
                        "数字锚/LCS 支撑+P3 逐字）④109168 文本卫生门 ⑤prompt 指纹",
        "final_tasks": n, "dropped_hard": sum(1 for r in issues if r.get("hard_count")),
        "s2_review_only": sum(1 for r in issues if not r.get("hard_count")),
        "issue_registry": issues,
        "corpus": {"total": len(docs), "corpus_fingerprint": corpus_fingerprint(docs),
                   "chain_pool_recheck": {"explicit_reference": len(ref_chains),
                                          "term_definition": len(def_chains)},
                   "s1_package_sha256": S1_ZIP_SHA},
        "numbering": f"QAD3 复扫 gen_run max={first_num - 1:04d}；新号自 "
                     f"QAD3-{first_num:04d} 起，区间 QAD3-{first_num:04d}~{last_num:04d}"
                     f"（{n} 题连续；执行时 allocator 复扫确认）",
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0,
                              "entry": "qad3.run_qad3_generation（每任务一次不补试）"},
        "budget": {"formula": "est=ceil(prompt_chars/1.633)；margin=ceil(est×0.05)；"
                              "total=est+8192+margin（109168 实际 prompt 口径）",
                   "tasks": n, "budget_total_sum": plan,
                   "execution_cap_suggestion": f"硬上限 {hard_cap}（=cap 拦）"},
        "ledger_preregister": {"path": "customer-private/gen_run/batch_exec_d3_108836"
                                       "/quota_ledger.json",
                               "authorized_on_execution": n},
        "model_calls": 0,
        "tasks": pass_tasks}
    members = {
        "d3_batch_final_109185_manifest.json": json.dumps(manifest,
                                                          ensure_ascii=False, indent=1),
        "d3_batch_final_109185_tasks_detail.json": json.dumps(
            {"count": n, "tasks": pass_tasks}, ensure_ascii=False, indent=1)}
    # 成员内容未变时不重写（保 SHA 稳定）；变化时以固定 date_time 重建
    def _member_shas(p: Path) -> dict[str, str] | None:
        if not p.exists():
            return None
        with zipfile.ZipFile(p) as zf:
            return {nm: sha_b(zf.read(nm)) for nm in zf.namelist()
                    if nm != "SHA256SUMS.txt"}

    new_shas = {nm: sha_b(c.encode("utf-8")) for nm, c in members.items()}
    if _member_shas(FREEZE_OUT_109185) == new_shas:
        return pass_tasks, manifest  # 109185 件成员一致（历史复核路径，仅追溯）
    FREEZE_OUT_109185.write_bytes(b"")
    fixed_dt = (2026, 12, 8, 0, 0, 0)
    with zipfile.ZipFile(FREEZE_OUT_109185, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=fixed_dt)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=fixed_dt)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    with zipfile.ZipFile(FREEZE_OUT_109185) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
        assert len(json.loads(zf.read("d3_batch_final_109185_manifest.json"))
                   ["tasks"]) == n
    return pass_tasks, manifest  # 历史复核路径终出口（109491 起预检不再调用）


def preflight() -> dict:
    """109491：预检=对最终冻结件的验证（零发送、零重挖掘）。

    - 完整 SHA == FREEZE_SHA256 常量；成员 SUMS 复算全对；final_tasks=220；
    - 版本账感知语料（S1 定版）上复验 220 题 excerpt 锚定 + 实发 prompt 指纹；
    - 历史发送复扫、题号、账本状态（未落盘或 authorized∈{0,220}）。
    """
    tasks, manifest = load_final()
    n = len(tasks)
    assert sha_b(FREEZE_OUT.read_bytes()) == FREEZE_SHA256, "最终件 SHA 与常量不符"
    with zipfile.ZipFile(FREEZE_OUT) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
    docs = load_corpus()
    assert len(docs) == 1023
    coords = manifest["s1_final_recheck"]["coordinates"]
    anchor_bad, fp_bad = [], []
    for t in tasks:
        a_text, b_text = docs.get(t["doc_a_id"], ""), docs.get(t["doc_b_id"], "")
        if t["hop1_excerpt"] not in a_text or t["hop2_excerpt"] not in b_text:
            anchor_bad.append(t["task_id"])
        if sha(build_qad3_gen_prompt(t["task_id"], t["doc_a_id"], t["hop1_excerpt"],
                                     t["doc_b_id"], t["hop2_excerpt"])) \
                != t["prompt_sha256"]:
            fp_bad.append(t["task_id"])
        c = coords[t["task_id"]]
        assert a_text[c["a_criterion_offset"]:
                      c["a_criterion_offset"] + c["a_criterion_len"]] \
            == t["a_criterion"], f"{t['task_id']} 坐标回验失败（a）"
        assert b_text[c["b_consume_offset"]:
                      c["b_consume_offset"] + c["b_consume_len"]] \
            == t["b_consume"], f"{t['task_id']} 坐标回验失败（b）"
    assert not anchor_bad and not fp_bad, (anchor_bad[:3], fp_bad[:3])
    hist = scan_history_prompt_shas()
    cur = {t["prompt_sha256"] for t in tasks}
    clash = cur & hist
    assert not clash, f"历史发送命中 {len(clash)} 条"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                          capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO,
                            capture_output=True, text=True).stdout.strip()
    issues: list[str] = []
    if RUN_DIR.exists() and (RUN_DIR / "quota_ledger.json").exists():
        led = json.loads((RUN_DIR / "quota_ledger.json").read_text(encoding="utf-8"))
        if led.get("authorized") not in (0, n):
            issues.append(f"账本 authorized={led.get('authorized')} 异常")
    if issues:
        print("预检失败——零发送：")
        for i in issues:
            print("  ✗", i)
        raise SystemExit(2)
    budget_sum = manifest["budget"]["budget_total_sum"]
    cap_text = manifest["budget"]["execution_cap_suggestion"]
    ledger_path = str(RUN_DIR / "quota_ledger.json")
    print(f"预检通过（零发送）：分支={branch} commit={head[:10]} | 109491 最终件 "
          f"{FREEZE_OUT.name} sha256={sha_b(FREEZE_OUT.read_bytes())[:16]}… | "
          f"final_tasks={n}（222−2：T087/T154 证据完整性门退回）| S1 定版语料"
          f"复验：锚定+实发 prompt 指纹+坐标回验 {n}/{n} 全过 | 历史发送复扫 "
          f"{len(hist)} 指纹零命中 | 题号自 QAD3-{scan_qad3_max() + 1:04d} 起 | "
          f"参数 {MODEL}/temp {TEMP}/seed {SEED}/8192/SDK0 | Σbudget="
          f"{budget_sum:,} 硬上限={cap_text} | 独立账本：{ledger_path}"
          f"（未落盘；授权执行时 authorized={n}）")
    return {"branch": branch, "commit": head, "tasks": n, "manifest": manifest}


def load_final() -> tuple[list[dict], dict]:
    with zipfile.ZipFile(FREEZE_OUT) as zf:
        man = json.loads(zf.read("d3_batch_final_109491_manifest.json"))
        tasks = json.loads(zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]
    assert len(tasks) == man["final_tasks"] == 220
    return tasks, man


def execute() -> int:
    from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
    from openkb_eval.datasets.builder.s2_generate.frozen_auth import (
        make_frozen_validator)
    import openkb_eval.datasets.builder.s2_generate.provider as prov_mod
    from openkb_eval.datasets.builder.s2_generate.generate import (
        build_dedup_registry)
    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        run_qad3_generation, sent_request_usage, write_case)
    from openkb_eval.datasets.builder.s2_generate.qad5 import build_qad5_allocator  # noqa: F401
    from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
    from openkb_eval.datasets.builder.s2_generate.quota import QuotaLedger
    if os.environ.get("D3_RESUME") != "1" and (RUN_DIR / "pause_state.json").exists():
        print("暂停令在——明确放行后 D3_RESUME=1 运行")
        return 2
    tasks, man = load_final()
    n = len(tasks)
    tasks.sort(key=lambda t: t["est_input_tokens"])
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["OPENKB_S2_QUOTA_LEDGER"] = str(RUN_DIR / "quota_ledger.json")
    ledger = QuotaLedger(RUN_DIR / "quota_ledger.json")
    if ledger._data["authorized"] == 0:
        ledger.set_authorized(n)
    assert ledger._data["authorized"] == n
    plan_total = man["budget"]["budget_total_sum"]
    hard_cap = plan_total + 1
    fa_path = RUN_DIR / "frozen_auth_108836.json"
    fa_path.write_text(json.dumps({
        "schema_version": "d3-frozen-auth/1",
        "authorization_id": "auth-qad3-109491-220-20261209",
        "demand": DEMAND, "created_at": _now(),
        "execution_version": {"model": MODEL, "temperature": TEMP, "seed": SEED,
                              "reasoning_effort": "low",
                              "request_max_tokens": REQUEST_MAX_TOKENS,
                              "sdk_max_retries": 0, "entry": __file__},
        "authorization": {"max_requests": n, "planned_budget": plan_total,
                          "hard_cap": hard_cap, "retries": 0,
                          "basis": "108836/109168 复核定批 + 授权轮明确放行"},
        "tasks": {t["task_id"]: {"prompt_sha256": t["prompt_sha256"],
                                 "model": MODEL, "temperature": TEMP,
                                 "seed": SEED, "attempt": 1}
                  for t in tasks}}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    provider = prov_mod.OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens",
        request_max_tokens=REQUEST_MAX_TOKENS)
    provider._auth_validator = make_frozen_validator(
        fa_path, expect_model=MODEL, expect_seed=SEED, expect_temperature=TEMP)
    existing = [c for c in scan_qad3_allocated_ids(GEN_RUN) if c.startswith("QAD3-")]
    allocator = CaseIdAllocator.from_existing_ids(sorted(existing), dataset_id="QA-D3")
    dedup_registry = build_dedup_registry(GEN_RUN)
    # 109545：done=已发送口径（调用审计为准，不受验收结果影响）——已消耗
    # 每题一次机会的任务（accepted/refused/parse_failed/... 一律）不再重发。
    sent_hist = sent_request_usage(RUN_DIR / "provider_calls.jsonl")
    done: set[str] = set(sent_hist)
    pending = [t for t in tasks if t["task_id"] not in done]
    print(f"[exec] 总任务 {n}｜已发送跳过 {len(done)}（含未通过结局）｜待发 {len(pending)}")
    batch_seen: set[str] = set()
    records: list[dict] = []
    call_log: list[dict] = []
    outcomes: list[dict] = []
    usage_total = 0
    for i, t in enumerate(pending):
        case_id = allocator.next_id()
        case, outcome = run_qad3_generation(
            seed_id=t["task_id"], doc_a_id=t["doc_a_id"],
            doc_a_text=t["hop1_excerpt"], doc_b_id=t["doc_b_id"],
            doc_b_text=t["hop2_excerpt"], provider=provider, model_name=MODEL,
            budget_config=budget_config, case_id=case_id,
            dedup_registry=dedup_registry, batch_seen=batch_seen,
            temperature=TEMP, seed=SEED)
        outcomes.append({"task_id": t["task_id"], "case_id": case_id,
                         **{k: v for k, v in outcome.items()
                            if k != "raw_response_full"}})
        call_log.append({"task_id": t["task_id"], "case_id": case_id,
                         "prompt_sha256": outcome.get("prompt_sha256"),
                         "raw_response": str(outcome.get("raw_response_full"))[:8000],
                         "provider_report": outcome.get("provider_report")})
        if case is not None:
            records.append({"case": case.model_dump(mode="json"),
                            "trace": {"case_id": case_id, "task_id": t["task_id"],
                                      "chain_id": t["chain_id"],
                                      "prompt_sha256": t["prompt_sha256"]}})
        rep = outcome.get("provider_report") or {}
        usage_total += int((rep.get("usage") or {}).get("total_tokens") or 0)
        if outcome.get("outcome") in ("identity_mismatch", "identity_unconfirmed"):
            (RUN_DIR / "pause_state.json").write_text(json.dumps({
                "paused": True, "reason": outcome["outcome"],
                "task_id": t["task_id"],
                "resume_rule": "人工确认后清除本文件；D3_RESUME=1 续跑",
                "paused_at": _now()}, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8", newline="\n")
            print(f"[exec] 身份异常暂停（{t['task_id']}）——保全现场")
            break
        if (i + 1) % CHECKPOINT_EVERY == 0 or i + 1 == len(pending):
            blk = f"run-d3-108836-{((i + 1) // CHECKPOINT_EVERY):03d}"
            write_case(RUN_DIR / blk, records, {
                "outcomes": outcomes, "usage_total": usage_total,
                "task_ledger": {o["task_id"]: {"status":
                                               "accepted" if any(r["trace"]["task_id"]
                                                                 == o["task_id"]
                                                                 for r in records)
                                               else o["outcome"]}
                                for o in outcomes}})
            (RUN_DIR / "provider_calls.jsonl").write_text(
                "\n".join(json.dumps(x, ensure_ascii=False) for x in call_log) + "\n",
                encoding="utf-8", newline="\n")
            (RUN_DIR / "checkpoint.json").write_text(json.dumps({
                "done_task_ids": sorted(done | {
                    o["task_id"] for o in outcomes if o["outcome"] == "accepted"}),
                "updated_at": _now()}, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8", newline="\n")
            print(f"[checkpoint] {i + 1}/{len(pending)}｜usage={usage_total:,}"
                  f"｜每题一次零补试")
    # 批末结算（109545：已发送请求口径——每次发送占用额度，不受验收结果影响；
    # 以调用审计为唯一事实源，重跑/离线补结幂等：已 settled 的任务跳过）
    sent_now = sent_request_usage(RUN_DIR / "provider_calls.jsonl")
    for tid, info in sent_now.items():
        if tid not in ledger._data["settled"]:
            ledger.settle(tid, usage=int(info["usage_total"]))
    print(f"[settle] 终态：used={ledger._data['used']}/{n}（已发送口径）｜"
          f"remaining={ledger.remaining}｜Σusage={sum(v['usage_total'] for v in sent_now.values()):,}"
          f"（硬上限 {hard_cap:,}）")
    return 0


def main() -> int:
    if os.environ.get("D3_EXEC") == "1":
        return execute()
    preflight()
    return 0


if __name__ == "__main__":
    sys.exit(main())
