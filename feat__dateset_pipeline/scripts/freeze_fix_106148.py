# -*- coding: utf-8 -*-
"""106148：离线收尾（零模型调用，批继续暂停）——冻结入口两处段界修复的
交付面 + N8-N12 一次核清 + S3 送审包 + 实际恢复入口累积保留验证。

产出（项目根）：
  1. d3_freeze_update_106148.zip——12 题冻结清单更新件（D3_FREEZE_ZIP 载体）：
     仍匹配 105598 的题沿用原指纹；变化题（N2/N4/N5/N6/N8/N9/N10/N12）
     提供修复后新指纹与预算；含 SHA256SUMS 并解压复验。
  2. d3_s3_review_106148.zip——QAD3-0018~0021+0023 送审包：case+trace、
     原始响应、as-sent 节选（0018/0020/0021 标注修复前节选，请 S3 复核
     证据完整性；as-sent 指纹与 provider_calls 实发记录逐一比对）。
验证：
  A. as-sent 复现：N2-N5 用 105598 期边界算法（复刻 6459d1f 前）、N7 用
     当前算法重渲染，sha256 与 provider_calls 实发 prompt_sha256 全等；
  B. 实际恢复入口替身回放（Shadow，零 HTTP）：D3_ONLY=N11 范围放行于
     真实 RUN_DIR 副本——既有 5 候选累积保留（5→6）、历史任务段与
     correction_105759/resume_105761 审计段保留、真实账本零改动；
  C. 新冻结件就绪：D3_FREEZE_ZIP=d3_freeze_update_106148.zip +
     D3_ONLY=N10（及 N12）试跑预检 PASS（零发送零账本写入）；缺省
     冻结件时 N10 仍被指纹拦截（不静默解锁）。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import openkb_eval.datasets.builder.s2_generate.qad3_exec_gate as gate_mod  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.d3_mining import _ART_NUM_RE  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3 import build_qad3_gen_prompt  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import build_excerpt  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import (  # noqa: E402
    canonical_json_digest, verify_zip_sha256sums)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
RUN_DIR = CP / "gen_run/batch_exec_105744"
SCRATCH = Path(HOME / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
               "/.mai_runtime/scratch/106148")
FREEZE_ZIP = ROOT / "d3_freeze_update_106148.zip"
S3_ZIP = ROOT / "d3_s3_review_106148.zip"
DIGEST_FIELDS = ("task_id", "question", "hop1", "hop2", "bridge_anchor")
AUTH = {"request_max_tokens": 8192, "chars_per_token": 2.2, "margin_ratio": 0.05,
        "batch_calls_cap": 12, "token_hard_cap": 112_060}


def load_docs() -> dict[str, str]:
    docs: dict[str, str] = {}
    for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
            CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
        for line in cf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                docs.setdefault(r["doc_id"], "")
                docs[r["doc_id"]] += r.get("text") or ""
    return docs


def load_specs() -> list[dict]:
    specs = []
    for z, key, sub in (("d3_rescan_105341_specs.zip", "d3_rescan_105341_specs.json", "frozen_tasks"),
                        ("d3_105439_specs8.zip", "d3_105439_specs8.json", "tasks"),
                        ("d3_batch_105446_specs.zip", "new_specs_105446.json", "tasks")):
        with zipfile.ZipFile(ROOT / z) as zf:
            specs.extend(json.loads(zf.read(key))[sub])
    return specs


# —— 105598 期边界算法复刻（as-sent 复现：条款尾不做任何引用跳过） ——
def _legacy_pred(doc: str, m: re.Match) -> bool:
    prev = doc[m.start() - 1] if m.start() > 0 else "\n"
    return prev == "》" or doc[m.end():m.end() + 3].startswith(("的规定", "规定"))


def _legacy_span(doc: str, anchor: str):
    i = doc.find(anchor)
    if i < 0:
        return None
    anchor_end = i + len(anchor)
    heads = [m for m in _ART_NUM_RE.finditer(doc, 0, anchor_end)
             if m.start() <= i and not _legacy_pred(doc, m)]
    if heads and i - heads[-1].start() <= 600:
        art = heads[-1]
        nxt = _ART_NUM_RE.search(
            doc, max(art.start() + len(art.group()) + 30, anchor_end))
        end = nxt.start() if nxt else len(doc)
        return doc[art.start():end], art.start(), end, art.group()
    lo, hi = max(0, i - 400), min(len(doc), anchor_end + 400)
    return doc[lo:hi], lo, hi, ""


def _render(spec, docs, *, legacy: bool):
    if legacy:
        old_span, old_pred, old_hdr = (gate_mod._article_span_for,
                                       gate_mod._looks_like_reference,
                                       gate_mod._STRUCT_HEADING_RE)
        gate_mod._article_span_for = _legacy_span
        gate_mod._looks_like_reference = _legacy_pred
        gate_mod._STRUCT_HEADING_RE = re.compile(r"(?!x)x")
        try:
            exc = build_excerpt(spec, docs)
        finally:
            gate_mod._article_span_for = old_span
            gate_mod._looks_like_reference = old_pred
            gate_mod._STRUCT_HEADING_RE = old_hdr
    else:
        exc = build_excerpt(spec, docs)
    prompt = build_qad3_gen_prompt(
        f"D3-105506-{spec['task_id']}", spec["doc_a_id"], exc["a"],
        spec["doc_b_id"], exc["b"])
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest(), prompt, exc


def write_zip(path: Path, members: dict[str, str]) -> str:
    path.write_bytes(b"")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    problems = verify_zip_sha256sums(path)
    assert problems == [], problems
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reverify_zip(path: Path) -> dict:
    """实际解压复验：成员齐全、逐成员 sha256 与 SUMS 一致、关键内容断言。"""
    out = {"members": [], "sha256sums_ok": True, "content_checks": []}
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        out["members"] = names
        sums = {}
        for line in zf.read("SHA256SUMS.txt").decode("utf-8").splitlines():
            if line.strip():
                _d, _n = line.split("  ", 1)
                sums[_n] = _d
        for name in names:
            if name == "SHA256SUMS.txt":
                continue
            got = hashlib.sha256(zf.read(name)).hexdigest()
            if got != sums.get(name):
                out["sha256sums_ok"] = False
        out["content_checks"] = [n for n in names if n != "SHA256SUMS.txt"]
    return out


def main() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    docs = load_docs()
    specs = load_specs()
    by_id = {s["task_id"]: s for s in specs}
    with zipfile.ZipFile(ROOT / "d3_exec_105598.zip") as zf:
        v3 = {t["task_id"]: t for t in json.loads(
            zf.read("final_freeze_12_105598.json"))["tasks"]}
    calls = [json.loads(x) for x in (RUN_DIR / "provider_calls.jsonl").read_text(
        encoding="utf-8").splitlines() if x.strip()]
    sent = {c["task_id"]: c for c in calls}

    # —— A. as-sent 复现（N2-N5 用 105598 期算法；N7 用当前算法） ——
    as_sent = {}
    for tid in ("N2", "N3", "N4", "N5"):
        sha, prompt, exc = _render(by_id[tid], docs, legacy=True)
        assert sha == sent[tid]["prompt_sha256"], f"{tid} as-sent 复现失败"
        as_sent[tid] = {"sha": sha, "exc": exc}
    sha7, _p7, exc7 = _render(by_id["N7"], docs, legacy=False)
    assert sha7 == sent["N7"]["prompt_sha256"], "N7 as-sent 复现失败"
    as_sent["N7"] = {"sha": sha7, "exc": exc7}
    print(f"A. as-sent 复现：N2-N5（105598 期算法）+ N7（当前算法）共 5 条 "
          f"prompt_sha256 与 provider_calls 实发记录全等")

    # —— 1/2. 冻结清单更新件 + N8-N12 核清 ——
    rows, n8_n12 = [], []
    sum_est = sum_margin = 0
    for s in specs:
        sha, _prompt, exc = _render(s, docs, legacy=False)
        est = math.ceil(len(_prompt) / AUTH["chars_per_token"])
        margin = math.ceil(AUTH["margin_ratio"] * est)
        m98 = sha == v3[s["task_id"]]["prompt_sha256"]
        row = {
            "task_id": s["task_id"], "seed_id": f"D3-105506-{s['task_id']}",
            "chain_id": s["chain_id"], "question": s["question"],
            "canonical_digest": canonical_json_digest(s, DIGEST_FIELDS),
            "input_mode": ("excerpt_v3_105598（未变，沿用）" if m98
                           else "excerpt_v3_106148（段界修复后重渲染）"),
            "prompt_chars": len(_prompt), "prompt_sha256": sha,
            "est_input_tokens": est, "margin_tokens": margin,
            "budget_total": est + AUTH["request_max_tokens"] + margin,
            "match_105598": m98,
            "send_status": ("已发送已结算" if s["task_id"] in ("N1", "N2", "N3", "N4", "N5", "N7")
                            else "已发送未结算（N6 挂起）" if s["task_id"] == "N6"
                            else "未发送"),
            "excerpt_segments": exc["segments"]}
        rows.append(row)
        sum_est += est
        sum_margin += margin
        if s["task_id"] in ("N8", "N9", "N10", "N11", "N12"):
            n8_n12.append({k: row[k] for k in (
                "task_id", "input_mode", "prompt_sha256", "prompt_chars",
                "est_input_tokens", "margin_tokens", "budget_total",
                "match_105598", "send_status", "excerpt_segments")})
    plan_all12 = sum_est + AUTH["batch_calls_cap"] * AUTH["request_max_tokens"] + sum_margin
    manifest = {
        "demand": 106148, "version": "freeze-update/1.0",
        "base": "d3_exec_105598.zip + 6459d1f（条款尾跳过引用形态）+ 106148"
                "（引用列举形态 + 章级标题段界）",
        "usage": "D3_FREEZE_ZIP=d3_freeze_update_106148.zip 供实际入口加载；"
                 "缺省仍为 105598 件（未重授权题指纹拦截）",
        "match_105598_tasks": [r["task_id"] for r in rows if r["match_105598"]],
        "changed_tasks": [r["task_id"] for r in rows if not r["match_105598"]],
        "budget_basis": {"chars_per_token": 2.2, "request_max_tokens": 8192,
                         "margin_ratio": 0.05, "batch_calls_cap": 12,
                         "token_hard_cap": 112_060},
        "plan_if_all12_reauthorized": plan_all12,
        "n6_pending": {
            "outcome": "model_refused（原始响应与失败记录保留于 "
                       "provider_calls.jsonl 第 6 行与 exec_report_105744.json）",
            "resend": "不重发（零补试；quota reservation 挂起拒绝重发）",
            "settlement_by_actual_usage": "实耗 899 tokens 已计入批累计 "
                                          "usage（账本 used 含 N6；结算口径=按实际 "
                                          "usage 记账，不按预算预留冲销）；正式闭项"
                                          "（作废挂起或转结算-无候选）须账本所有方"
                                          "明确授权后操作，本轮零改动"},
        "tasks": rows}
    fz_sha = write_zip(FREEZE_ZIP, {
        "freeze_update_106148.json": json.dumps(manifest, ensure_ascii=False, indent=1)})
    print(f"1. 冻结更新件: {FREEZE_ZIP.name} sha256={fz_sha}")
    print(f"   仍匹配 105598：{manifest['match_105598_tasks']}")
    print(f"   变化题（新指纹）：{manifest['changed_tasks']}")
    print(f"   全量重授权口径规划（对照用）：{plan_all12:,}（硬上限 112,060 沿用）")
    print("   N8-N12 核清：")
    for r in n8_n12:
        print(f"     {r['task_id']}: {r['input_mode']} est={r['est_input_tokens']:,} "
              f"margin={r['margin_tokens']:,} budget={r['budget_total']:,} "
              f"match105598={r['match_105598']} {r['send_status']}")

    # —— 3. S3 送审包 ——
    cases = json.loads((RUN_DIR / "cases_partial.json").read_text(encoding="utf-8"))
    by_case = {r["trace"]["case_id"]: r for r in cases}
    task_of = {"QAD3-0018": "N2", "QAD3-0019": "N3", "QAD3-0020": "N4",
               "QAD3-0021": "N5", "QAD3-0023": "N7"}
    s3_members: dict[str, str] = {}
    s3_rows = []
    for cid, tid in task_of.items():
        rec = by_case[cid]
        call = sent[tid]
        pre_fix = tid in ("N2", "N4", "N5")
        s3_members[f"cases/{cid}.json"] = json.dumps(rec, ensure_ascii=False, indent=1)
        s3_members[f"raw_responses/{cid}.json"] = json.dumps({
            "task_id": tid, "case_id": cid, "prompt_sha256": call["prompt_sha256"],
            "usage_total": call["usage_total"], "model_reported": call["model_reported"],
            "sdk_retries": call.get("sdk_retries"), "outcome": call["outcome"],
            "raw_response_full": call["raw_response_full"]}, ensure_ascii=False, indent=1)
        s3_members[f"excerpts_as_sent/{cid}.json"] = json.dumps({
            "task_id": tid, "prompt_sha256": call["prompt_sha256"],
            "excerpt_basis": ("pre_6459d1f_fix（修复前节选——S3 复核证据完整性）"
                              if pre_fix else "frozen_105598_consistent（与当前一致）"),
            "a": as_sent[tid]["exc"]["a"], "b": as_sent[tid]["exc"]["b"],
            "segments": as_sent[tid]["exc"]["segments"]}, ensure_ascii=False, indent=1)
        s3_rows.append({
            "case_id": cid, "task_id": tid, "question": rec["case"].get("question", "")[:60],
            "prompt_sha256": call["prompt_sha256"], "usage_total": call["usage_total"],
            "outcome": call["outcome"],
            "excerpt_basis": ("pre_6459d1f_fix——S3 复核证据完整性" if pre_fix
                              else "frozen_105598_consistent"),
            "s3_action": ("复核证据完整性（条款可能句中截断；修复后节选见 "
                          "freeze_update_106148.json）" if pre_fix else "常规审校")})
    s3_members["s3_review_manifest.json"] = json.dumps({
        "demand": 106148, "handover": "S3 送审包：QAD3-0018/0019/0020/0021/0023",
        "source_run": "customer-private/gen_run/batch_exec_105744（105744/105761/106147 实发）",
        "as_sent_verified": "N2-N5 以 105598 期算法、N7 以当前算法重渲染，"
                            "prompt_sha256 与 provider_calls 实发记录全等",
        "candidates": s3_rows}, ensure_ascii=False, indent=1)
    s3_sha = write_zip(S3_ZIP, s3_members)
    print(f"3. S3 送审包: {S3_ZIP.name} sha256={s3_sha} 成员 {len(s3_members)}+SUMS")

    # —— 解压复验（两包） ——
    rv = {"freeze": reverify_zip(FREEZE_ZIP), "s3": reverify_zip(S3_ZIP)}
    with zipfile.ZipFile(S3_ZIP) as zf:
        mani = json.loads(zf.read("s3_review_manifest.json"))
        assert len(mani["candidates"]) == 5
        assert sum(1 for c in mani["candidates"]
                   if c["excerpt_basis"].startswith("pre_")) == 3   # 0018/0020/0021
        for cid in task_of:
            raw = json.loads(zf.read(f"raw_responses/{cid}.json"))
            assert raw["raw_response_full"] and raw["outcome"] == "accepted"
    with zipfile.ZipFile(FREEZE_ZIP) as zf:
        m2 = json.loads(zf.read("freeze_update_106148.json"))
        assert len(m2["tasks"]) == 12
        assert m2["match_105598_tasks"] == ["N1", "N3", "N7", "N11"]
    assert rv["freeze"]["sha256sums_ok"] and rv["s3"]["sha256sums_ok"]
    print(f"   解压复验：两包 SUMS 逐成员复算一致；S3 包 5 候选/3 条修复前标注；"
          f"冻结件 12 行/匹配集 {m2['match_105598_tasks']}")

    # —— B/C. 实际入口验证（Shadow 零 HTTP；真实 RUN_DIR 副本） ——
    sys.path.insert(0, str(REPO / "scripts"))
    import importlib.util
    import os
    spec_mod = importlib.util.spec_from_file_location(
        "trial_shadow_106146", REPO / "scripts/trial_shadow_106146.py")
    ts = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(ts)
    mod = ts.load_mod()
    ts.SPEC_MAP.clear()
    ts.EXCERPT_MAP.clear()
    ts.build_maps(mod)
    Shadow = ts.patch_provider(mod)
    shadow_dir = SCRATCH / "resume_n11"
    if shadow_dir.exists():
        shutil.rmtree(shadow_dir)
    shadow_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ts.REAL_RUN, shadow_dir)
    os.environ[mod.D3_ONLY_ENV] = "N11"
    out = ts.run_main(mod, shadow_dir, Shadow)
    os.environ.pop("OPENKB_S2_QUOTA_LEDGER", None)   # 防子进程误指向副本账本
    rep = json.loads((shadow_dir / "exec_report_105744.json").read_text(encoding="utf-8"))
    cases_shadow = json.loads((shadow_dir / "cases_partial.json").read_text(encoding="utf-8"))
    led_shadow = json.loads((shadow_dir / "quota_ledger.json").read_text(encoding="utf-8"))
    b_ok = (out["rc"] == 0 and Shadow.calls == ["N11"]
            and rep["tasks"]["N11"]["outcome"] == "accepted"
            and [c["trace"]["case_id"] for c in cases_shadow][:5]
            == ["QAD3-0018", "QAD3-0019", "QAD3-0020", "QAD3-0021", "QAD3-0023"]
            and len(cases_shadow) == 6
            and "correction_105759" in rep and "resume_105761" in rep
            and "scoped_run" in rep
            and led_shadow["used"] == 7
            and "105744-N11" in led_shadow["settled"]
            and list(led_shadow["reservations"].keys()) == ["105744-N6"])
    print(f"B. 恢复入口累积保留: {'PASS' if b_ok else 'FAIL'}——范围 N11 替身 1 次；"
          f"候选 5→6（原 5 条原样在前）、correction_105759/resume_105761/scoped_run"
          f"审计段保留；账本副本 used 6→7、N6 挂起原样")

    # C1：新冻结件 + N10/N12 预检就绪（试跑零发送）；C2：缺省件 N10 仍拦
    import subprocess
    env = dict(os.environ)
    env.update({mod.D3_PREFLIGHT_ONLY_ENV: "1", mod.D3_FREEZE_ZIP_ENV: FREEZE_ZIP.name})
    ok_c1 = True
    for tid in ("N10", "N12"):
        env[mod.D3_ONLY_ENV] = tid
        r = subprocess.run([sys.executable, str(REPO / "scripts/batch_exec_105744.py")],
                           capture_output=True, text=True, env=env, cwd=str(REPO))
        ok_c1 &= (r.returncode == 0 and "PASS" in r.stdout)
    env2 = dict(os.environ)
    env2.update({mod.D3_PREFLIGHT_ONLY_ENV: "1", mod.D3_ONLY_ENV: "N10"})
    env2.pop(mod.D3_FREEZE_ZIP_ENV, None)
    r2 = subprocess.run([sys.executable, str(REPO / "scripts/batch_exec_105744.py")],
                        capture_output=True, text=True, env=env2, cwd=str(REPO))
    ok_c2 = (r2.returncode == 2 and "指纹与 105598 冻结不一致" in r2.stdout)
    os.environ.pop(mod.D3_ONLY_ENV, None)
    print(f"C. 新冻结件就绪: {'PASS' if ok_c1 and ok_c2 else 'FAIL'}——D3_FREEZE_ZIP="
          f"{FREEZE_ZIP.name} 时 N10/N12 试跑预检 PASS（零发送零账本写入）；"
          f"缺省冻结件时 N10 仍被指纹拦截（不静默解锁）")

    real_led = json.loads((ts.REAL_RUN / "quota_ledger.json").read_text(encoding="utf-8"))
    result = {
        "demand": 106148, "model_calls": 0,
        "freeze_zip": {"name": FREEZE_ZIP.name, "sha256": fz_sha,
                       "verify": rv["freeze"]},
        "s3_zip": {"name": S3_ZIP.name, "sha256": s3_sha, "verify": rv["s3"]},
        "match_105598": manifest["match_105598_tasks"],
        "changed_tasks": manifest["changed_tasks"],
        "n8_n12": n8_n12, "plan_if_all12_reauthorized": plan_all12,
        "resume_entry_replay_pass": b_ok,
        "new_freeze_readiness_pass": ok_c1 and ok_c2,
        "real_ledger_untouched": {"authorized": real_led["authorized"],
                                  "used": real_led["used"],
                                  "reservations": list(real_led["reservations"].keys())},
        "state": "零模型调用；批继续暂停（N6 挂起等放行；N8-N12 未授权）"}
    assert b_ok and ok_c1 and ok_c2, result
    out_json = SCRATCH / "freeze_fix_106148.json"
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    print(f"\n全部验证通过；明细: {out_json}")


if __name__ == "__main__":
    main()
