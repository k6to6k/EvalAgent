# -*- coding: utf-8 -*-
"""106383：QAD2-0056（D2N-019）离线回收——验过入原题号（零模型调用）。

依据：106383 授权「离线回收验过就入原题号」。原始响应已保全（106381 暂停时落盘），
解析层修复（strict=False 控制字符）后字段完整、模型回写 span 与冻结 span 全等。

回收门（全过才入原题号）：
  R1 parse_model_json 通过且 status=generated、题干/答案/要点/改写非空
  R2 模型回写 evidence_span == 冻结件 evidence_span（证据绑定无损）
  R3 span 原文可寻址（池文档全文）
  R4 题面判断点去重：与 99836/98794/native/本批 9 题（face）零同判断点
  R5 digest 唯一（与既有 QAD2 全部 digest 不撞）

落盘：QAD2-0056/{candidates.jsonl, source_snapshot.json}；checkpoint D2N-019 →
recovered_offline；exec_report_106381 任务状态与结算更新；账本零改动（1246 已 settle）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN = ROOT / "customer-private/gen_run"
RUN = GEN / "batch_exec_d2_106378"
FREEZE = ROOT / "d2_freeze_106378.zip"
POOL_DIR = ROOT / "SEC-D4库外池_北京市政策文件_589篇_20261123"

DEMAND, TASK_ID, CASE_ID = 106383, "D2N-019", "QAD2-0056"


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _norm(s): return re.sub(r"\s+", "", s or "")
def _grams(s, n=4):
    t = _norm(s)
    return {t[i:i+n] for i in range(max(0, len(t)-n+1))} if len(t) >= n else {t}
def same_judgment(a, b):
    na, nb = _norm(a), _norm(b)
    if not na or not nb: return False
    if na == nb: return True
    if len(na) >= 20 and len(nb) >= 20 and (na in nb or nb in na): return True
    ga, gb = _grams(a), _grams(b)
    return bool(ga and gb) and len(ga & gb)/len(ga | gb) >= 0.5


def parse_model_json(raw: str) -> dict:
    fence = re.match(r"^```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", raw.strip(), re.S)
    return json.loads(fence.group(1) if fence else raw, strict=False)


def main() -> int:
    call = json.loads((RUN / CASE_ID / "provider_calls.jsonl")
                      .read_text(encoding="utf-8").strip())
    assert call["task_id"] == TASK_ID and call["case_id"] == CASE_ID
    raw = call["raw_response_full"]

    with zipfile.ZipFile(FREEZE) as zf:
        det = json.loads(zf.read("d2_freeze_106378_tasks_detail.json"))
    t = next(x for x in det["tasks"] if x["task_id"] == TASK_ID)

    # R1 解析与字段
    obj = parse_model_json(raw)
    assert obj["status"] == "generated"
    q, ga, aps = obj["question"], obj["gold_answer"], obj["answer_points"]
    assert q and ga and aps and obj.get("paraphrases")
    # R2 span 绑定
    assert obj["evidence_span"] == t["evidence_span"], "模型回写 span ≠ 冻结 span"
    # R3 原文可寻址
    reg = json.loads((POOL_DIR / "registry.json").read_text(encoding="utf-8"))
    byid = {i["doc_id"]: i for i in reg["items"]}
    doc_text = (POOL_DIR / byid[t["gold"]["doc_id"]]["path"]).read_text(encoding="utf-8")
    assert obj["evidence_span"] in doc_text, "span 不在池文档原文"
    # R4 题面判断点去重（face=既有 QAD2 全部题面，排除本回收）
    face = {}
    for f in GEN.rglob("candidates.jsonl"):
        if RUN / CASE_ID == f.parent:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                c = rec.get("case") or {}
                if str(c.get("case_id", "")).startswith("QAD2-"):
                    face[c["case_id"]] = c.get("question", "")
    dup = [cid for cid, oq in face.items() if same_judgment(q, oq)]
    assert not dup, f"题面与既有题同判断点：{dup[:3]}"
    # R5 digest 唯一
    from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256
    dg = digest_spec_sha256(unit_id=CASE_ID, unit_revision="r1", question=q,
                            gold_doc_ids=[t["gold"]["doc_id"]], answer_points=aps,
                            gold_spans=[obj["evidence_span"]],
                            paraphrases=obj.get("paraphrases") or None)
    for f in GEN.rglob("candidates.jsonl"):
        if f.parent == RUN / CASE_ID:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = (json.loads(line).get("case") or {})
                assert c.get("digest_sha256") != dg, "digest 撞号"

    # —— 验过入原题号 ——
    rec = {"case": {"case_id": CASE_ID, "dataset_id": "QA-D2", "question": q,
                    "paraphrases": obj.get("paraphrases") or [],
                    "gold_answer": ga, "answer_points": aps,
                    "gold_spans": [{"doc_id": t["gold"]["doc_id"],
                                    "span": obj["evidence_span"]}],
                    "gold_doc_ids": [t["gold"]["doc_id"]], "digest_sha256": dg,
                    "digest_algo": "s2-revision-canonical/2", "source": "SELF_GEN",
                    "metadata": {"is_test_output": True, "unit_revision": "r1",
                                 "task_source": TASK_ID, "track": "PUBLIC（拟定）",
                                 "source_license": t["gold"]["license"],
                                 "source_pool": t["gold"]["pool"],
                                 "source_url": t["gold"].get("source_url"),
                                 "authorization": "demand-106381",
                                 "recovered_offline": True,
                                 "recovery": "106383——解析层 strict=False 修复后离线"
                                             "回收已保全原始响应；零新增调用",
                                 "semantic_check": "left_to_S3"}},
           "trace": {"case_id": CASE_ID, "dataset_id": "QA-D2", "seed_id": TASK_ID,
                     "frozen_task_id": t["frozen_task_id"],
                     "model_name": call["model_reported"], "model_calls": 1,
                     "prompt_sha256": call["prompt_sha256"],
                     "est_input_tokens": call["est"],
                     "usage_total_tokens": call["usage_total"],
                     "pipeline_version": "s2-d2-selfgen/106381+offline-recovery-106383",
                     "template_version": "D2_SELF_GEN_TEMPLATE/0.1.0",
                     "generated_at": datetime.now(timezone.utc).isoformat(),
                     "recovered_at_demand": DEMAND,
                     "is_test_output": True, "semantic_check": "left_to_S3"}}
    (RUN / CASE_ID / "candidates.jsonl").write_text(
        json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    (RUN / CASE_ID / "source_snapshot.json").write_text(
        json.dumps({"doc_id": t["gold"]["doc_id"], "title": t["gold"].get("title"),
                    "license": t["gold"]["license"],
                    "source_url": t["gold"].get("source_url"),
                    "text": doc_text[:20000],
                    "text_sha256": sha(doc_text[:20000]),
                    "batch": t["gold"]["pool"],
                    "evidence_span": t["evidence_span"],
                    "span_sha256": t["span_sha256"]},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    # checkpoint / exec_report / 账本
    cp = json.loads((RUN / "checkpoint.json").read_text(encoding="utf-8"))
    cp["done_task_ids"][TASK_ID] = "recovered_offline"
    cp["case_ids"] = sorted(set(cp.get("case_ids", []) + [CASE_ID]))
    cp["recovery_note"] = f"{DEMAND}: D2N-019 离线回收验过入原题号 {CASE_ID}"
    (RUN / "checkpoint.json").write_text(
        json.dumps(cp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    rep = json.loads((RUN / f"exec_report_106381.json").read_text(encoding="utf-8"))
    old = rep["tasks"][TASK_ID]
    rep["tasks"][TASK_ID] = {**old, "outcome": "recovered_offline",
                             "prior_outcome": "parse_failed",
                             "recovered_by": f"demand-{DEMAND}",
                             "digest": dg[:16], "question": q[:60],
                             "usage": call["usage_total"]}
    st = rep["settlement"]
    st["candidates"] = st["candidates"] + 1
    st["case_ids"] = sorted(set(st["case_ids"] + [CASE_ID]))
    st["independent_judgment_points"]["unique_evidence_spans"] += 1
    st["recovered_offline"] = {CASE_ID: "D2N-019——strict=False 修复后离线回收；零新增调用"}
    (RUN / "exec_report_106381.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8", newline="\n")
    led = json.loads((RUN / "quota_ledger.json").read_text(encoding="utf-8"))
    print(f"回收入原题号：{CASE_ID} | R1-R5 全过 | digest={dg[:16]}")
    print(f"题面：{q[:70]}")
    print(f"checkpoint：D2N-019 → recovered_offline | 候选 {st['candidates']} | "
          f"独立判断点 {st['independent_judgment_points']['unique_evidence_spans']}")
    print(f"账本零改动复验：authorized={led['authorized']} used={led['used']} "
          f"reservations={list(led['reservations'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
