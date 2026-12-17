# -*- coding: utf-8 -*-
"""106377：D3 批末交付——QAD3-0024~0028 S3 增量送审包（零模型调用）。

首包=d3_s3_review_106148.zip（0018-0021/0023，106148 交付）；本包为增量：
  - cases/{cid}.json：case+trace（cases_partial 累积件原样）
  - raw_responses/{cid}.json：provider_calls 实发行（含 raw_response_full）
  - excerpts_as_sent/{cid}.json：实发节选（当前入口重渲染，prompt SHA-256
    与 provider_calls 实发记录逐一全等——实发绑定复核）
  - n6_refusal_record.json：N6 拒答留档（899 tokens 实耗+原始响应+不重发；
    闭项待账本所有方确认，确认前挂起保持）
  - s3_incremental_manifest_106377.json：引用首包（名+SHA-256）、逐题行、
    批末统计（10 候选/10 证据链/7 文档对——由 cases_partial 实算校验）
  - SHA256SUMS.txt；实际解压复验（逐成员哈希+内容断言）；凭据扫描。
产出：项目根 d3_s3_incremental_106377.zip；真实账本零改动。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad3 import build_qad3_gen_prompt  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import build_excerpt  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_pipeline import verify_zip_sha256sums  # noqa: E402

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
RUN = CP / "gen_run/batch_exec_105744"
FIRST_ZIP = ROOT / "d3_s3_review_106148.zip"
OUT_ZIP = ROOT / "d3_s3_incremental_106377.zip"
TASK_OF = {"QAD3-0024": "N8", "QAD3-0025": "N9", "QAD3-0026": "N10",
           "QAD3-0027": "N11", "QAD3-0028": "N12"}
CRED_RE = re.compile(r"glpat-|ai_user:|password=|token=")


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


def main() -> int:
    cases = json.loads((RUN / "cases_partial.json").read_text(encoding="utf-8"))
    by_case = {r["trace"]["case_id"]: r for r in cases}
    calls = [json.loads(x) for x in (RUN / "provider_calls.jsonl").read_text(
        encoding="utf-8").splitlines() if x.strip()]
    sent = {c["task_id"]: c for c in calls}
    specs = {s["task_id"]: s for s in load_specs()}
    docs = load_docs()

    # —— 批末统计实算（10 候选/10 链/7 文档对） ——
    chains = {r["trace"]["chain_id"] for r in cases}
    pairs = {tuple(sorted(r["trace"]["doc_ids"])) for r in cases}
    assert len(cases) == 10 and len(chains) == 10 and len(pairs) == 7, (
        len(cases), len(chains), len(pairs))

    # —— 实发绑定复核：当前入口重渲染 sha == provider_calls 实发 sha ——
    as_sent: dict[str, dict] = {}
    for cid, tid in TASK_OF.items():
        s = specs[tid]
        exc = build_excerpt(s, docs)
        prompt = build_qad3_gen_prompt(
            f"D3-105506-{tid}", s["doc_a_id"], exc["a"], s["doc_b_id"], exc["b"])
        sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        assert sha == sent[tid]["prompt_sha256"], f"{tid} 实发绑定复核失败"
        as_sent[cid] = {"task_id": tid, "prompt_sha256": sha, "exc": exc}
    print(f"实发绑定复核：N8-N12 当前重渲染 prompt SHA-256 与 provider_calls "
          f"实发记录 5/5 全等")

    members: dict[str, str] = {}
    rows = []
    for cid, tid in TASK_OF.items():
        rec = by_case[cid]
        call = sent[tid]
        members[f"cases/{cid}.json"] = json.dumps(rec, ensure_ascii=False, indent=1)
        members[f"raw_responses/{cid}.json"] = json.dumps({
            "task_id": tid, "case_id": cid, "prompt_sha256": call["prompt_sha256"],
            "usage_total": call["usage_total"], "model_reported": call["model_reported"],
            "sdk_retries": call.get("sdk_retries"), "outcome": call["outcome"],
            "raw_response_full": call["raw_response_full"]},
            ensure_ascii=False, indent=1)
        members[f"excerpts_as_sent/{cid}.json"] = json.dumps({
            "task_id": tid, "prompt_sha256": call["prompt_sha256"],
            "excerpt_basis": "frozen_106148_manifest（106375 放行，D3_FREEZE_ZIP="
                             "d3_freeze_update_106148.zip；实发绑定复核全等）",
            "a": as_sent[cid]["exc"]["a"], "b": as_sent[cid]["exc"]["b"],
            "segments": as_sent[cid]["exc"]["segments"]}, ensure_ascii=False, indent=1)
        rows.append({
            "case_id": cid, "task_id": tid, "chain_id": rec["trace"]["chain_id"],
            "doc_ids": rec["trace"]["doc_ids"],
            "prompt_sha256": call["prompt_sha256"],
            "usage_total": call["usage_total"], "outcome": call["outcome"],
            "excerpt_basis": "frozen_106148_manifest"})

    # —— N6 拒答留档（899 实耗+原始响应+不重发；闭项待确认） ——
    n6 = sent["N6"]
    members["n6_refusal_record.json"] = json.dumps({
        "task_id": "N6", "case_id": n6.get("case_id"), "outcome": n6["outcome"],
        "usage_total": n6["usage_total"],
        "detail": n6.get("detail"),
        "raw_response_full": n6["raw_response_full"],
        "disposition": "899 tokens 实耗保留（已计入批累计 14,098）；原始响应与拒答"
                       "记录保留；不重发（零补试）；quota reservation 挂起——转"
                       "『已结算、无候选』闭项须账本所有方确认（闭项后剩余额度仍为 "
                       "12-12-0=0）；确认前保持挂起",
        "ledger_owner_action_pending": True}, ensure_ascii=False, indent=1)

    first_sha = hashlib.sha256(FIRST_ZIP.read_bytes()).hexdigest()
    members["s3_incremental_manifest_106377.json"] = json.dumps({
        "demand": 106377,
        "first_package": {"name": FIRST_ZIP.name, "sha256": first_sha,
                          "candidates": ["QAD3-0018", "0019", "0020", "0021", "0023"]},
        "this_package": {"candidates": list(TASK_OF),
                         "source_run": "customer-private/gen_run/batch_exec_105744",
                         "release": "106375（D3_FREEZE_ZIP=106148 件，5 次每题一次零补试）"},
        "binding_check": "N8-N12 当前入口重渲染 prompt SHA-256 与 provider_calls "
                         "实发记录 5/5 全等（as-sent 节选即实发节选）",
        "batch_end_stats": {
            "candidates_total": len(cases), "independent_chains": len(chains),
            "doc_pairs": len(pairs),
            "requests_cumulative": "12/12", "usage_cumulative": 14098,
            "token_hard_cap": 112060,
            "chain_ids": sorted(chains), "doc_pair_list": [list(p) for p in sorted(pairs)]},
        "candidates": rows}, ensure_ascii=False, indent=1)

    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    assert verify_zip_sha256sums(OUT_ZIP) == []
    zip_sha = hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()
    print(f"增量包写出：{OUT_ZIP.name} sha256={zip_sha}（成员 {len(members)}+SUMS）")
    print(f"首包引用：{FIRST_ZIP.name} sha256={first_sha}")

    # —— 实际解压复验 + 凭据扫描 ——
    work = Path(tempfile.mkdtemp(prefix="s3_incr_106377_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(OUT_ZIP) as zf:
        zf.extractall(work)
        names = zf.namelist()
        sums = {}
        for line in zf.read("SHA256SUMS.txt").decode("utf-8").splitlines():
            if line.strip():
                d, n = line.split("  ", 1)
                sums[n] = d
        bad = [n for n in names if n != "SHA256SUMS.txt"
               and hashlib.sha256((work / n).read_bytes()).hexdigest() != sums[n]]
        assert not bad, bad
        mani = json.loads(zf.read("s3_incremental_manifest_106377.json"))
        assert len(mani["candidates"]) == 5
        assert mani["batch_end_stats"]["candidates_total"] == 10
        assert mani["batch_end_stats"]["independent_chains"] == 10
        assert mani["batch_end_stats"]["doc_pairs"] == 7
        for cid in TASK_OF:
            raw = json.loads(zf.read(f"raw_responses/{cid}.json"))
            assert raw["outcome"] == "accepted" and raw["raw_response_full"]
    cred_hits = []
    for f in work.rglob("*.json"):
        text = f.read_text(encoding="utf-8")
        for m in CRED_RE.finditer(text):
            ctx = text[max(0, m.start() - 20):m.end() + 20]
            if "chars_per_token=" not in ctx:
                cred_hits.append((f.name, ctx[:60]))
    assert not cred_hits, cred_hits
    shutil.rmtree(work, ignore_errors=True)
    print(f"解压复验：SUMS 逐成员复算一致；5 候选全 accepted 且 raw 非空；"
          f"批末统计 10/10/7 断言通过；凭据扫描零命中")

    led = json.loads((RUN / "quota_ledger.json").read_text(encoding="utf-8"))
    print(f"真实账本零改动复验：authorized={led['authorized']} used={led['used']} "
          f"reservations={list(led['reservations'])}")
    result = {"demand": 106377, "model_calls": 0,
              "zip": {"name": OUT_ZIP.name, "sha256": zip_sha,
                      "members": len(members) + 1},
              "first_package_sha256": first_sha,
              "batch_end_stats": {"candidates": 10, "chains": 10, "doc_pairs": 7},
              "binding_check": "5/5 全等", "credential_scan": "零命中",
              "ledger_untouched": {"authorized": led["authorized"],
                                   "used": led["used"],
                                   "reservations": list(led["reservations"])}}
    (Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
          "/.mai_runtime/scratch") / "s3_incremental_106377.json"
     ).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print("回执 JSON -> scratch/s3_incremental_106377.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
