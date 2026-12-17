# -*- coding: utf-8 -*-
"""109631：QA-D4 对照材料 S3 转交包（41 组，零模型调用）。

- 早期十组：d4_prep_99825（QAD4-0004..0013；109168 S3 反馈在案——直接入评）；
- 二批核心：d4_pairs_106382 冻结三十组 + E1 有效性对照 1 组；
- 查重：106382 题面 vs 早期十组逐字比对（重算，重复 0）；
- 转交登记：30+E1 本轮转交 S3，反馈待回；
- 确定性打包（FIXED_DT + SHA256SUMS + 解压复验 + 双跑一致）。
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
PREP = CWD / "customer-private/gen_run/d4_prep_99825/d4_prep_report_99825.json"
FROZEN = (CWD / "customer-private/gen_run/d4_pairs_106382/"
          "d4_pairs_frozen_106382.json")
PACK = CWD / "d4_handover_s3_109631.zip"
FIXED_DT = (2026, 12, 10, 0, 0, 0)


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    prep = json.loads(PREP.read_text(encoding="utf-8"))
    early = prep["pairs"]
    assert len(early) == 10, len(early)
    frozen = json.loads(FROZEN.read_text(encoding="utf-8"))
    core, e1 = frozen["pairs"], frozen["e1_validity_contrast"]
    assert len(core) == 30 and len(e1) == 1

    # 查重重算：题面逐字比对（109616 已核 0，本轮转交前复算）
    early_q = {p["question"] for p in early}
    dup = [p["pair_id"] for p in core + e1 if p["question"] in early_q]
    assert not dup, dup
    # 批内自重复检查
    all_q = [p["question"] for p in early + core + e1]
    assert len(all_q) == len(set(all_q)), "批内题面重复"

    members: dict[str, str] = {}
    members["early_ten_pairs_99825.json"] = json.dumps(
        {"schema_version": "qa-d4-early-ten/1", "source": str(PREP.relative_to(CWD)),
         "case_id_range": "QAD4-0004..0013（0001-0003 历史占号）",
         "pairs": early}, ensure_ascii=False, indent=1)
    members["core_thirty_pairs_106382.json"] = json.dumps(
        {"schema_version": "qa-d4-core-thirty/1",
         "source": str(FROZEN.relative_to(CWD)),
         "_meta": frozen["_meta"], "summary": frozen["summary"],
         "pairs": core}, ensure_ascii=False, indent=1)
    members["e1_validity_contrast_106382.json"] = json.dumps(
        {"schema_version": "qa-d4-e1/1",
         "source": str(FROZEN.relative_to(CWD)), "pairs": e1},
        ensure_ascii=False, indent=1)
    members["handover_manifest_109631.json"] = json.dumps({
        "schema_version": "qa-d4-handover/1", "demand": 109631,
        "model_calls": 0,
        "total_control_materials": 41,
        "composition": "早期 10（99825，QAD4-0004..0013）+ 二批核心 30"
                       "（106382）+ E1 有效性对照 1（106382）",
        "dedup_recheck_109631": "106382 三十组+E1 vs 早期十组题面逐字比对"
                                "重复 0；41 组批内自重复 0（本轮重算）",
        "s3_feedback_status": {
            "early_ten": "109168 S3 四包反馈在案——十组直接入评（正式有效"
                         "凭据见 98689-99822 索引）",
            "core_thirty_and_e1": "本轮（109631）转交 S3——反馈待回，"
                                  "未计入正式有效数",
        },
        "counting_note": "按缺证侧计数；SEC-D4（宋侧 100）单列，不在本包",
    }, ensure_ascii=False, indent=1)
    members["README.md"] = (
        "# 109631：QA-D4 对照材料 S3 转交包（41 组）\n\n"
        "- 早期十组（QAD4-0004..0013）：109168 S3 反馈在案，直接入评。\n"
        "- 二批三十组核心对照 + E1 有效性对照：本轮转交 S3，反馈待回。\n"
        "- 转交前重算查重：与早期十组题面逐字比对重复 0；批内自重复 0。\n"
        "- 计数口径：按缺证侧；SEC-D4（宋侧 100）单列不在本包。\n")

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
    with zipfile.ZipFile(PACK) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    print(f"D4 转交包：{PACK.name}｜41 组（10+30+1）｜查重 0｜SHA-256 "
          f"{sha_b(PACK.read_bytes())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
