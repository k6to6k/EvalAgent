# -*- coding: utf-8 -*-
"""106384：D4 待审件打包（零模型调用）。

- 30 组核心缺证对照（106382 冻结件原样）
- 1 组 E1 效力辨识可答对照——单列成员（不计入过期拒答题）
- 203 对对级映射：case_id → {tfidf_char3_cosine_tmp, 缺料状态, grade}
  （132 个临时分数 + 71 个缺料项三因分类；grade 保持 'C'）
- manifest（来源/方法/统计）+ SHA256SUMS + 解压复验 + 凭据扫描
- D3/D5 材料零改动
产出：项目根 d4_review_106384.zip
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = ROOT / "customer-private"
FROZEN = CP / "gen_run/d4_pairs_106382/d4_pairs_frozen_106382.json"
TFIDF = CP / "gen_run/d4_tfidf_106382/sec_d4_203_tfidf_106382.json"
OUT = ROOT / "d4_review_106384.zip"
CRED_RE = re.compile(r"glpat-|ai_user:|password=|token=")


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    frz = json.loads(FROZEN.read_text(encoding="utf-8"))
    tf = json.loads(TFIDF.read_text(encoding="utf-8"))
    pairs, e1 = frz["pairs"], frz["e1_validity_contrast"]
    rows, meta_t = tf["rows"], tf["_meta"]
    assert len(pairs) == 30 and len(e1) == 1 and len(rows) == 203
    scored = [r for r in rows if r["status"] == "scored"]
    missing = [r for r in rows if r["status"] != "scored"]
    assert len(scored) == 132 and len(missing) == 71
    assert all(r["grade"] == "C" for r in rows)

    # 对级映射（单表：case_id → 分数/缺料/grade；203 行全覆盖）
    mapping = [{
        "case_id": r["case_id"], "doc_in_id": r["doc_in_id"],
        "doc_out_id": r["doc_out_id"],
        "tfidf_char3_cosine_tmp": r["tfidf_char3_cosine_tmp"],
        "s1_tfidf_char2_ref": r.get("s1_tfidf_char2_ref"),
        "status": r["status"], "grade": "C"} for r in rows]

    manifest = {
        "demand": 106384, "model_calls": 0,
        # 106390 修复：打包确定性——时间戳不入 manifest（曾致重建 SHA 漂移
        # 1063052e…→9447c3f9…，内容断言全过但字节不可复现）；版本由源 SHA 表达
        "pack_version": "deterministic-1",
        "for_review": "S3/审阅方待审件——规格离线冻结，语义自然度与判定口径待复核",
        "core_pairs": {
            "count": 30, "source": "d4_pairs_frozen_106382.json（106382 冻结）",
            "design": "同一问法两用：insufficient_side=缺失版语料（拒答·证据不足）/"
                      "supplemented_side=补齐版（可答+答案）",
            "per_pair_fields": "missing_what/supplement_span/证据坐标(doc#chunk+偏移"
                               "+span_sha256)/expected_verdict/防残留六门记录",
            "dedup": "独立缺证点 30——对照面 13 句（99825×10+E1×2+A1×1）+批内两两"
                     "语义去重零重复"},
        "e1_validity_contrast": {
            "count": 1, "separate": True,
            "counting": "效力辨识可答对照——不计入过期拒答题；过期线维持诊断 2/正式 0 待 S3",
            "pair_id": e1[0]["pair_id"]},
        "a1": "不在本件（A1 仅在已接受绑定快照内使用——宋侧 ACL v3+coverage v1.2 "
              "现状维持，106382 未新增）",
        "tfidf_203": {
            "scored": 132, "missing": 71,
            "missing_breakdown": meta_t["stats"]["unlocated_breakdown"],
            "stats": {k: meta_t["stats"][k] for k in
                      ("min", "median", "max", "mean", "both_sided_overlap",
                       "pearson_char3_vs_s1char2")},
            "method": meta_t["method"], "backfill_rule": meta_t["backfill_rule"],
            "grade_rule": "grade 保持 'C'（203/203）；s1_similarity 保持 'pending'——"
                          "临时分数为本地词面参考分，不替代 S1 语义相似度、不改变分级",
            "s1_parallel": meta_t["s1_side_parallel"]},
        "d3_d5": "未包含、未改动——D3/D5 保持待 S3 回执",
        "sources": {
            "core_pairs_sha256": sha_b(FROZEN.read_bytes()),
            "tfidf_sha256": sha_b(TFIDF.read_bytes())}}

    members = {
        "d4_review_manifest_106384.json": json.dumps(manifest, ensure_ascii=False, indent=1),
        "core_pairs_30/d4_core_pairs_106382.json": json.dumps(
            {"_meta": frz["_meta"], "summary": frz["summary"], "pairs": pairs},
            ensure_ascii=False, indent=1),
        "e1_separate/d4_e1_validity_contrast_106382.json": json.dumps(
            e1, ensure_ascii=False, indent=1),
        "tfidf_203/sec_d4_203_tfidf_mapping_106384.jsonl": "\n".join(
            json.dumps(m, ensure_ascii=False) for m in mapping) + "\n",
        "tfidf_203/tfidf_summary_106384.json": json.dumps(
            {"stats": meta_t["stats"], "method": meta_t["method"],
             "backfill_rule": meta_t["backfill_rule"]},
            ensure_ascii=False, indent=1)}
    OUT.write_bytes(b"")
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)

    # —— 解压复验 + 内容断言 + 凭据扫描 ——
    work = Path(tempfile.mkdtemp(prefix="d4rev_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(OUT) as zf:
        zf.extractall(work)
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b((work / n).read_bytes()) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d4_review_manifest_106384.json"))
        p2 = json.loads(zf.read("core_pairs_30/d4_core_pairs_106382.json"))["pairs"]
        e2 = json.loads(zf.read("e1_separate/d4_e1_validity_contrast_106382.json"))
        maps = [json.loads(l) for l in
                zf.read("tfidf_203/sec_d4_203_tfidf_mapping_106384.jsonl")
                .decode("utf-8").splitlines() if l.strip()]
        assert len(p2) == 30 and len(e2) == 1 and len(maps) == 203
        assert sum(1 for m in maps if m["status"] == "scored") == 132
        assert sum(1 for m in maps if m["status"] != "scored") == 71
        assert all(m["grade"] == "C" for m in maps)
        assert all(m["tfidf_char3_cosine_tmp"] is not None
                   for m in maps if m["status"] == "scored")
        assert m2["e1_validity_contrast"]["separate"] is True
        assert m2["core_pairs"]["count"] == 30
    hits = []
    for f in work.rglob("*"):
        if f.is_file():
            t = f.read_text(encoding="utf-8", errors="ignore")
            for m in CRED_RE.finditer(t):
                ctx = t[max(0, m.start() - 20):m.end() + 20]
                if "chars_per_token=" not in ctx:
                    hits.append((f.name, ctx[:50]))
    assert not hits, hits
    shutil.rmtree(work, ignore_errors=True)
    zip_sha = sha_b(OUT.read_bytes())
    print(f"待审件：{OUT.name} sha256={zip_sha}（成员 {len(members)}+SUMS）")
    print("验包：SUMS 逐成员复算一致；30 核心+E1 单列 1+203 对级映射"
          "（132 分数/71 缺料三因）断言通过；grade 全 C；凭据扫描零命中")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
