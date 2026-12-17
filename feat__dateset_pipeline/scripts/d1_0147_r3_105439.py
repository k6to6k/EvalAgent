# -*- coding: utf-8 -*-
"""105439 任务 1：QAD1-0147 按 S3 最小修订方案升 r3（零模型调用）。

S3 意见（QA-D1_103909_12题r2定向复核_20261203，REVISION_REQUIRED）：
  verification_facts 中「两者给付触发条件不同」整条为题外要点（题面只问
  理赔后重新投保规则），且其中二次重疾触发条件未由 gold_spans 支撑。

最小修订（优先方案）：
  1) 删除 fact[2]「两者给付触发条件不同…」整条；
  2) 同步删除仅为该条作证的 gold_span[8]（2.3（5）给付触发条款——保留的
     四条 facts 无「180 天」依赖，span[9] 4.2 表两行继续支撑 fact[0][1]）；
  3) 派生字段核对：fact_bindings（facts:all → 同一证据文件）不变；
     paraphrases/question 不变（题面继续只问重新投保规则）；
  4) 核验分母：verification_facts 5→4、gold_spans 10→9（diff 显式登记）；
  5) revision 升 r3（base r2，demand 105439），重算 canonical 摘要
     （r2 同算法：sha256(canonical_json(sort_keys+紧凑分隔))，已对 r2
     digest ec14cdae… 复算验证闭环），保留 r2 与 r2→r3 diff；
  6) 其他 11 题不动；0165 保留 r1 丢失「月交」审计记录；0173/0185/0189
     维持原待核状态。

产出：d1_0147_r3_105439.zip（单题差异件给 S3）
  - r3_units/QAD1-0147.json（r3 全量单元）
  - diff_r2_r3.json（字段级差异）
  - SHA256SUMS.txt + README.md
"""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

HOME = Path.home()
R2_UNIT = (HOME / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime"
           / "scratch/d1_105439/d1r2/r2_units/QAD1-0147.json")
SRC_ZIP = HOME / "maifast/files/projects/PRJ-20261015104315/d1_103909_revision_and_validation.zip"
OUT_ZIP = HOME / "maifast/files/projects/PRJ-20261015104315/d1_0147_r3_105439.zip"

DIGEST_FIELDS = ("question", "paraphrases", "verification_facts", "gold_spans", "gold_doc_ids")
R2_DIGEST = "ec14cdae3f724ea4c9eea958fbc51d32bceb070b9c5b7f683c376f38ef81b46a"
REMOVED_FACT_IDX = 2      # 「两者给付触发条件不同…」
REMOVED_SPAN_IDX = 8      # 2.3（5）给付触发条款（仅支撑被删 fact）


def canonical_digest(unit: dict) -> str:
    spec = {k: unit[k] for k in DIGEST_FIELDS}
    payload = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def main() -> None:
    r2 = json.loads(R2_UNIT.read_text(encoding="utf-8"))
    # 算法闭环：先复算 r2 digest 必须与原记录一致
    assert canonical_digest(r2) == R2_DIGEST, "canonical 算法与 r2 不一致，禁止继续"
    assert r2["verification_facts"][REMOVED_FACT_IDX].startswith("两者给付触发条件不同"), \
        "fact[2] 非目标题外要点——数据与 S3 意见不匹配"
    assert "满 180 天" in r2["gold_spans"][REMOVED_SPAN_IDX]["span"], \
        "span[8] 非触发条件条款——绑定核对失败"
    kept_facts_txt = json.dumps([f for i, f in enumerate(r2["verification_facts"])
                                 if i != REMOVED_FACT_IDX], ensure_ascii=False)
    assert "180" not in kept_facts_txt, "保留 facts 仍含触发条件依赖——span 删除不安全"

    r3 = {
        "schema_version": "qad1-r3-revision/1",
        "case_id": r2["case_id"],
        "revision": {
            "rev": "r3", "base": "r2", "demand": 105439,
            "s3_finding": {
                "source": "QA-D1_103909_12题r2定向复核_20261203（附件 12518）",
                "result": "REVISION_REQUIRED",
                "finding": "verification_fact[2]（两者给付触发条件）超题面范围，"
                           "且二次重疾触发条件未由 gold_spans 支撑——按最小修订方案删除",
            },
            "approach": "S3 优先方案（删除题外 fact+重算 canonical）；未采用备选扩题面方案",
        },
        "question": r2["question"],                      # 题面不动：只问重新投保规则
        "paraphrases": r2["paraphrases"],
        "gold_doc_ids": r2["gold_doc_ids"],
        "gold_spans": [g for i, g in enumerate(r2["gold_spans"]) if i != REMOVED_SPAN_IDX],
        "verification_facts": [f for i, f in enumerate(r2["verification_facts"])
                               if i != REMOVED_FACT_IDX],
        "diff": {
            "question": "kept", "paraphrases": "kept",
            "facts": f"removed[{REMOVED_FACT_IDX}] 两者给付触发条件不同（题外要点，S3 105439）",
            "gold_spans": f"removed[{REMOVED_SPAN_IDX}] 2.3（5）给付触发条款（仅为被删 fact 作证；"
                          "span[9] 4.2 表两行继续支撑二次重疾/二次恶性肿瘤重新投保 facts）",
            "fact_bindings": "kept（facts:all 绑定同一证据文件，raw_sha256 不变）",
            "denominators": {"verification_facts": "5 → 4", "gold_spans": "10 → 9"},
            "note": "题面继续只问四类理赔后重新投保规则；保留证据均与题面相关。"
                    "零模型调用；其他 11 题未改动。",
        },
        "fact_bindings": r2["fact_bindings"],
        "original_evidence": r2["original_evidence"],
        "notes": "105439：按 S3 最小修订删除题外 fact 及其专属 span；r2 原样保留于"
                 " d1_103909_revision_and_validation.zip。",
        "unresolved_ref": None,
        "model_calls": 0,
        "recompute_digest": {
            "algorithm": r2["recompute_digest"]["algorithm"],
            "digest": canonical_digest({**r2, "verification_facts": None}),  # 占位，下一行覆盖
            "r2_digest": R2_DIGEST,
            "denominators": {"verification_facts": 4, "gold_spans": 9},
        },
    }
    # 重算 r3 digest（真值——直接用 r3 的最终字段）
    r3["recompute_digest"]["digest"] = canonical_digest(r3)

    # 差异件
    diff_doc = {
        "case_id": "QAD1-0147", "base": "r2", "rev": "r3", "demand": 105439,
        "removed": {
            "verification_fact[2]": r2["verification_facts"][REMOVED_FACT_IDX],
            "gold_span[8]": r2["gold_spans"][REMOVED_SPAN_IDX],
        },
        "kept": {"question": r2["question"],
                 "verification_facts": r3["verification_facts"],
                 "gold_spans": len(r3["gold_spans"])},
        "digests": {"r2": R2_DIGEST, "r3": r3["recompute_digest"]["digest"],
                    "algorithm": r2["recompute_digest"]["algorithm"]},
        "others_untouched": "其余 11 题不改；0165 保留 r1 丢失『月交』审计记录；"
                            "0173/0185/0189 维持原待核状态",
        "model_calls": 0,
    }
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("r3_units/QAD1-0147.json",
                    json.dumps(r3, ensure_ascii=False, indent=1))
        zf.writestr("diff_r2_r3.json", json.dumps(diff_doc, ensure_ascii=False, indent=1))
        zf.writestr("README.md",
                    "# QAD1-0147 r3 单题差异件（105439）\n\n"
                    "按 S3 最小修订方案（12题r2定向复核_20261203 第四节）：删除题外 fact\n"
                    "「两者给付触发条件不同」及其专属证据 span（2.3（5）触发条款）；题面与\n"
                    "四类重新投保规则及证据保留；核验分母 facts 5→4、spans 10→9；\n"
                    "canonical 摘要按 r2 同算法重算（r2 digest 已复算验证闭环）。\n"
                    "零模型调用；r2 原样保留；其他 11 题未改动。\n")
        members = ["r3_units/QAD1-0147.json", "diff_r2_r3.json", "README.md"]
        sums = "".join(f"{hashlib.sha256(zf.read(n)).hexdigest()}  {n}\n" for n in members)
        zf.writestr("SHA256SUMS.txt", sums)

    # 复算校验（读回）
    with zipfile.ZipFile(OUT_ZIP) as zf:
        back = json.loads(zf.read("r3_units/QAD1-0147.json"))
        assert canonical_digest(back) == back["recompute_digest"]["digest"], "r3 digest 读回复算不一致"
        assert len(back["verification_facts"]) == 4 and len(back["gold_spans"]) == 9
    print(f"QAD1-0147 r3 完成: {OUT_ZIP.name}")
    print(f"  facts 5→4 | spans 10→9 | digest {R2_DIGEST[:16]}… → {r3['recompute_digest']['digest'][:16]}…")
    print(f"  zip sha256={hashlib.sha256(OUT_ZIP.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
