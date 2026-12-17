# -*- coding: utf-8 -*-
"""110089：D5 三题内容缺口离线核验 + 最小修订（零模型调用）。

口径（与 S3 归因同构）：要点对证据快照的二字组覆盖率 <60% 视为缺口疑似；
逐要点定位缺口内容在快照/现行版全文中是否存在：
- 存在 → 最小修订（要点改写为证据锚定表述）；
- 不存在 → 登记数据缺口（要点删除或标注），不改证据。
旧版保留；修订件写 customer-private/revision_d5_r2_110089/。
0038 属 103999 批：逐题回执（19 需改清单）缺件，无法对撞去重——其修订
标注「待回执补件后对照」。
"""
from __future__ import annotations

import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import importlib.util as iu

spec = iu.spec_from_file_location("d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m = iu.module_from_spec(spec)
sys.modules.setdefault("d3_specs_109168", m)
spec.loader.exec_module(m)
docs = m.load_corpus()

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
OUT = C / "customer-private/revision_d5_r2_110089"
TARGETS = (("QAD5-0038", "d5_103999_s3_submission.zip"),
           ("QAD5-0191", "d5_s3_submission_109168.zip"),
           ("QAD5-0234", "d5_s3_submission_109168.zip"))


def bigrams(t: str) -> set[str]:
    t = re.sub(r"[\s　]", "", t)
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else {t}


def coverage(fact: str, evidence: str) -> float:
    bg, be = bigrams(fact), bigrams(evidence)
    return len(bg & be) / len(bg) if bg else 1.0


def case_of(zf, cid):
    for n in zf.namelist():
        if n.endswith("candidates.jsonl"):
            for line in zf.read(n).decode("utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    if r["case"]["case_id"] == cid:
                        return r["case"], zf.read(
                            f"context_snapshots/{cid}.snapshot.txt").decode("utf-8")
    raise KeyError(cid)


def norm(t: str) -> str:
    return re.sub(r"[\s　]+", "", t)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report = []
    for cid, zn in TARGETS:
        with zipfile.ZipFile(C / zn) as zf:
            case, snap = case_of(zf, cid)
        doc = (case.get("gold_doc_ids") or [""])[0]
        full = docs.get(doc, "")
        fulln = norm(full)
        rows = []
        for f in case.get("key_facts") or []:
            cov = coverage(f, snap)
            if cov >= 0.6:
                rows.append({"fact": f, "cover": round(cov, 3),
                             "verdict": "supported"})
                continue
            # 缺口疑似：以快照为证据权威，按关键词提取实句锚定
            kws = {
                "QAD5-0038": {
                    "文件制定依据与目标": ["四个稳"],
                    "三类乡村振兴项目的支持额度对比": ["乡村振兴", "额度"],
                },
                "QAD5-0191": {"制定方案的目的": ["目的", "为深入", "旨在"]},
                "QAD5-0234": {"与条件中梯度培育内容形成对比": ["重点任务", "梯度培育"]},
            }
            words = next((v for k, v in kws.get(cid, {}).items() if k in f), [])
            sents = [x.strip() for x in re.split(r"(?<=[。；])", snap)
                     if len(x.strip()) >= 12]
            hit = next((x for x in sents if all(w in x for w in words)), "")
            if hit:
                rows.append({"fact": f, "cover": round(cov, 3),
                             "verdict": "revised",
                             "revised_fact": hit[:90],
                             "anchor": "snapshot"})
            else:
                rows.append({"fact": f, "cover": round(cov, 3),
                             "verdict": "data_gap",
                             "action": "要点删除并登记（快照无关键词实句——"
                                       "证据不存在该内容）"})
        report.append({"case_id": cid, "doc": doc, "facts": rows,
                       "summary": {
                           "supported": sum(1 for r in rows if r["verdict"] == "supported"),
                           "revised": sum(1 for r in rows if r["verdict"] == "revised"),
                           "data_gap": sum(1 for r in rows if r["verdict"] == "data_gap")}})
    (OUT / "gapfix_3cases_110089.json").write_text(
        json.dumps({"schema_version": "d5-gapfix/1", "demand": 110089,
                    "model_calls": 0, "dedup_note": "0038 属 103999 批，19 题"
                    "逐题回执（S3_D5_103999复核回执_20261209.zip）盘面与附件"
                    "均缺件——无法对撞去重；其修订待回执补件后对照。0191/0234 "
                    "属 109168 批（不在 19 清单范围）", "cases": report},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    for r in report:
        print(f"== {r['case_id']}：{r['summary']}")
        for row in r["facts"]:
            if row["verdict"] != "supported":
                print(f"   [{row['verdict']} cov={row['cover']}] {row['fact'][:56]}")
                if row["verdict"] == "revised":
                    print(f"      → {row['revised_fact']}")
    print("输出:", OUT / "gapfix_3cases_110089.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
