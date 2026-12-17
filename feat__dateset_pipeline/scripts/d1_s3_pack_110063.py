# -*- coding: utf-8 -*-
"""110063：110015 批 79 题候选 S3 送审件（零模型调用，确定性打包）。

- 按 case_id ↔ trace.run_id 双射核对（79↔79，无重复无越界）；
- 实发请求=runs 内 provider_calls（81 次调用、Σusage 397,213）；
- 证据快照=verification_facts/evidence_unit_short_ids/runs 全量留档；
- 失败记录=QAD1-0327 运行时门退回 + 编号差异说明（EXEC_NOTES）；
- 79 题题面/单条改写 >500 字补扫；
- ZIP：runs 逐任务文件 + request_archive + candidates + batch_report +
  README + SHA256SUMS；解压复验后回传完整 SHA-256。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
B = Path.home() / "maifast/private_corpora/d1_supply_exec_110015"
PACK = C / "d1_s3_submission_110063.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)
USAGE_TOTAL = 397_213


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    led = json.loads((B / "runs/task_ledger.json").read_text(encoding="utf-8"))
    rows, members = [], {}
    keep_files = ("candidates.jsonl", "provider_calls.jsonl",
                  "generation_summary.json", "verification_facts.json",
                  "evidence_unit_short_ids.json", "generation_failures.jsonl")
    calls_total = 0
    for d in sorted((B / "runs").iterdir()):
        if not d.is_dir():
            continue
        cj = d / "candidates.jsonl"
        got = []
        if cj.exists():
            for line in cj.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    rows.append(r)
                    got.append(r)
        for f in sorted(d.iterdir()):
            if f.name in keep_files:
                members[f"runs/{d.name}/{f.name}"] = f.read_text(
                    encoding="utf-8")
        ra = d / "request_archive"
        if ra.exists():
            for f in sorted(ra.iterdir()):
                members[f"runs/{d.name}/request_archive/{f.name}"] = \
                    f.read_text(encoding="utf-8")
        pc = d / "provider_calls.jsonl"
        if pc.exists():
            calls_total += sum(1 for l in pc.read_text(encoding="utf-8")
                               .splitlines() if l.strip())
    assert len(rows) == 79, len(rows)
    # 双射核对：case↔task
    pairs = sorted((r["case"]["case_id"],
                    (r.get("trace") or {}).get("run_id", "")
                    .replace("run-109950-", "")) for r in rows)
    scope = {f"QAD1-{n:04d}" for n in range(263, 347)} - {"QAD1-0316",
                                                           "QAD1-0329"}
    assert all(t in scope for _, t in pairs)
    assert len({t for _, t in pairs}) == 79
    assert len({c for c, _ in pairs}) == 79
    acc_tasks = {t for t, e in led["tasks"].items()
                 if e.get("status") == "DONE" and e.get("accepted") == 1}
    assert {t for _, t in pairs} == acc_tasks
    # 实发请求与 usage
    assert calls_total == 81, calls_total
    usage = sum(int(e.get("usage_known_total") or 0)
                for e in led["tasks"].values())
    assert usage == USAGE_TOTAL, usage
    # 79 题长度补扫
    q_over = [(r["case"]["case_id"], len(r["case"].get("question") or ""))
              for r in rows if len(r["case"].get("question") or "") > 500]
    p_over = [(r["case"]["case_id"], i, len(p))
              for r in rows
              for i, p in enumerate(r["case"].get("paraphrases") or [])
              if len(p) > 500]
    # 编号差异说明
    notes = json.loads((B / "EXEC_NOTES_110015.json").read_text(encoding="utf-8"))
    mapping = [{"case_id": c, "task_id": t, "case_eq_task": c == t}
               for c, t in pairs]
    members["candidates.jsonl"] = "\n".join(
        json.dumps(r, ensure_ascii=False) for r in
        sorted(rows, key=lambda r: r["case"]["case_id"])) + "\n"
    members["batch_report_110063.json"] = json.dumps({
        "schema_version": "qad1-110063-s3-submission/1", "demand": 110063,
        "basis": "110015 v2 冻结 82 任务执行（auth-qad1-109970-82-20261210）",
        "requests_sent": 81, "usage_total": USAGE_TOTAL,
        "hard_cap": 1_022_271, "retries": 0,
        "accepted": 79, "candidates_in_pack": 79,
        "case_task_verification": "双射核对 79↔79（trace.run_id），无重复无"
                                    "越界；case 集合==accepted 任务集合",
        "numbering_note": notes["numbering_traceability"],
        "failure_preserved": {
            "QAD1-0327": notes["qad1_0327"],
            "scope_excluded": "QAD1-0316/0329 规格不在授权范围（v2 冻结时已"
                              "退回）"},
        "length_rescan_79": {"question_over_500": q_over,
                              "paraphrase_over_500": p_over},
        "ledger_final": "used=81/82（已发送口径；QAD1-0327 零实耗退回）",
        "usage_by_task": {t: int(e.get("usage_known_total") or 0)
                          for t, e in sorted(led["tasks"].items())},
    }, ensure_ascii=False, indent=1)
    members["case_task_mapping_110063.json"] = json.dumps(
        mapping, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 110063：110015 批 79 题 S3 送审件\n\n"
        "- 授权 auth-qad1-109970-82-20261210：v2 冻结 82 任务（0316/0329 规格"
        "不在范围）；每题一次零补试。\n"
        "- 实发 81 次、Σusage 397,213（硬上限 1,022,271）；accepted 79。\n"
        "- QAD1-0327 运行时 103909 门退回（TIER_UNIT_EVIDENCE_MISSING，零实"
        "耗），记录保全于 batch_report。\n"
        "- 编号差异：执行按 est 序、题号按种子序预分——78/79 case≠task，"
        "case_task_mapping_110063.json 逐题对照（trace.run_id 双射）。\n"
        "- 79 题题面与单条改写均无 >500 字（batch_report length_rescan_79）。\n"
        "- runs 逐任务文件与 request_archive 全量留档。\n")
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
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
        rws = [json.loads(x) for x in
               zf.read("candidates.jsonl").decode("utf-8").splitlines()
               if x.strip()]
        assert len(rws) == 79
        br = json.loads(zf.read("batch_report_110063.json"))
        assert not br["length_rescan_79"]["question_over_500"]
        assert not br["length_rescan_79"]["paraphrase_over_500"]
    print(f"送审件：{PACK.name}｜79 候选｜实发 81/Σ397,213｜双射核对过｜"
          f"长度补扫 0 超长｜SHA-256 {sha_b(PACK.read_bytes())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
