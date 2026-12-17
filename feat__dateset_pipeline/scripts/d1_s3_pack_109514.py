# -*- coding: utf-8 -*-
"""109514：QA-D1 108836 种子批 34 道候选 S3 送审包（零模型调用）。

- 候选：QAD1-0222..0255（34 连续；109191 执行 31 + 109491 放行 3）；
- T030/T031 标注旧版实发证据（keep 切片仅存旧 gen_run 版本，沿用实发版本
  留档——109196 影响报告 + 109491 账本 evidence_version_109491）；
- T033 重复关闭记录留档（duplicate-of-T025，零 SDK、零实耗，占位保留）；
- 版本追溯：109196 影响报告 d1_task_detail 逐任务 text_source 汇入
  version_trace；其余任务 doc 不在 149 冲突集（未受影响）；
- 实际解压复验（SUMS 全对 + 候选/任务数一致）后回传完整 SHA-256。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
BATCH = Path.home() / "maifast/private_corpora/d1_batch_108836"
RUNS = BATCH / "runs"
PACK = CWD / "d1_s3_submission_109514.zip"
FIXED_DT = (2026, 12, 9, 0, 0, 0)
USAGE_TOTAL = 258_932  # 109191+109491 执行终态（34 accepted + T033 零 SDK 占位）

T030, T031, T033 = "D1R108836-T030", "D1R108836-T031", "D1R108836-T033"


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    led = json.loads((RUNS / "task_ledger.json").read_text(encoding="utf-8"))
    accepted = {t for t, e in led["tasks"].items() if e.get("accepted") == 1}
    assert len(accepted) == 34, f"accepted 应 34，实际 {len(accepted)}"
    impact = json.loads((CWD / "customer-private"
                         / "S2语料版本记录_149定版_109196_影响报告.json")
                        .read_text(encoding="utf-8"))
    d1_detail = {r["task_id"]: r for r in impact["d1_task_detail"]}

    # 逐任务收集候选与运行文件
    members: dict[str, str] = {}
    case_rows, mapping = [], []
    for d in sorted(RUNS.iterdir()):
        if not d.is_dir():
            continue
        tid = d.name.replace("run-108836-", "")
        cj = d / "candidates.jsonl"
        rows = [json.loads(x) for x in cj.read_text(encoding="utf-8").splitlines()
                if x.strip()] if cj.exists() else []
        keep_files = ("candidates.jsonl", "provider_calls.jsonl",
                      "generation_summary.json", "verification_facts.json",
                      "evidence_unit_short_ids.json", "generation_failures.jsonl")
        for f in sorted(d.iterdir()):
            if f.name in keep_files:
                members[f"runs/{d.name}/{f.name}"] = f.read_text(encoding="utf-8")
        ra = d / "request_archive"
        if ra.exists():
            for f in sorted(ra.iterdir()):
                members[f"runs/{d.name}/request_archive/{f.name}"] = \
                    f.read_text(encoding="utf-8")
        if tid in accepted:
            assert len(rows) == 1, f"{tid} 候选行应 1"
            row = rows[0]
            case_rows.append(row)
            mapping.append({"task_id": tid, "case_id": row["case"]["case_id"],
                            "run_id": d.name})
        else:
            assert tid == T033, f"非 accepted 且非 T033：{tid}"
    case_ids = sorted(r["case"]["case_id"] for r in case_rows)
    nums = [int(c.split("-")[1]) for c in case_ids]
    assert len(case_rows) == 34 and nums == list(range(222, 256)), \
        f"候选应 34 连续 0222..0255，实际 {len(case_rows)}"

    members["candidates.jsonl"] = "\n".join(
        json.dumps(r, ensure_ascii=False) for r in
        sorted(case_rows, key=lambda r: r["case"]["case_id"])) + "\n"

    # T033 关闭留档（账本 closure_109491 + 零 SDK 事实）
    closure = {
        "schema_version": "qad1-t033-closure/1",
        "task_id": T033,
        "disposition": "duplicate-of-T025",
        "closed_by": "109491",
        "zero_sdk": True, "zero_usage": True, "keep_placeholder_record": True,
        "ledger_record": led["tasks"][T033].get("closure_109491"),
        "basis": led["tasks"][T033].get("closure_109491", {}).get("basis"),
        "raw_evidence": "runs/run-108836-D1R108836-T033/generation_failures.jsonl"
                        "（PROVIDER_ERROR：授权校验器未返回批准的任务身份——零 SDK 发送）",
    }
    members["d1_t033_closure_109491.json"] = json.dumps(
        closure, ensure_ascii=False, indent=1)

    # 版本追溯（T030/T031 旧版实发证据 + 其余 S1 现行版/未受影响）
    trace_rows = []
    for m in mapping:
        tid = m["task_id"]
        hit = d1_detail.get(tid)
        if tid in (T030, T031):
            ev = led["tasks"][tid].get("evidence_version_109491") or {}
            trace_rows.append({
                "task_id": tid, "case_id": m["case_id"],
                "text_source": "OLD_GEN_RUN（keep 切片仅存旧版）",
                "doc": ev.get("doc") or (hit or {}).get("doc"),
                "policy": "已发送——沿用实发版本留档",
                "note": ev.get("note") or (hit or {}).get("note"),
                "annotation_source": "109491 账本 evidence_version_109491"
                                     " + 109196 影响报告 d1_task_detail"})
        elif hit:
            trace_rows.append({
                "task_id": tid, "case_id": m["case_id"],
                "text_source": hit.get("text_source"),
                "doc": hit.get("doc"), "affected": hit.get("affected"),
                "note": "doc 在 149 冲突集内，但实发 keep 切片=S1 现行版"})
        else:
            trace_rows.append({
                "task_id": tid, "case_id": m["case_id"],
                "text_source": "UNAFFECTED",
                "note": "doc 不在 149 冲突集内（109196 影响零命中）"})
    version_trace = {
        "schema_version": "qad1-version-trace/1", "demand": 109514,
        "ledger_149": "customer-private/S2语料版本记录_149定版_109196.json"
                      "（陈宇定版，adopt=S1_POOL_CURRENT）",
        "impact_report": "customer-private/S2语料版本记录_149定版_109196_影响报告.json",
        "tasks": trace_rows,
        "summary": {"old_version_sent_as_is": [T030, T031],
                    "s1_current": sum(1 for r in trace_rows
                                      if r["text_source"] == "S1_CURRENT"),
                    "unaffected": sum(1 for r in trace_rows
                                      if r["text_source"] == "UNAFFECTED")},
    }
    members["d1_version_trace_109514.json"] = json.dumps(
        version_trace, ensure_ascii=False, indent=1)

    st = version_trace["summary"]
    batch_report = {
        "schema_version": "qad1-109514-batch-report/1", "demand": 109514,
        "basis": "108836 S1 种子批 35 任务：109191 执行 31 + T033 零 SDK 占位；"
                 "109491 放行 T005/T023/T006 三题",
        "execution": {"commit_109191": "defec39", "commit_109491": "a05e3c2",
                      "authorization_id": "auth-qad1-109191-35-20261208",
                      "calls": 34, "retries": 0, "usage": USAGE_TOTAL,
                      "hard_cap": 526288,
                      "quota": "authorized=35 used=35（T033 零 SDK 零实耗）"},
        "候选数量": 34,
        "题号段": "QAD1-0222..0255（34 连续；allocator 只递增）",
        "t030_t031": "实发 prompt 证据切片为旧 gen_run 版本，沿用实发版本留档"
                     "（见 d1_version_trace_109514.json）",
        "t033_closure": "duplicate-of-T025 关闭；零 SDK、零实耗、占位记录保留"
                        "（见 d1_t033_closure_109491.json）",
        "version_trace_summary": st,
        "runs": "runs/ 含 35 任务全部运行件（candidates/provider_calls/"
                "generation_summary/verification_facts/evidence_unit_short_ids/"
                "request_archive）——T033 目录为零发送留痕",
        "语义质量": "候选保持生成态送审（verification_facts 随附要点核验）；"
                    "S3 复核为准",
        "model_calls_this_pack_build": 0,
    }
    members["batch_report_109514.json"] = json.dumps(
        batch_report, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109514：QA-D1 108836 种子批 S3 送审包（QAD1-0222..0255）\n\n"
        f"- 34 道候选：109191 执行 31（commit defec39）+ 109491 放行 3"
        f"（T005/T023/T006→QAD1-0253/0254/0255，commit a05e3c2）。\n"
        f"- 实际调用 34 次（每题一次，补试 0），用量 {USAGE_TOTAL:,} tokens"
        "（硬上限 526,288）。\n"
        "- T030/T031 实发 prompt 证据切片为旧 gen_run 版本，沿用实发版本留档，"
        "版本追溯见 d1_version_trace_109514.json（149 定版账：陈宇 109196）。\n"
        "- T033 duplicate-of-T025 关闭（零 SDK、零实耗、占位保留），关闭记录见"
        " d1_t033_closure_109491.json。\n"
        "- runs/ 含 35 任务全部运行件与 request_archive（实发请求体）。\n"
        "- 本包构建零模型调用。\n")

    PACK.write_bytes(b"")
    with zipfile.ZipFile(PACK, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)

    # 实际解压复验
    with zipfile.ZipFile(PACK) as zf:
        bad_names = [n for n in zf.namelist() if not n.endswith("/")]
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in bad_names if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
        br = json.loads(zf.read("batch_report_109514.json"))
        assert br["候选数量"] == 34
        cand = [json.loads(x) for x in
                zf.read("candidates.jsonl").decode("utf-8").splitlines() if x.strip()]
        assert len(cand) == 34
        n_runs = sum(1 for n in zf.namelist() if n.startswith("runs/run-108836-")
                     and n.endswith("/candidates.jsonl"))
        n_req = sum(1 for n in zf.namelist() if n.endswith("_request_body.txt"))
        vt = json.loads(zf.read("d1_version_trace_109514.json"))
        assert vt["summary"]["old_version_sent_as_is"] == [T030, T031]
        cl = json.loads(zf.read("d1_t033_closure_109491.json"))
        assert cl["disposition"] == "duplicate-of-T025" and cl["zero_sdk"]
    sha = sha_b(PACK.read_bytes())
    print(f"送审包：{PACK}")
    print(f"完整 SHA-256：{sha}")
    print(f"候选 34（QAD1-0222..0255 连续）｜runs 任务目录 {n_runs}｜实发请求体 "
          f"{n_req}｜总成员 {len(members) + 1}")
    print(f"版本追溯：旧版实发 {vt['summary']['old_version_sent_as_is']}｜"
          f"S1_CURRENT {vt['summary']['s1_current']}｜未受影响 "
          f"{vt['summary']['unaffected']}")
    print("验包：解压复验 SUMS 全对｜候选数=34｜T033 关闭与 T030/T031 标注齐备")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
