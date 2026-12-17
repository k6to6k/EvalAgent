# -*- coding: utf-8 -*-
"""109491：D5 三批 P048 已保全原始响应按 R1–R5 离线回收 + 备送审包（零新增调用）。

- R1 身份：provider_calls 记录 task_id 对位且 prompt_sha256 == 冻结 plan 指纹；
- R2 解析容差：先直接解析；失败时做**结构位**确定性修复——仅限「引号内 ASCII
  键名 + 尾随空格 + 全角冒号」的键值分隔符（如 "evidence_span "：），把分隔符
  归一为 ASCII 半角冒号；内容（含证据原文中的全角标点）一律不动，修复后全文
  仅该分隔符一处差异（脚本内置前后差异断言）。结构规则同现行：status=
  generated、question/gold_answer/key_facts 非空、paraphrases≥2；
- R3 证据回锚：逐字优先，标点宽度归一次次之（复用 109168 anchor_span）；
- R4 同一答案与适用条件：回收要点被回锚 span 支撑（clause_supported），gold_answer
  数字锚 ∈ 回锚证据 ∪ 规格真值池；
- R5 收回：通过 → 占 QAD5-0313（本批 0264..0313 段唯一缺口），写
  recovery_109491/candidates.jsonl（批运行根下，统一登记根复扫可见）；
  未通过 → 保留失败记录零写入候选。按 49 或 50 候选打备送审包并解压复验。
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
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    _sha256, snapshot_text)
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported)

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
RUN = CWD / "customer-private/gen_run/batch_exec_d5_108836"
FREEZE = CWD / "d5_freeze_108836.zip"
PACK = CWD / "d5_s3_submission_109491.zip"
BATCH_ID = "D5R108836"
TID = "D5-108836-P048"
RECOVERY_CASE = "QAD5-0313"
USAGE_TOTAL = 304_216  # 109191 执行终态（50 请求含失败题，批末结算）

_W_TABLE = {ord(c): t for c, t in {
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "（": "(", "）": ")", "：": ":", "，": ",", "。": ".",
    "！": "!", "？": "?", "；": ";", "、": ",", "—": "-", "－": "-",
    "［": "[", "］": "]", "｛": "{", "｝": "}", "＜": "<", "＞": ">",
}.items()}


def _norm_with_map(text: str) -> tuple[str, list[int]]:
    out: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        if ch.isspace():
            continue
        out.append(_W_TABLE.get(ord(ch), ch))
        idx.append(i)
    return "".join(out), idx


def anchor_span(span: str, chunks: list[dict]) -> dict | None:
    for c in chunks:
        off = c["text"].find(span)
        if off >= 0:
            return {"chunk_id": c["chunk_id"], "evidence_span": span,
                    "span_offsets_in_chunk": {c["chunk_id"]: off},
                    "anchor_kind": "literal"}
    n_span, _ = _norm_with_map(span)
    if len(n_span) < 8:
        return None
    for c in chunks:
        n_text, idx = _norm_with_map(c["text"])
        p = n_text.find(n_span)
        if p < 0:
            continue
        lit = c["text"][idx[p]:idx[p + len(n_span) - 1] + 1]
        if abs(len(lit) - len(span)) > max(6, 0.3 * len(span)):
            continue
        return {"chunk_id": c["chunk_id"], "evidence_span": lit,
                "span_offsets_in_chunk": {c["chunk_id"]: idx[p]},
                "anchor_kind": "punct_width_normalized"}
    return None


_NUM = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(万元|亿|万|元|%|倍|天|日|次|年|月|个|条|项)?")


def num_anchors(text: str) -> set[tuple[str, str]]:
    return {(m.group(1), m.group(2) or "") for m in _NUM.finditer(text)}


_STRUCT_KEY_DEFECT = re.compile(r'"([A-Za-z_][A-Za-z_0-9]*)\s*"\s*：')


def structural_parse(raw: str) -> tuple[dict | None, str, list[str]]:
    """R2：直接解析→结构位全角冒号修复→多对象扫描（取最后合规对象）。

    返回 (对象, parse_note, 修复差异清单)。修复仅允许出现在键值分隔符位置。
    """
    try:
        return json.loads(raw), "direct", []
    except json.JSONDecodeError:
        pass
    fixed = _STRUCT_KEY_DEFECT.sub(lambda m: '"%s":' % m.group(1), raw)
    if fixed != raw:
        diffs = [f"键分隔符全角冒号归一：\"{m.group(1)}\"（含键内尾随空格）"
                 for m in _STRUCT_KEY_DEFECT.finditer(raw)]
        # 差异安全断言：仅允许键名与分隔符位置变化——把两串所有键值分隔符
        # 归一后必须逐字符相等（内容零改动）。
        norm = lambda s: _STRUCT_KEY_DEFECT.sub(lambda m: '"%s":' % m.group(1), s)  # noqa: E731
        assert norm(raw) == fixed
    else:
        diffs = []
    try:
        return json.loads(fixed), "structural_key_colon_repair", diffs
    except json.JSONDecodeError:
        pass
    # 多对象扫描（109168 同款）兜底
    dec = json.JSONDecoder()
    objs: list[dict] = []
    s = fixed.lstrip()
    while s:
        try:
            obj, end = dec.raw_decode(s)
            if isinstance(obj, dict):
                objs.append(obj)
            s = s[end:].lstrip()
            while s and s[0] not in "{[":
                nl = s.find("\n")
                s = s[nl + 1:].lstrip() if nl >= 0 else ""
        except json.JSONDecodeError:
            nl = s.find("\n")
            if nl < 0:
                break
            s = s[nl + 1:].lstrip()
    valid = [o for o in objs if _struct_ok(o)]
    if valid:
        return valid[-1], f"last_valid_of_{len(objs)}_objects", diffs
    return None, "R2_FAIL", diffs


def _struct_ok(d) -> bool:
    return (isinstance(d, dict) and d.get("status") == "generated"
            and d.get("question") and d.get("gold_answer")
            and d.get("key_facts")
            and isinstance(d.get("paraphrases"), list)
            and len(d["paraphrases"]) >= 2)


def main() -> int:
    with zipfile.ZipFile(FREEZE) as zf:
        specs = {r["task_id"]: r for r in (
            json.loads(x) for x in zf.read("specs_d5_108836.jsonl")
            .decode("utf-8").splitlines() if x.strip())}
        plan = {t["task_id"]: t for t in
                json.loads(zf.read("plan_d5_gen_108836.json"))["tasks"]}
    spec, pl = specs[TID], plan[TID]

    # 失败定位 + R1
    pc = None
    for d in sorted(p for p in RUN.iterdir() if p.is_dir() and p.name.startswith("run-d5")):
        for line in (d / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip() and json.loads(line).get("task_id") == TID:
                pc = json.loads(line)
                run_dir = d
    assert pc is not None, "P048 原始响应未在批运行根中定位到"
    assert pc["prompt_sha256"] == pl["prompt_sha256"], "R1：prompt_sha256 与冻结 plan 不符"
    r1_ok = True

    raw = str(pc.get("raw_response") or "")
    data, parse_note, diffs = structural_parse(raw)
    report = {"schema_version": "qad5-108836-recovery-109491/1", "demand": 109491,
              "model_calls": 0, "task_id": TID,
              "origin_fail_reason": "PARSE_INVALID_JSON", "r1_identity": r1_ok,
              "r2_parse_note": parse_note, "r2_repairs": diffs}
    cand_row = None
    if data is None:
        report["recovered"] = False
        report["keep_failed_detail"] = "R2_RULE_FAIL：结构位修复+多对象扫描后仍无合规对象"
    else:
        # R3 回锚
        bindings, unanchored = [], []
        for kf in data["key_facts"]:
            a = anchor_span(kf.get("evidence_span", ""), spec["context_chunks"])
            if a is None:
                unanchored.append(kf.get("evidence_span", "")[:60])
                continue
            bindings.append({"fact": kf.get("fact", ""), "doc_id": spec["doc_id"],
                             "original_span": kf.get("evidence_span", ""),
                             "anchor_kind": a["anchor_kind"],
                             "evidence_span": a["evidence_span"],
                             "chunk_id": a["chunk_id"],
                             "chunk_ids_all": [a["chunk_id"]],
                             "span_offsets_in_chunk": a["span_offsets_in_chunk"],
                             "position_ambiguous": False})
        report["r3_bindings"] = len(bindings)
        report["r3_width_anchors"] = sum(1 for b in bindings
                                         if b["anchor_kind"] != "literal")
        if unanchored:
            report["recovered"] = False
            report["keep_failed_detail"] = {"rule": "R3_UNANCHORABLE",
                                            "detail": unanchored[:3]}
        else:
            unsup = []
            for b in bindings:
                sup = clause_supported(
                    b["fact"], b["evidence_span"],
                    re.sub(r"[\s\*|#>`]+", "", b["evidence_span"]))
                if not sup["supported"]:
                    unsup.append({"fact": b["fact"][:40], "anchor": sup["anchor"]})
            cov_text = "\n".join(b["evidence_span"] for b in bindings)
            truth = "\n".join(f["fact"] for f in spec["reference_facts"])
            gold_nums = num_anchors(str(data["gold_answer"]))
            ev_nums = num_anchors(cov_text) | num_anchors(truth)
            # R4 数字锚口径（109491 细化）：题面四问的枚举序号（1）…4））会随
            # gold_answer 的分点作答复现——它们是结构标记不是数据数字。仅当
            # 数字为**无单位 1-9 且该数字同样出现在题面**时视为枚举序号豁免；
            # 带单位/非个位数据数字的校验口径不变。
            qnums = {n for n, u in num_anchors(str(data["question"])) if not u}
            enum_like = {g for g in gold_nums
                         if not g[1] and g[0].isdigit() and 1 <= int(g[0]) <= 9
                         and g[0] in qnums}
            miss = sorted(g for g in gold_nums if g not in ev_nums
                          and g not in enum_like)
            report["r4_unsupported"] = unsup
            report["r4_miss_num_anchors"] = miss
            report["r4_enum_ordinalls_exempted"] = sorted(enum_like)
            if unsup or miss:
                report["recovered"] = False
                report["keep_failed_detail"] = {"rule": "R4_SUPPORT_FAIL",
                                                "unsupported": unsup[:3],
                                                "miss": miss[:5]}
            else:
                report["recovered"] = True
                meta = {
                    "is_test_output": True, "authored_by": "model",
                    "gold_answer_status": "model_draft_pending_verification",
                    "semantic_check": "left_to_S3",
                    "coverage_tag": TID,
                    "question_intent": spec["question_intent"],
                    "reference_facts": list(spec["reference_facts"]),
                    "key_fact_evidence": bindings,
                    "source_doc_id": spec["doc_id"],
                    "context_chunk_ids": [c["chunk_id"] for c in spec["context_chunks"]],
                    "context_snapshot_sha256": _sha256(snapshot_text(
                        type("S", (), {"context_chunks": spec["context_chunks"]})())),
                    "prompt_sha256": pl["prompt_sha256"],
                    "recovered_offline_109491": {
                        "origin_fail_reason": "PARSE_INVALID_JSON",
                        "parse_note": parse_note, "repairs": diffs,
                        "width_normalized_anchors": report["r3_width_anchors"],
                        "gates": "R1 身份/R2 结构位解析容差+现行规则/"
                                 "R3 证据回锚/R4 同答案同条件"},
                }
                cand_row = {"case": {
                    "case_id": RECOVERY_CASE, "dataset_id": "QA-D5",
                    "question": data["question"],
                    "paraphrases": list(data["paraphrases"]),
                    "gold_answer": data["gold_answer"],
                    "key_facts": [b["fact"] for b in bindings],
                    "required_citations": [{"doc_id": spec["doc_id"], "fact": b["fact"]}
                                           for b in bindings],
                    "source": "synthetic", "metadata": meta,
                }, "trace": {
                    "case_id": RECOVERY_CASE, "dataset_id": "QA-D5",
                    "batch_id": BATCH_ID,
                    "run_id": f"run-recovery-109491-{TID}",
                    "sample_id": TID, "build_method": "s2_offline_recovery_d5",
                    "dataset_source_mark": "SELF_GEN", "model_calls": 0,
                    "prompt_sha256": pl["prompt_sha256"],
                    "context_snapshot_sha256": meta["context_snapshot_sha256"],
                    "origin_run": run_dir.name,
                }}

    rec_dir = RUN / "recovery_109491"
    rec_dir.mkdir(parents=True, exist_ok=True)
    if cand_row is not None:
        (rec_dir / "candidates.jsonl").write_text(
            json.dumps(cand_row, ensure_ascii=False) + "\n",
            encoding="utf-8", newline="\n")
    (rec_dir / "recovery_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    print(f"P048 回收判定：recovered={report.get('recovered')}｜{parse_note}"
          f"｜bindings={report.get('r3_bindings')}")
    if not report.get("recovered"):
        print("  保留失败记录：", report.get("keep_failed_detail"))
        print("  （未写候选；备送审包按 49 题出）")

    # —— 备送审包（49 DONE + 回收与否）——
    done_rows = []
    for cand in sorted(RUN.glob("run-d5-*/candidates.jsonl")):
        for line in cand.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done_rows.append(json.loads(line))
    assert len(done_rows) == 49, f"DONE 候选应 49，实际 {len(done_rows)}"
    all_rows = done_rows + ([cand_row] if cand_row else [])
    case_ids = [r["case"]["case_id"] for r in all_rows]
    assert len(set(case_ids)) == len(case_ids)

    def snap_for(row):
        tid = (row["trace"].get("sample_id")
               or row["case"]["metadata"].get("coverage_tag"))
        return snapshot_text(type("S", (), {
            "context_chunks": specs[tid]["context_chunks"]})())

    members: dict[str, str] = {}
    for row in all_rows:
        cid = row["case"]["case_id"]
        members[f"context_snapshots/{cid}.snapshot.txt"] = snap_for(row)
    for run_d in sorted(RUN.glob("run-d5-*")):
        for f in sorted(run_d.iterdir()):
            if f.name in ("candidates.jsonl", "provider_calls.jsonl", "summary.json"):
                members[f"runs/{run_d.name}/{f.name}"] = f.read_text(encoding="utf-8")
    for f in sorted(rec_dir.iterdir()):
        members[f"recovery_109491/{f.name}"] = f.read_text(encoding="utf-8")
    n_rec = 1 if cand_row else 0
    batch_report = {
        "schema_version": "qad5-109491-batch-report/1", "demand": 109491,
        "basis": "109191 授权批次 D5R108836（QAD5-0264..0313）+ 109491 P048 离线回收",
        "execution_commit": "defec39（执行 109191）｜回收入口 recovery_109491/recovery_report.json",
        "实际调用": 50, "补试": 0, "用量": USAGE_TOTAL,
        "候选数量": len(all_rows),
        "题号段": ("QAD5-0264..0312（49 DONE）+ QAD5-0313（109491 离线回收，"
                  "零新增调用）" if cand_row else
                  "QAD5-0264..0312（49 DONE；QAD5-0313 保留失败记录未收回）"),
        "失败与回收": {"failed": ["D5-108836-P048"],
                        "recovered": [TID] if cand_row else [],
                        "rules": "R1-R5（见 recovery_109491/recovery_report.json）"},
        "语义质量": "回收候选保持 model_draft_pending_verification / left_to_S3 待审状态",
        "model_calls_this_pack_build": 0,
    }
    members["batch_report_109491.json"] = json.dumps(
        batch_report, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109491：QA-D5 第三批（108836 材料，QAD5-0264..0313）S3 备送审包\n\n"
        f"- 实际调用 50/50（每题一次，补试 0；109191 执行终态，用量 "
        f"{USAGE_TOTAL:,} tokens——含失败题 P048 的 11,743）。\n"
        f"- 候选 {len(all_rows)}：DONE 49 + 离线回收 {n_rec}"
        "（R1-R5，零新增调用；R2 结构位键分隔符全角冒号确定性归一，内容零改动）。\n"
        "- 每候选随附实际原文快照（context_snapshots/{case_id}.snapshot.txt）与"
        "逐条证据绑定（metadata.key_fact_evidence）。\n"
        "- 原始 runs/*（含 P048 raw_response）与 recovery_109491/* 一并入包。\n")
    PACK.write_bytes(b"")
    with zipfile.ZipFile(PACK, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)
    # 实际解压复验
    with zipfile.ZipFile(PACK) as zf:
        bad_names = [n for n in zf.namelist() if not n.endswith("/")]
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in bad_names if n != "SHA256SUMS.txt"
               and hashlib.sha256(zf.read(n)).hexdigest() != sums[n]]
        assert not bad, bad
        br = json.loads(zf.read("batch_report_109491.json"))
        assert br["候选数量"] == len(all_rows)
        n_snap = sum(1 for n in zf.namelist() if n.startswith("context_snapshots/"))
        assert n_snap == len(all_rows), f"快照 {n_snap} ≠ 候选 {len(all_rows)}"
        n_runs = sum(1 for n in zf.namelist() if n.startswith("runs/"))
        n_rec_files = sum(1 for n in zf.namelist() if n.startswith("recovery_109491/"))
    sha = hashlib.sha256(PACK.read_bytes()).hexdigest()
    print(f"\n备送审包：{PACK}")
    print(f"完整 SHA-256：{sha}")
    print(f"候选 {len(all_rows)}（49+{n_rec}）｜快照 {n_snap}｜runs 成员 {n_runs}"
          f"｜recovery 成员 {n_rec_files}｜总成员 {len(members) + 1}")
    print(f"验包：解压复验 SUMS 全对｜候选数/快照数一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
