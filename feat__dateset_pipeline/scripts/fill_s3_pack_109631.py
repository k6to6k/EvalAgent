# -*- coding: utf-8 -*-
"""109631：D3/D1 补产批 S3 送审包（零模型调用，确定性打包）。

- D3：d3_fill_s3_submission_109631.zip —— 11 题执行（11 发/Σ20,511/零补试）
  accepted 5（QAD3-0253..0256、0258）；6 失败按矩阵保全于 batch_report；
  5 候选入包前过离线确定性门（锚定/指纹/卫生/桥接门，与 109545 同口径）。
- D1：d1_fill_s3_submission_109631.zip —— 7/7 DONE（QAD1-0256..0262，
  Σusage 12,193，每题一次零补试）；runs 逐任务文件 + request_archive 全量
  留档 + batch_report。
- 双包均 SHA256SUMS + 解压复验 + 双跑字节一致（FIXED_DT）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
D3_RUN = CWD / "customer-private/gen_run/batch_exec_d3_fill_109631"
D3_PACK = CWD / "d3_fill_s3_submission_109631.zip"
D3_FREEZE = CWD / "d3_fill_freeze_109616.zip"
D3_FREEZE_SHA = ("bedfc1b363c4aeb9c794ef71c58f8534f4049b3880cd870b9aa0ae1"
                 "2c03c1011")
D1_BATCH = Path.home() / "maifast/private_corpora/d1_fill_109631"
D1_PACK = CWD / "d1_fill_s3_submission_109631.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)
D3_USAGE_TOTAL = 20_511
D1_USAGE_TOTAL = 12_193


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def write_pack(pack: Path, members: dict[str, str]) -> str:
    pack.write_bytes(b"")
    with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    # 解压复验
    with zipfile.ZipFile(pack) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    return sha_b(pack.read_bytes())


def load_outcomes() -> tuple[dict, list[dict]]:
    outs: list[dict] = []
    for d in sorted(D3_RUN.glob("run-d3-fill-*")):
        s = json.loads((d / "summary.json").read_text(encoding="utf-8"))
        outs += s.get("outcomes") or []
    by_case = {o["case_id"]: o for o in outs}
    rows: list[dict] = []
    for f in sorted(D3_RUN.glob("run-d3-fill-*/candidates.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    uniq = {r["case"]["case_id"]: r for r in rows}
    return by_case, [uniq[c] for c in sorted(uniq)]


def pack_d3() -> str:
    from openkb_eval.datasets.builder.s2_generate.d3_mining import (
        bridge_consumption_verdict)
    from openkb_eval.datasets.builder.s2_generate.presubmit_review import (
        review_question_hygiene)
    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        build_qad3_gen_prompt)
    import importlib.util as iu
    spec = iu.spec_from_file_location("d3_specs_109168",
                                      REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    assert sha_b(D3_FREEZE.read_bytes()) == D3_FREEZE_SHA
    with zipfile.ZipFile(D3_FREEZE) as zf:
        tasks = {t["chain_id"]: t for t in json.loads(
            zf.read("d3_fill_freeze_109616_manifest.json"))["tasks"]}
    by_case, cands = load_outcomes()
    acc = [r for r in cands if by_case[r["case"]["case_id"]]["outcome"]
           == "accepted"]
    assert len(acc) == 5, f"accepted 应 5，实际 {len(acc)}"

    # 离线确定性门（与 109545 复筛同口径）
    kept, culled = [], []
    for row in acc:
        t = tasks[row["trace"]["task_id"]]
        reasons: list[str] = []
        reasons += bridge_consumption_verdict(
            t["bridge_key"], t["a_criterion"], t["b_consume"])["reasons"]
        if t["hop1_excerpt"] not in docs.get(t["doc_a_id"], "") \
                or t["hop2_excerpt"] not in docs.get(t["doc_b_id"], ""):
            reasons.append("EVIDENCE_ANCHOR")
        if sha(build_qad3_gen_prompt(t["chain_id"], t["doc_a_id"],
                                     t["hop1_excerpt"], t["doc_b_id"],
                                     t["hop2_excerpt"])) != t["prompt_sha256"]:
            reasons.append("PROMPT_FINGERPRINT")
        for f in review_question_hygiene(t["question"]):
            if f.severity in ("hard", "BLOCK"):
                reasons.append(f.code)
        (kept if not reasons else culled).append(
            {"case_id": row["case"]["case_id"], "task_id": t["chain_id"],
             "reasons": reasons})
    assert not culled, f"accepted 离线复验淘汰：{culled}"

    members: dict[str, str] = {}
    for row in kept:
        t = tasks[row["task_id"]]
        members[f"context_snapshots/{row['case_id']}.snapshot.txt"] = (
            f"[hop1|{t['doc_a_id']}]\n{t['hop1_excerpt']}\n\n"
            f"[hop2|{t['doc_b_id']}]\n{t['hop2_excerpt']}\n")
    kept_ids = {k["case_id"] for k in kept}
    members["candidates.jsonl"] = "\n".join(
        json.dumps(r, ensure_ascii=False) for r in
        sorted((r for r in acc if r["case"]["case_id"] in kept_ids),
               key=lambda r: r["case"]["case_id"])) + "\n"
    failures = [{"case_id": c, "task_id": o["task_id"], "outcome": o["outcome"]}
                for c, o in sorted(by_case.items())
                if o["outcome"] != "accepted"]
    members["batch_report_109631.json"] = json.dumps({
        "schema_version": "qad3-109631-fill-batch-report/1", "demand": 109631,
        "authorization_id": "auth-qad3-109631-11-20261210",
        "basis": "109616 冻结 d3_fill_freeze_109616.zip（109631 授权执行）",
        "freeze_sha256": D3_FREEZE_SHA,
        "requests_sent": 11, "usage_total": D3_USAGE_TOTAL,
        "hard_cap": 114_732, "retries": 0,
        "accepted": 5, "candidates_in_pack": len(kept_ids),
        "substitutes_not_sent": "QAD3-0260..0270（spec-only，未发送）",
        "failure_preserved": failures,
        "offline_gate": "锚定/指纹/卫生/桥接消费门（109545 同口径）5/5 通过",
        "ledger_final": "used=11/11 remaining=0（已发送口径）",
    }, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109631：QA-D3 补产 11 题 S3 送审包\n\n"
        "- 授权 auth-qad3-109631-11-20261210：QAD3-0249..0259 仅 11 题，"
        "每题一次零补试；实际 11 发、Σusage 20,511（硬上限 114,732）。\n"
        "- accepted 5（QAD3-0253、0254、0255、0256、0258），入包前离线门"
        "（锚定/指纹/卫生/桥接）全过；6 条失败（4 evidence_not_found + "
        "2 structural_check_failed）按矩阵保全于 batch_report_109631.json。\n"
        "- 替补 QAD3-0260..0270 仅规格留存，未发送、未占用题号。\n"
        "- 候选题号为模型执行顺序分配：accepted 段 QAD3-0253..0258（失败题号"
        "不回填）。\n")
    return write_pack(D3_PACK, members)


def pack_d1() -> str:
    led = json.loads((D1_BATCH / "runs/task_ledger.json")
                     .read_text(encoding="utf-8"))
    usage = {t: e.get("usage_known_total") for t, e in led["tasks"].items()}
    assert all(v for v in usage.values()), usage
    assert sum(usage.values()) == D1_USAGE_TOTAL, sum(usage.values())
    q = json.loads((D1_BATCH / "quota_ledger.json").read_text(encoding="utf-8"))
    assert q["used"] == 7 and len(q["settled"]) == 7
    rows, members = [], {}
    keep_files = ("candidates.jsonl", "provider_calls.jsonl",
                  "generation_summary.json", "verification_facts.json",
                  "evidence_unit_short_ids.json", "generation_failures.jsonl")
    for d in sorted((D1_BATCH / "runs").iterdir()):
        if not d.is_dir():
            continue
        tid = d.name.replace("run-109616-", "")
        for line in (d / "candidates.jsonl").read_text(
                encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        for f in sorted(d.iterdir()):
            if f.name in keep_files:
                members[f"runs/{d.name}/{f.name}"] = f.read_text(
                    encoding="utf-8")
        ra = d / "request_archive"
        if ra.exists():
            for f in sorted(ra.iterdir()):
                members[f"runs/{d.name}/request_archive/{f.name}"] = \
                    f.read_text(encoding="utf-8")
    assert len(rows) == 7, len(rows)
    ids = sorted(r["case"]["case_id"] for r in rows)
    assert ids == [f"QAD1-{n:04d}" for n in range(256, 263)], ids
    mapping = [{"task_id": r["trace"]["run_id"].replace("run-109616-", ""),
                "case_id": r["case"]["case_id"],
                "usage": usage[r["trace"]["run_id"].replace("run-109616-", "")]}
               for r in sorted(rows, key=lambda r: r["case"]["case_id"])]
    members["candidates.jsonl"] = "\n".join(
        json.dumps(r, ensure_ascii=False) for r in
        sorted(rows, key=lambda r: r["case"]["case_id"])) + "\n"
    members["batch_report_109631.json"] = json.dumps({
        "schema_version": "qad1-109631-fill-batch-report/1", "demand": 109631,
        "authorization_id": "auth-qad1-109631-7-20261210",
        "basis": "109616 冻结 d1_fill_freeze_109616.zip（103965 备件复用，"
                 "109631 授权执行；target_unit_ids 运行时自 est_plan 回并）",
        "freeze_sha256": ("4495f91445ad69fcad8f20199fa813b3a8ae0ff084751f"
                          "df3fe00fd1db0915aa"),
        "requests_sent": 7, "usage_total": D1_USAGE_TOTAL,
        "hard_cap": 65_771, "retries": 0,
        "done": 7, "candidates_in_pack": 7,
        "task_case_mapping": mapping,
        "ledger_final": "used=7/7 remaining=0（已发送口径；7/7 DONE 全候选）",
        "entry": "scripts/batch_exec_d1_fill_109631.py（freeze_precheck=True；"
                 "首任务单独成块）",
    }, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109631：QA-D1 补产 7 题 S3 送审包\n\n"
        "- 授权 auth-qad1-109631-7-20261210：QAD1-0256..0262（103965 冻结备件"
        " B001..B007），每题一次零补试；实际 7 发、Σusage 12,193"
        "（硬上限 65,771）。\n"
        "- 7/7 DONE 且全部产出候选；runs 逐任务文件与 request_archive 全量"
        " 留档，task→case 映射与 usage 见 batch_report_109631.json。\n"
        "- 编号延续统一登记口径（scan_allocated_case_ids）：上一号 "
        "QAD1-0255，本批自 QAD1-0256 顺序分配。\n")
    return write_pack(D1_PACK, members)


def main() -> int:
    d3_sha = pack_d3()
    d1_sha = pack_d1()
    print(f"D3 送审包：{D3_PACK.name}｜SHA-256 {d3_sha}")
    print(f"D1 送审包：{D1_PACK.name}｜SHA-256 {d1_sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
