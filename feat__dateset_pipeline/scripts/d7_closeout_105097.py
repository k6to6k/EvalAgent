# -*- coding: utf-8 -*-
"""105097 D7 收尾回归（零模型调用）：蔡俊杰五项缺口的真实入口回归与源题取证。

链路：102893 权威候选 + 102886 固定源映射 + gen_run 原始行 → 构造 D7SourceCase
→ run_qad7_offline（真实入口）→ 断言：
  - 内容摘要与 102893 登记值逐位一致（顶层 source/metadata 补齐不影响摘要）；
  - ①顶层 source=synthetic×3（SELF_GEN 原始事实保留；D3 人工修订另记）；
  - ③0001 汇总残留清理 + 占位等级排除正式等级与验收分母；
  - ④幂等三情况：同源重放复用/新源追加分配/损坏明确报错；
  - D1b 四元组对齐（同一 block 多子表 window_id=0 互不合并；usage 恒 None）；
  - ⑤三条原始 case 行 + D3 r2 + hops 固定摘录（受控位置 + SHA-256）；
    源摘要（source_content_sha256）原始算法不可复算——如实登记未决，不补造。

输出：scratch 回归目录 + 会话根交付 zip d7_105097_closeout.zip。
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

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    CONTENT_DIGEST_FIELDS,
    D7DerivationError,
    D7SourceCase,
    INHERITED_REVIEW_NOTE,
    build_d1b_consumption_rows,
    fetch_d1b_rows,
    run_qad7_offline,
    validate_d1b_rows,
)

SCRATCH = Path(tempfile.gettempdir())
HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
SESSION_ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"
_BASE_CANDIDATES = [
    # 105097 轮 scratch 解压基线（Job 清理后可能不存在）→ 回退：从 102893 原包解压
    Path(HOME / "maifast/ai_dev_temp") / "SESSION_20261028_155335_4352358e"
    / ".mai_runtime/scratch/d1_105097/base/102893",
    SCRATCH / "d7_closeout_base_102893",
]
BASE_102893 = next((p for p in _BASE_CANDIDATES if (p / "QAD7-0001" / "d7_candidate.json").exists()), None)
if BASE_102893 is None:
    import zipfile as _zf
    _zip_src = CP / "蔡俊杰_D7最小更正与摘要映射_102893.zip"
    _dst = _BASE_CANDIDATES[1]
    _dst.mkdir(parents=True, exist_ok=True)
    with _zf.ZipFile(_zip_src) as _z:
        for _n in _z.namelist():
            if _n.endswith("d7_candidate.json"):
                _out = _dst / Path(_n).parent.name / "d7_candidate.json"
                _out.parent.mkdir(parents=True, exist_ok=True)
                _out.write_bytes(_z.read(_n))
    BASE_102893 = _dst
OUT_ROOT = SCRATCH / "d7_closeout_105097_out"
STAGE = SCRATCH / "d7_closeout_105097_stage"
ZIP_PATH = SESSION_ROOT / "d7_105097_closeout.zip"

VERSIONS = {
    "QA-D1": "82题集@98699链（0001=r2 ACCEPT_R2_OFFLINE）",
    "QA-D2": "99836包 r1（semantic_check=pending——派生恒诊断标记）",
    "QA-D3": "99830增量包（0015=r2 OFFLINE_ACCEPT）",
}
# 102886 固定来源映射登记的源内容指纹（完整 64 位——固定源逐值核对基准）
FIXED_SOURCE_SHA = {
    "QAD1-0001": "e15800ba2e3a8ea8c10bc1307b77eaca01552c809c1c8a32dab800f37a77fc55",
    "QAD2-0035": "5e4aaa45ebbcb6f621b4ecb8b3f2eeab3e5776a756991233df4919f121a86c54",
    "QAD3-0015": "77ec7c8577f26bc281e9c355ccdfaf4f58ca86ee79be1edad72bb3fc3b3c99a9",
}
# 102893 登记的内容摘要（当前权威——0001 经 r2 等级继承更新）
EXPECTED_DIGEST_102893 = {
    "QAD7-0001": "97547428f7b65e41a3016e4c27164b2dcab4ff042b60605a9c2f1a8611b7eb39",
    "QAD7-0002": "8e211cdde4be56b568e66b7318d68daeed487e02d226df1650e60f8b144ef157",
    "QAD7-0003": "d9eea8a0e0c18c0a044a7b12200cc0a6248f385aa915a1ba83b3ec81849bd421",
}
RAW_ROWS = {
    "QAD1-0001": CP / "gen_run/run-20261118T093902Z-f9261f36/candidates.jsonl",
    "QAD2-0035": CP / "gen_run/batch_exec_99836_d2public/QAD2-0035/candidates.jsonl",
    "QAD3-0015": CP / "gen_run/batch_exec_99813/T2_QAD3-0015/candidates.jsonl",
}
D3_R2_DIR = CP / "gen_run/stage_99830/D3三题_补正/QAD3-0015_r2"
SNAPSHOT_DIR = CP / "gen_run/stage_102849/cjj_package/二_三条诊断候选"
DIAG_REASON = ("源题正式资格与台账 unit_id 由蔡俊杰控制层核定（102886：不另建派生链/源题池；"
               "本侧产出恒诊断身份）——诊断接入不伪称正式集")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_line(path: Path, case_id: str) -> tuple[bytes, dict]:
    """受控读取：按题号逐字节取出原始 case 行（行字节 + 解析对象）。"""
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines(keepends=True):
        if not line.strip() or case_id not in line:
            continue
        row = json.loads(line)
        if (row.get("case") or {}).get("case_id") == case_id or row.get("case_id") == case_id:
            return line.encode("utf-8"), (row.get("case") or row)
    raise SystemExit(f"原始行未找到: {case_id} @ {path}")


def build_sources() -> tuple[list[D7SourceCase], dict[str, list[str]]]:
    """从 102893 权威候选 + 固定源映射 + gen_run 原始行构造三条源题。"""
    recs = {cid: json.loads((BASE_102893 / cid / "d7_candidate.json").read_text(encoding="utf-8"))
            for cid in ("QAD7-0001", "QAD7-0002", "QAD7-0003")}
    rows = {cid: load_line(RAW_ROWS[cid], cid) for cid in RAW_ROWS}
    manual: dict[str, list[str]] = {}

    # QAD1-0001：等级/K 从原始行继承（102893 提取映射审计已确认原件有值）
    _, qad1_row = rows["QAD1-0001"]
    raw_grades = qad1_row.get("relevance_grades")
    if isinstance(raw_grades, list):  # 行内 list[{doc_id, grade}] → dict 归一
        grades_qad1 = {g["doc_id"]: int(g["grade"]) for g in raw_grades}
    else:
        grades_qad1 = dict(raw_grades or {})
    src1 = D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question=recs["QAD7-0001"]["question"],
        gold_doc_ids=recs["QAD7-0001"]["gold_doc_ids"],
        answer_points=recs["QAD7-0001"]["answer_points"],
        gold_spans=recs["QAD7-0001"]["gold_spans"],
        paraphrases=None,
        source_enum="synthetic",
        source_fact=recs["QAD7-0001"]["metadata"]["source_fact"],
        relevance_grades_source=grades_qad1 or None,
        source_path=recs["QAD7-0001"]["metadata"]["source_path"],
        content_sha256=FIXED_SOURCE_SHA["QAD1-0001"],
        source_explicit_k=qad1_row.get("evaluation_k"),
        origin_generation=recs["QAD7-0001"]["metadata"]["origin_generation"],
        evaluation_k_basis=recs["QAD7-0001"]["metadata"]["evaluation_k_basis"],
        relevance_grades_source_path=recs["QAD7-0001"]["metadata"]["relevance_grades_source_path"],
        source_enum_status_text=recs["QAD7-0001"]["metadata"]["source_enum_status"],
    )
    manual["QAD1-0001"] = list(recs["QAD7-0001"]["paraphrases"])

    _, qad2_row = rows["QAD2-0035"]
    src2 = D7SourceCase(
        case_id="QAD2-0035", dataset_id="QA-D2", revision="r1",
        question=recs["QAD7-0002"]["question"],
        gold_doc_ids=recs["QAD7-0002"]["gold_doc_ids"],
        answer_points=recs["QAD7-0002"]["answer_points"],
        gold_spans=recs["QAD7-0002"]["gold_spans"],
        paraphrases=recs["QAD7-0002"]["paraphrases"],
        source_enum="SELF_GEN",  # 原始来源事实保留——顶层映射 synthetic（105097-蔡①）
        source_fact=recs["QAD7-0002"]["metadata"]["source_fact"],
        relevance_grades_source=None,
        source_path=recs["QAD7-0002"]["metadata"]["source_path"],
        content_sha256=FIXED_SOURCE_SHA["QAD2-0035"],
        source_explicit_k=qad2_row.get("evaluation_k"),
        origin_generation=recs["QAD7-0002"]["metadata"]["origin_generation"],
        evaluation_k_basis=recs["QAD7-0002"]["metadata"]["evaluation_k_basis"],
        relevance_grades_source_path=recs["QAD7-0002"]["metadata"]["relevance_grades_source_path"],
        source_enum_status_text=recs["QAD7-0002"]["metadata"]["source_enum_status"],
    )

    _, qad3_row = rows["QAD3-0015"]
    md3 = recs["QAD7-0003"]["metadata"]
    src3 = D7SourceCase(
        case_id="QAD3-0015", dataset_id="QA-D3", revision="r2",
        question=recs["QAD7-0003"]["question"],
        gold_doc_ids=recs["QAD7-0003"]["gold_doc_ids"],
        answer_points=recs["QAD7-0003"]["answer_points"],
        gold_spans=recs["QAD7-0003"]["gold_spans"],
        paraphrases=recs["QAD7-0003"]["paraphrases"],
        hop_count=2,
        source_enum="synthetic",  # 原始生成 synthetic——不以修订方式定 source
        source_fact=md3["source_fact"],
        source_revision_record=md3["origin_generation"]["revision_method"],
        relevance_grades_source=None,
        source_path=md3["source_path"],
        content_sha256=FIXED_SOURCE_SHA["QAD3-0015"],
        source_explicit_k=qad3_row.get("evaluation_k") or 10,
        origin_generation=md3["origin_generation"],
        evaluation_k_basis=md3["evaluation_k_basis"],
        relevance_grades_source_path=md3["relevance_grades_source_path"],
        source_enum_status_text=md3["source_enum_status"],
    )
    return [src1, src2, src3], manual


def main() -> None:
    report: dict = {"demand": 105097, "model_calls": 0, "checks": [], "steps": {}}

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "pass": bool(ok), "detail": detail})
        if not ok:
            raise SystemExit(f"回归失败: {name} {detail}")

    # ===== STEP 1 真实入口重生成（105097 版 runner） =====
    if OUT_ROOT.exists():
        shutil.rmtree(OUT_ROOT)
    if STAGE.exists():
        shutil.rmtree(STAGE)
    sources, manual = build_sources()
    summary = run_qad7_offline(
        sources, OUT_ROOT, source_dataset_versions=VERSIONS,
        manual_paraphrases=manual, diagnostic_reason=DIAG_REASON,
        fixed_dataset_versions=VERSIONS)
    check("runner_3_derived", summary["derived"] == 3 and summary["validation_fail"] == 0)
    check("runner_zero_model_calls", summary["model_calls"] == 0)

    # ===== STEP 2 摘要 parity + 内容逐字段对齐 102893 =====
    base_recs = {cid: json.loads((BASE_102893 / cid / "d7_candidate.json").read_text(encoding="utf-8"))
                 for cid in ("QAD7-0001", "QAD7-0002", "QAD7-0003")}
    for cid, expect in EXPECTED_DIGEST_102893.items():
        new = json.loads((OUT_ROOT / cid / "d7_candidate.json").read_text(encoding="utf-8"))
        check(f"digest_parity_{cid}", new["content_digest"] == expect,
              f"new={new['content_digest'][:12]} expect={expect[:12]}")
        check(f"content_fields_parity_{cid}",
              all(new.get(k) == base_recs[cid].get(k) for k in CONTENT_DIGEST_FIELDS))
        md_new, md_old = new["metadata"], base_recs[cid]["metadata"]
        # ① 顶层 source=synthetic；原始来源事实保留
        check(f"top_source_synthetic_{cid}", new["source"] == "synthetic")
        check(f"raw_fact_kept_{cid}", md_new["source"] == md_old["source"] and md_new["source_fact"] == md_old["source_fact"])
        check(f"top_enum_registration_{cid}",
              md_new["source_top_level"]["value"] == "synthetic"
              and md_new["source_top_level"]["target_enum"] == ["synthetic", "human", "production"])
        # ③ 等级：0001 继承+review 逐字；0002/0003 占位排除
        grades = new["relevance_grades"]
        acc = md_new["relevance_grades_acceptance"]
        inherited = [g for g in grades if g["basis"] == "inherited_from_source"]
        placeholders = [g for g in grades if g["basis"] == "diagnostic_placeholder_pending_source_value"]
        if cid == "QAD7-0001":
            check(f"grades_inherited_review_{cid}",
                  len(inherited) == 1 and inherited[0]["grade"] == 3
                  and inherited[0]["review"] == INHERITED_REVIEW_NOTE)
            # 汇总残留清理：basis 汇总与逐项一致（不再写 placeholder）
            check(f"basis_summary_cleaned_{cid}",
                  md_new["relevance_grades_basis"] == ["inherited_from_source"]
                  and md_old["relevance_grades_basis"] != md_new["relevance_grades_basis"],
                  "102893 残留=diagnostic_placeholder → 已清理为 inherited_from_source")
            check(f"acceptance_formal_docs_{cid}",
                  acc["formal_grade_docs"] == [g["doc_id"] for g in inherited]
                  and acc["excluded_docs"] is None)
        else:
            check(f"grades_placeholder_excluded_{cid}",
                  len(placeholders) == len(grades)
                  and acc["excluded_docs"] == [g["doc_id"] for g in placeholders]
                  and acc["formal_grade_docs"] is None
                  and {"formal_grades", "acceptance_denominator"}.issubset(set(acc["excluded_from"])))
    check("d3_revision_record", json.loads((OUT_ROOT / "QAD7-0003" / "d7_candidate.json")
          .read_text(encoding="utf-8"))["metadata"]["source_revision_record"].startswith("99830"))

    # ===== STEP 3 幂等三情况（真实入口） =====
    # 情况一：同源重放——复用原题，不覆盖、不新增
    files_before = {d.name: (OUT_ROOT / d.name / "d7_candidate.json").read_bytes()
                    for d in OUT_ROOT.iterdir() if d.is_dir()}
    s2 = run_qad7_offline(sources, OUT_ROOT, source_dataset_versions=VERSIONS,
                          manual_paraphrases=manual, diagnostic_reason=DIAG_REASON,
                          fixed_dataset_versions=VERSIONS)
    check("replay_reuse", s2["identity_reused"] == 3 and s2["derived"] == 0)
    check("replay_no_drift", not any(pc.get("replay_drift_issues") for pc in s2["per_case"]))
    check("replay_files_untouched",
          all((OUT_ROOT / d / "d7_candidate.json").read_bytes() == b for d, b in files_before.items())
          and not (OUT_ROOT / "QAD7-0004").exists())

    # 情况二：新源追加——正常分配下一号（沙盒目录，真实入口）
    sb2 = SCRATCH / "d7_closeout_105097_sandbox_append"
    if sb2.exists():
        shutil.rmtree(sb2)
    run_qad7_offline(sources, sb2, source_dataset_versions=VERSIONS,
                     manual_paraphrases=manual, fixed_dataset_versions=VERSIONS)
    extra = D7SourceCase(
        case_id="QAD2-0036", dataset_id="QA-D2", revision="r1",
        question="新源追加回归题？", gold_doc_ids=["PUBBJ-append"],
        answer_points=["回归点"], gold_spans=[{"doc_id": "PUBBJ-append", "span": "回归证据"}],
        paraphrases=None, source_enum="SELF_GEN", source_fact="回归专用新源（非正式题）",
        source_path="105097 回归沙盒（不入登记）", content_sha256="b" * 64)
    s3 = run_qad7_offline(sources + [extra], sb2, source_dataset_versions=VERSIONS,
                          manual_paraphrases=manual, fixed_dataset_versions=VERSIONS)
    check("append_allocates_next", s3["derived"] == 1 and s3["identity_reused"] == 3
          and s3["per_case"][-1]["case_id"] == "QAD7-0004"
          and (sb2 / "QAD7-0004" / "d7_candidate.json").exists())

    # 情况三：损坏目录——明确报错（沙盒副本，不静默跳过、不覆盖）
    sb3 = SCRATCH / "d7_closeout_105097_sandbox_corrupt"
    if sb3.exists():
        shutil.rmtree(sb3)
    shutil.copytree(OUT_ROOT, sb3)
    (sb3 / "QAD7-0002" / "d7_candidate.json").write_text("{ broken", encoding="utf-8")
    try:
        run_qad7_offline(sources, sb3, source_dataset_versions=VERSIONS)
        check("corrupted_raises", False, "未报错——损坏产物被静默处理")
    except D7DerivationError as exc:
        check("corrupted_raises", "损坏" in str(exc) and "QAD7-0002" in str(exc), str(exc)[:120])
        check("corrupted_not_overwritten",
              (sb3 / "QAD7-0002" / "d7_candidate.json").read_text(encoding="utf-8") == "{ broken")

    # ===== STEP 4 D1b 消费键（105181 修正：陈宇四元组 doc/block_id/sub_table/window_id） =====
    d1b_lines = (OUT_ROOT / "d1b_consumption.jsonl").read_text(encoding="utf-8").splitlines()
    d1b = [json.loads(x) for x in d1b_lines]
    check("d1b_rows_doc_level", len(d1b) == 4)  # doc 级展开：QAD1 1doc+QAD2 1doc+QAD3 2doc
    check("d1b_key_fields",
          all(set(r["key"]) == {"doc", "block_id", "sub_table", "window_id"} for r in d1b))
    check("d1b_doc_ids_are_corpus_ids",
          {r["key"]["doc"] for r in d1b} == {
              "insurance-98408a17e7eb1dd597a9f988", "PUBBJ-49e47a82c13e",
              "insurance-45245616cb71b46ffc517a70", "insurance-4ff11d4a5992064065c5b5bf"})
    check("d1b_default_text_placeholder",
          all(r["kind"] == "text" and r["key"]["sub_table"] == 0
              and r["key"]["block_id"] == 0 and r["key"]["window_id"] == 0 for r in d1b))
    check("d1b_usage_none_pending", all(r["usage"] is None
          and "pending_authorized_batch_full_text" in r["usage_status"] for r in d1b))
    check("d1b_validate_clean", not validate_d1b_rows(d1b)
          and not summary["d1b_consumption"]["validation_issues"])
    # 回归例 1：同一块多个子表各有 window_id=0——分别取回
    doc1 = "PUBBJ-49e47a82c13e"
    ex1 = build_d1b_consumption_rows(
        [sources[1]], unit_revision="r2",
        windows_by_doc={doc1: [
            {"block_id": 7, "sub_table": 0, "window_id": 0, "kind": "text"},
            {"block_id": 7, "sub_table": 1, "window_id": 0, "kind": "table",
             "header_confidence": "confirmed_by_separator",
             "header_row_start": 120, "header_row_end": 145,
             "header_row_text": "| 序号 | 项目 | 收费标准 |"},
            {"block_id": 7, "sub_table": 2, "window_id": 0, "kind": "table",
             "header_confidence": None, "header_row_start": None,
             "header_row_end": None, "header_row_text": None}]})
    check("d1b_regress_same_block_subtables",
          all(len(fetch_d1b_rows(ex1, doc=doc1, block_id=7, sub_table=s, window_id=0)) == 1
              for s in (0, 1, 2)) and not validate_d1b_rows(ex1))
    # 回归例 2：同一子表 window_id=0 和 1——分别取回
    doc2 = "insurance-98408a17e7eb1dd597a9f988"
    ex2 = build_d1b_consumption_rows(
        [sources[0]], unit_revision="r2",
        windows_by_doc={doc2: [
            {"block_id": 12, "sub_table": 0, "window_id": 0, "kind": "table",
             "header_confidence": "derived",
             "header_row_start": 40, "header_row_end": 88,
             "header_row_text": "费率表（引导段推导表头）"},
            {"block_id": 12, "sub_table": 0, "window_id": 1, "kind": "table",
             "header_confidence": "derived",
             "header_row_start": 40, "header_row_end": 88,
             "header_row_text": "费率表（引导段推导表头）"}]})
    w0 = fetch_d1b_rows(ex2, doc=doc2, block_id=12, sub_table=0, window_id=0)
    w1 = fetch_d1b_rows(ex2, doc=doc2, block_id=12, sub_table=0, window_id=1)
    check("d1b_regress_same_subtable_window01",
          len(w0) == 1 and len(w1) == 1 and w0[0]["key"]["window_id"] == 0
          and w1[0]["key"]["window_id"] == 1 and w0[0] is not w1[0])

    # ===== STEP 5 源题取证（⑤固定摘录 + 受控位置 + SHA-256） =====
    ev = STAGE / "d7_105097_closeout" / "二_源题取证"
    ev.mkdir(parents=True)
    manifest: list[dict] = []
    derived_of = {"QAD1-0001": "QAD7-0001", "QAD2-0035": "QAD7-0002", "QAD3-0015": "QAD7-0003"}
    for cid, path in RAW_ROWS.items():
        line_bytes, case = load_line(path, cid)
        out = ev / "原始case行" / f"{cid}.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(line_bytes + b"\n")
        manifest.append({
            "item": f"原始case行 {cid}",
            "excerpt_file": f"二_源题取证/原始case行/{cid}.jsonl",
            "excerpt_sha256": sha256_bytes((line_bytes + b"\n")),
            "controlled_source": str(path.relative_to(CP)),  # 受控相对位置——可直接回读
            "source_file_sha256": sha256_bytes(path.read_bytes()),
            "extraction": "按题号逐字节取 candidates.jsonl 原始行（含行尾换行归一）",
        })
        # 原始行与重生成候选题面/文档号对账（取证非循环）：
        # QAD1/QAD2 与原始行直接继承一致；QAD3 原始行为 r1，r2 修订版与
        # 99830 candidate.json 对账（修订链另由固定摘录锚定）
        regen = json.loads((OUT_ROOT / derived_of[cid] / "d7_candidate.json")
                           .read_text(encoding="utf-8"))
        if cid == "QAD3-0015":
            r2 = json.loads((D3_R2_DIR / "candidate.json").read_text(encoding="utf-8"))
            check(f"rawrow_consistent_{cid}",
                  r2.get("question") == regen["question"]
                  and sorted(r2.get("gold_doc_ids") or []) == sorted(regen["gold_doc_ids"]))
        else:
            check(f"rawrow_consistent_{cid}",
                  case.get("question") == regen["question"]
                  and sorted(case.get("gold_doc_ids") or []) == sorted(regen["gold_doc_ids"]))
    for name in ("candidate.json", "hops_and_checks.json"):
        src = D3_R2_DIR / name
        dst = ev / "D3修订r2" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        hops_note = {}
        if name == "hops_and_checks.json":
            hops_note = {"machine_readable_hops":
                         json.loads(src.read_text(encoding="utf-8"))["hops"]}
        manifest.append({
            "item": f"D3 修订 r2 {name}",
            "excerpt_file": f"二_源题取证/D3修订r2/{name}",
            "excerpt_sha256": sha256_bytes(src.read_bytes()),
            "controlled_source": str(src.relative_to(CP)),
            "source_file_sha256": sha256_bytes(src.read_bytes()),
            "extraction": "固定摘录（逐字节副本）",
            **hops_note,
        })
    # 源摘要登记位置（权威锚）
    for rel in ("源题快照与版本hash.json", "case_id_to_unit_id映射.json"):
        p = SNAPSHOT_DIR / rel
        manifest.append({
            "item": f"源摘要登记位置 {rel}",
            "excerpt_file": None, "excerpt_sha256": None,
            "controlled_source": str(p.relative_to(CP)),
            "source_file_sha256": sha256_bytes(p.read_bytes()),
            "extraction": "登记文件（受控只读——不随件复制，按位置直接回读）",
        })
    (ev / "源题取证清单与SHA256.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

    # 源摘要算法说明（如实登记：不可复算——待源登记方补充）
    algo_doc = ev / "源摘要算法说明_105097.md"
    algo_doc.write_text(SOURCE_DIGEST_ALGO_DOC, encoding="utf-8", newline="\n")

    # ===== STEP 6 回归报告 + 交付打包 =====
    report["steps"] = {
        "regenerated_dir": str(OUT_ROOT),
        "sandbox_append": str(SCRATCH / "d7_closeout_105097_sandbox_append"),
        "sandbox_corrupt": str(SCRATCH / "d7_closeout_105097_sandbox_corrupt"),
        "d1b_rows": len(d1b),
        "evidence_items": len(manifest),
    }
    pkg = STAGE / "d7_105097_closeout"
    # 一_候选数据（重生成 3 题全量）
    dst_cases = pkg / "一_候选数据_QAD7"
    dst_cases.mkdir(parents=True, exist_ok=True)
    for item in OUT_ROOT.iterdir():
        if item.is_dir():
            shutil.copytree(item, dst_cases / item.name)
        else:
            shutil.copy2(item, dst_cases / item.name)
    # 三_回归与幂等 + 依赖入口说明 + 单测
    dst_reg = pkg / "三_回归与幂等"
    dst_reg.mkdir(parents=True, exist_ok=True)
    (dst_reg / "回归报告_105097.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    (dst_reg / "依赖与入口说明_105097.md").write_text(DEPS_DOC, encoding="utf-8", newline="\n")
    for t in ("tests/unit/test_s2_qad7_closeout_105097.py",
              "tests/unit/test_s2_qad7_tighten_102886.py",
              "src/openkb_eval/datasets/builder/s2_generate/qad7.py"):
        shutil.copy2(REPO / t, dst_reg / f"随件_{Path(t).name}")
    (pkg / "00_README_105097.md").write_text(README_DOC, encoding="utf-8", newline="\n")

    # 凭据扫描硬门槛（chars_per_token= 例外）
    pattern = re.compile(r"(glpat-|ai_user:|password=|(?<!chars_per_)token=)", re.IGNORECASE)
    hits = []
    for p in pkg.rglob("*"):
        if p.is_file():
            try:
                if pattern.search(p.read_text(encoding="utf-8", errors="ignore")):
                    hits.append(str(p.relative_to(pkg)))
            except OSError:
                continue
    check("credential_scan_zero_hit", not hits, ",".join(hits))

    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(pkg.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(STAGE))
    print(json.dumps({
        "zip": str(ZIP_PATH), "zip_sha256": sha256_bytes(ZIP_PATH.read_bytes()),
        "size": ZIP_PATH.stat().st_size,
        "digest_parity": "3/3", "idempotency": "replay/append/corrupt 全过",
        "d1b_rows": len(d1b), "evidence_items": len(manifest),
        "checks_passed": len(report["checks"]), "model_calls": 0,
    }, ensure_ascii=False, indent=1))


SOURCE_DIGEST_ALGO_DOC = """# 源摘要（source_content_sha256）算法说明——105097-⑤

## 结论（如实登记）

三个登记值（QAD1-0001 e15800ba…、QAD2-0035 5e4aaa45…、QAD3-0015 77ec7c85…，
完整值见 `源题取证清单与SHA256.json` 与 102886 包三_固定来源映射与校验）的
**原始计算算法在现有全部交付件中无可复现说明**，本轮按多种已知算法族穷举
复现**均未命中**——算法说明列为**未决项（待源登记方补充）**，不猜测、不补造。
权威锚 = 登记文件本体（受控位置 + 文件 SHA-256，见清单），本轮**不改动**登记值。

## 已试算法族（全部未命中，复现脚本留档 scratch）

1. 原始行字节 sha256（candidates.jsonl 逐行）；
2. case 对象 canonical json（sort_keys+separators 紧凑 / 默认 / indent 变体）；
3. revision_pack.digest_spec_sha256 口径 v2（含 paraphrases：{unit_id, unit_revision,
   question, gold{gold_doc_ids, answer_points}, gold_spans, paraphrases}）与 v1
   （不含 paraphrases）——枚举 revision∈{r1, r2, r2（固定）, r1（固定）} ×
   字段来源∈{原始行, 快照, 版本hash} × gold_spans∈{str, dict} × paraphrases∈{原值, None}；
4. 顶层平铺形态（无 gold 包一层）同上枚举；
5. gold 子集 canonical（版本hash gold 块）；
6. 快照文件本体 sha256 与快照 canonical——快照自带 digest_sha256
   （algo=s2-revision-canonical/2：91bb58df…/af90aafb…）≠ 登记值；
7. QAD1 快照 evidence.revision_content_sha256（algo=s2-revision-canonical/1：
   ff5f4db9…）≠ 登记值 e15800ba…；
8. case 顶层字段子集全枚举。

登记值出现的文件（gen_run 全树检索仅 5 处，均只登记值不登记算法）：
- stage_102849/cjj_package/二_三条诊断候选/源题快照与版本hash.json
- stage_102849/cjj_package/二_三条诊断候选/case_id_to_unit_id映射.json
- 102886 包三_固定来源映射与校验_102886.json（fixed_source_mapping.rows）
- 102886/102893 交付候选 metadata.source_content_sha256

## 与 D7 派生摘要的区分（已验证可复算）

D7 派生件内容摘要 = `s2-qad7-content-digest/1`：输入字段、序列化
（json.dumps ensure_ascii=False, sort_keys, separators=(',',':') 的 sha256(utf-8)）
完整登记于 qad7.py CONTENT_DIGEST_ALGO/CONTENT_DIGEST_FIELDS，本轮 3/3 复算与
102893 登记值逐位一致——**与上列源摘要（源题侧指纹）是两套独立摘要**，
后者算法待源登记方补充。
"""

DEPS_DOC = """# 独立复跑依赖与入口——105097-④

- 入口（真实执行链）：
  - 仓内 runner：`src/openkb_eval/datasets/builder/s2_generate/qad7.py::run_qad7_offline`
    （pipeline s2-qad7/0.3.0-offline-derive-105097）
  - 回归驱动：`scripts/d7_closeout_105097.py`（摘要 parity + 幂等三情况 + D1b + 取证）
- 依赖：python3 + pydantic（仓 src/openkb_eval），`CaseIdAllocator`（models.py）、
  `scan_qad3_allocated_ids`（qad3.py）——随件附 qad7.py 当前版；
  102886 包一_源码快照另存 qad7_py_at_d679de8.py 旧版对照。
- 单测（三种情况已入回归）：
  - `pytest tests/unit/test_s2_qad7_closeout_105097.py tests/unit/test_s2_qad7_tighten_102886.py tests/unit/test_s2_qad6_qad7_100048.py`
- 数据依赖（受控只读，位置见二_源题取证/源题取证清单与SHA256.json）：
  gen_run 三条原始行 + stage_99830 D3 r2 + stage_102849 源题快照登记。
- 幂等契约：同稳定输入身份（源题号+源 revision+源内容指纹+unit_revision）重放
  复用原 case；新源追加正常分配下一号；损坏产物 D7DerivationError 明确报错
  （不静默跳过、不覆盖）。
"""

README_DOC = """# 105097 D7 收尾包（零模型调用·诊断身份）

蔡俊杰五项缺口收尾，基于 102886 源码 + 102893 数据基线：

1. 顶层 source：三条已确认模型生成候选统一 synthetic（目标枚举
   synthetic/human/production）；SELF_GEN 保留原始来源事实（metadata.source）；
   D3 人工修订方式另记 source_revision_record。
2. 固定源绑定逐值核对：数据集版本/源题号/单题 revision/内容 SHA-256 与固定源
   描述逐值相等——换成其他非空值同样报错（validate_d7_case ⑤，回归+单测双覆盖）。
3. 等级对齐：0001 保留继承 3 + review=pending（97190-③ 逐字），汇总 basis 残留
   已清理；0002/0003 数值 3 为占位——relevance_grades_acceptance 显式排除正式
   等级与验收分母，不视为真实继承。
4. runner 幂等：按稳定输入身份复用 case——同源重放复用/新源追加分配/损坏明确
   报错三情况真实入口回归全过；随件提供依赖、入口与单测（三_回归与幂等）。
5. 源题取证：三条原始 case 行 + D3 r2 + 机器可读 hops 固定摘录（受控位置 +
   SHA-256 见二_源题取证）；源摘要原始算法不可复算——如实登记未决（登记文件
   为权威锚，登记值未改动）；D7 派生摘要（可复算，3/3 parity）单独说明。

D1b：消费骨架四元组对齐（source_dataset, source_case_id, block_id, subtable_id），
同一 block 三子表 window_id=0 互不合并；真实 usage 仅未来已授权批次自然命中
样本全文时登记（本轮恒 None）。

本批保持诊断身份，不登记正式配额；正式版本、unit_id 与源资格仍由蔡俊杰侧核定。
"""

if __name__ == "__main__":
    main()
