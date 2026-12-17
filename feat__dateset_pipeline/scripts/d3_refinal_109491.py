# -*- coding: utf-8 -*-
"""109491：D3 最终冻结件——T087/T154 退回 + 220 题 S1 定版语料复验 + 确定性打包。

零模型调用。要点：
- 退回 T087/T154（109185 证据完整性门：b_consume 锚句在 S1 现行版不存在，
  旧版偏移 10509/8311）——原冻结件 d3_batch_final_109185.zip（sha256
  6abf262b…）及其 .preserved_109196 快照原样保留，退回记录入本件 manifest；
- 219 差额核清：109196 回执 awaiting 文字误写「219 题成批」，正确口径
  222−2=220（本件按 220 定批，差额系回执笔误，无数据口径依据）；
- S1 定版语料复验（版本账感知 loader，149 条 adopt=S1_POOL_CURRENT）：
  220 题逐题 ①hop1/hop2 excerpt 逐字∈现行版原文（证据完整性硬门）
  ②重渲染 prompt sha == 冻结 prompt_sha256（实发 prompt 复验）
  ③证据坐标（a_criterion/b_consume 在现行版原文中的偏移）记录入 manifest
  ④题面卫生硬门 + hop2 片段泄露 + a_yields←a_criterion 支撑复跑；
- 确定性打包（固定 date_time=(2026,12,9)，成员不变不重写）→
  d3_batch_final_109491.zip；账本不建立（授权执行时按 220 新建，used=0 起点）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    clause_supported, review_question_hygiene)
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    build_qad3_gen_prompt)
from openkb_eval.datasets.builder.s2_generate.d3_mining import _key_fragments  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m109168 = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m109168)
_spec.loader.exec_module(m109168)  # noqa: PLC2801 （只复用 load_corpus）
load_corpus = m109168.load_corpus

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
SRC_FREEZE = CWD / "d3_batch_final_109185.zip"
SRC_SHA = "6abf262b8a24394d9d6835256f0ee7d51371afa2bd41ea607dcad5f5af69a845"
OUT = CWD / "d3_batch_final_109491.zip"
RETIRE = {
    "D3R109168-T087": {"gate": "EVIDENCE_COMPLETENESS",
                       "detail": "b_consume 锚句在 S1 现行版不存在（旧版偏移 10509）"
                                 "→ 实际 prompt 变化；109185 证据完整性门退回",
                       "origin": "109196 影响报告 d3_conclusion.refreeze_needed"},
    "D3R109168-T154": {"gate": "EVIDENCE_COMPLETENESS",
                       "detail": "b_consume 锚句在 S1 现行版不存在（旧版偏移 8311）"
                                 "→ 实际 prompt 变化；109185 证据完整性门退回",
                       "origin": "109196 影响报告 d3_conclusion.refreeze_needed"},
}
FIXED_DT = (2026, 12, 9, 0, 0, 0)


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    assert sha_b(SRC_FREEZE.read_bytes()) == SRC_SHA, "源冻结件 SHA 不符"
    with zipfile.ZipFile(SRC_FREEZE) as zf:
        src_man = json.loads(zf.read("d3_batch_final_109185_manifest.json"))
        tasks = json.loads(
            zf.read("d3_batch_final_109185_tasks_detail.json"))["tasks"]
    assert len(tasks) == src_man["final_tasks"] == 222

    docs = load_corpus()
    assert len(docs) == 1023, f"版本账感知语料应 1023 docs，实际 {len(docs)}"

    keep, retired, coords, new_hard = [], [], {}, []
    for t in tasks:
        tid = t["task_id"]
        if tid in RETIRE:
            retired.append({"task_id": tid, "chain_id": t["chain_id"],
                            "budget_total": t["budget_total"],
                            **RETIRE[tid]})
            continue
        a_text, b_text = docs.get(t["doc_a_id"], ""), docs.get(t["doc_b_id"], "")
        issues: list[dict] = []
        # ① 证据完整性：excerpt 逐字∈现行版
        if t["hop1_excerpt"] not in a_text:
            issues.append({"gate": "EVIDENCE_COMPLETESS", "side": "a"})
        if t["hop2_excerpt"] not in b_text:
            issues.append({"gate": "EVIDENCE_COMPLETESS", "side": "b"})
        # ② 实发 prompt 复验
        prompt = build_qad3_gen_prompt(tid, t["doc_a_id"], t["hop1_excerpt"],
                                       t["doc_b_id"], t["hop2_excerpt"])
        if sha(prompt) != t["prompt_sha256"]:
            issues.append({"gate": "PROMPT_FINGERPRINT"})
        # ④ 题面卫生硬门 + 泄露 + 支撑（复跑）
        for f in review_question_hygiene(t["question"]):
            if f.severity in ("hard", "BLOCK"):
                issues.append({"gate": f.code, "level": f.severity,
                               "detail": f.message[:60]})
        for frag in _key_fragments(t["b_consume"]):
            if frag and frag in t["question"]:
                issues.append({"gate": "HOP2_FRAGMENT_LEAK", "detail": frag[:24]})
                break
        sup = clause_supported(t["a_yields"], t["a_criterion"],
                               re.sub(r"[\s\*|#>`]+", "", t["a_criterion"]))
        if not sup["supported"]:
            issues.append({"gate": "HOP1_CONCLUSION_UNSUPPORTED",
                           "detail": sup["anchor"]})
        if issues:
            new_hard.append({"task_id": tid, "issues": issues})
            continue
        keep.append(t)
        # ③ 证据坐标（现行版）
        coords[tid] = {
            "doc_a_id": t["doc_a_id"], "doc_b_id": t["doc_b_id"],
            "a_criterion_offset": a_text.find(t["a_criterion"]),
            "a_criterion_len": len(t["a_criterion"]),
            "b_consume_offset": b_text.find(t["b_consume"]),
            "b_consume_len": len(t["b_consume"]),
            "hop1_excerpt_offset": a_text.find(t["hop1_excerpt"]),
            "hop2_excerpt_offset": b_text.find(t["hop2_excerpt"]),
            "doc_a_sha256": sha(a_text)[:16], "doc_b_sha256": sha(b_text)[:16],
        }
        assert coords[tid]["a_criterion_offset"] >= 0 \
            and coords[tid]["b_consume_offset"] >= 0, f"{tid} 坐标缺失"

    assert len(retired) == 2 and not new_hard, \
        f"退回应 2（实际 {len(retired)}）；S1 定版复验新增 hard {new_hard[:3]}"
    n = len(keep)
    assert n == 220, f"保留应 220，实际 {n}"
    plan = sum(t["budget_total"] for t in keep)
    hard_cap = plan + 1
    assert retired[0]["budget_total"] + retired[1]["budget_total"] \
        == src_man["budget"]["budget_total_sum"] - plan, "退回预算对账不符"

    from openkb_eval.datasets.builder.s2_generate.qad3 import (
        scan_qad3_allocated_ids)
    gen_run = CWD / "customer-private/gen_run"
    ids = [c for c in scan_qad3_allocated_ids(gen_run) if c.startswith("QAD3-")]
    reg_max = max(int(c.rsplit("-", 1)[1]) for c in ids) if ids else 0
    first_num, last_num = reg_max + 1, reg_max + n

    manifest = {
        "schema_version": "qad3-109491-final/1", "demand": 109491,
        "pack_version": "deterministic-109491",
        "source_freeze": {"zip": "d3_batch_final_109185.zip", "sha256": SRC_SHA,
                          "final_tasks": 222,
                          "preserved": ["d3_batch_final_109185.zip"
                                        ".preserved_109196（原样保留）"]},
        "retired": retired,
        "retire_note": "T087/T154 按 109185 证据完整性门退回；原冻结件与逐题记录保留",
        "discrepanty_219": ("109196 回执 awaiting 文字误写「219 题成批」——正确口径 "
                            "222−2=220（15 命中=13 坐标/实发 prompt 不变 + 2 退回；"
                            "其余 207 题未命中）。219 无数据口径依据，系回执笔误，"
                            "本件按 220 定批更正"),
        "s1_final_recheck": {
            "corpus": {"total": len(docs),
                       "s1_package_sha256": src_man["corpus"]["s1_package_sha256"],
                       "ledger": "S2语料版本记录_149定版_109196.json"
                                 "（149 条 adopt=S1_POOL_CURRENT）"},
            "gates": "①excerpt 逐字∈现行版（证据完整性）②重渲染 prompt sha==冻结指纹"
                     "（实发 prompt）③证据坐标记录（a_criterion/b_consume 偏移）"
                     "④题面卫生硬门+hop2 泄露+a_yields 支撑复跑",
            "new_hard_failures": 0,
            "coordinates": coords},
        "final_tasks": n,
        "numbering": f"QAD3 复扫 gen_run max={reg_max:04d}；新号自 QAD3-{first_num:04d}"
                     f" 起，区间 QAD3-{first_num:04d}~{last_num:04d}"
                     f"（{n} 题连续；执行时 allocator 复扫确认）",
        "execution_version": dict(src_man["execution_version"],
                                  authorization_id="auth-qad3-109491-220-20261209"),
        "budget": {"tasks": n, "budget_total_sum": plan,
                   "execution_cap_suggestion": f"硬上限 {hard_cap}（=Σbudget+1）",
                   "vs_109185": {"sum_222": src_man["budget"]["budget_total_sum"],
                                 "retired_sum": src_man["budget"]["budget_total_sum"]
                                                - plan}},
        "ledger_preregister": {"path": "customer-private/gen_run/"
                                       "batch_exec_d3_108836/quota_ledger.json",
                               "authorized_on_execution": n,
                               "note": "109191 拦停于冻结件复验，未落盘账本；"
                                       "授权执行时按 220 新建（used=0 起点）"},
        "model_calls": 0,
    }
    members = {
        "d3_batch_final_109491_manifest.json": json.dumps(
            manifest, ensure_ascii=False, indent=1),
        "d3_batch_final_109491_tasks_detail.json": json.dumps(
            {"count": n, "tasks": keep}, ensure_ascii=False, indent=1),
    }

    def _member_shas(p: Path) -> dict[str, str] | None:
        if not p.exists():
            return None
        with zipfile.ZipFile(p) as zf:
            return {nm: sha_b(zf.read(nm)) for nm in zf.namelist()
                    if nm != "SHA256SUMS.txt"}

    new_shas = {nm: sha_b(c.encode("utf-8")) for nm, c in members.items()}
    if _member_shas(OUT) != new_shas:
        OUT.write_bytes(b"")
        with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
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
    with zipfile.ZipFile(OUT) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [nm for nm in zf.namelist() if nm != "SHA256SUMS.txt"
               and sha_b(zf.read(nm)) != sums[nm]]
        assert not bad, bad
        m2 = json.loads(zf.read("d3_batch_final_109491_manifest.json"))
        t2 = json.loads(zf.read("d3_batch_final_109491_tasks_detail.json"))
        assert m2["final_tasks"] == t2["count"] == 220
        assert len(m2["s1_final_recheck"]["coordinates"]) == 220
        # 独立抽查：坐标可回验（前 5 题）
        docs2 = docs
        for t in t2["tasks"][:5]:
            c = m2["s1_final_recheck"]["coordinates"][t["task_id"]]
            assert docs2[t["doc_a_id"]][c["a_criterion_offset"]:
                                        c["a_criterion_offset"]
                                        + c["a_criterion_len"]] == t["a_criterion"]
            assert docs2[t["doc_b_id"]][c["b_consume_offset"]:
                                        c["b_consume_offset"]
                                        + c["b_consume_len"]] == t["b_consume"]
    full_sha = sha_b(OUT.read_bytes())
    print(f"[refinal] 最终冻结件：{OUT}")
    print(f"[refinal] 完整 SHA-256：{full_sha}")
    print(f"[refinal] 220 题（222−2：T087/T154 退回；退回预算 "
          f"{src_man['budget']['budget_total_sum'] - plan:,}）")
    print(f"[refinal] Σbudget={plan:,}｜硬上限={hard_cap:,}｜新号 QAD3-"
          f"{first_num:04d}~{last_num:04d}｜账本未落盘（授权时按 220 建立）")
    print(f"[refinal] 219 差额核清：回执笔误，正确 220（13 命中不变+207 未命中+2 退回）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
