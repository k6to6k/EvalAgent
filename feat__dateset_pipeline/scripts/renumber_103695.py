"""103695：编号核正（离线）——本批 72 题旧号 0040..0111 → 新号 0122..0193。

规则（103695 授权口径）：
- 历史题号沿用（0001..0121 不动）；本批冲突题保留原始生成记录（runs/ 原样）
- 统一登记根 registry_qad1/unified_registry/：全部权威题号 193 行（历史 121 + 新 72）
  ——今后批次 id_scan_root 唯一入口（含 gen_run 历史号，杜绝再撞号）
- 旧新身份映射 72 条（old/new/task_id/run_id/run_dir 四锚）
- 同步候选/答案/证据/摘要：登记行=原候选全字段 + 新 case_id + identity 元数据
- 三份 S3 包状态登记：待核正（被新包替代——新包由 handover 重打包生成）
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/home/meta/maifast/private_corpora")
CP = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = ROOT / "d1_batch_103493"
UNI = ROOT / "registry_qad1/unified_registry"

def main() -> int:
    UNI.mkdir(parents=True, exist_ok=True)
    # ① 汇总历史权威登记行（gen_run + 受控根 runs/supplement/revision + 98689 zip）
    hist_rows: dict[int, dict] = {}
    import zipfile
    sources = []
    for f in CP.joinpath("gen_run").rglob("candidates.jsonl"):
        sources.append(f)
    for f in ROOT.rglob("candidates.jsonl"):
        if "d1_batch_103493" in str(f):
            continue  # 本批旧号行不进历史面
        sources.append(f)
    for f in sources:
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            c = r.get("case") or r
            m = re.fullmatch(r"QAD1-(\d{4})", str(c.get("case_id") or ""))
            if not m:
                continue
            n = int(m.group(1))
            if n in hist_rows:
                continue  # 同号多批次：首个（旧批）优先——历史题号沿用，登记源保留 source 列表
            row = dict(r)
            row["_registry_source"] = str(f)
            hist_rows[n] = row
    with zipfile.ZipFile(ROOT / "s4-handoff-20261126/original/实际题目交付_李悦审阅_98689.zip") as zf:
        for nme in zf.namelist():
            if nme.endswith("QA-D1_全部题目_最新完整版.jsonl"):
                for line in zf.read(nme).decode("utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        m = re.fullmatch(r"QAD1-(\d{4})", str(r.get("case_id") or ""))
                        if m and int(m.group(1)) not in hist_rows:
                            row = {"case": {"case_id": r["case_id"], "dataset_id": "QA-D1",
                                            "question": r.get("question"),
                                            "paraphrases": r.get("paraphrases") or [],
                                            "gold_doc_ids": r.get("gold_doc_ids"),
                                            "answer_points": r.get("answer_points")}}
                            row["_registry_source"] = "98689zip/权威最新完整版"
                            hist_rows[int(m.group(1))] = row
    hist_nums = sorted(hist_rows)
    assert hist_nums == list(range(1, 122)), f"历史号应连续 1..121，实际 {hist_nums[:3]}..{hist_nums[-3]}（{len(hist_nums)}）"
    print(f"① 历史权威登记行: {len(hist_nums)}（0001..0121，连续无空洞）")

    # ② 本批 72 题按旧号升序 → 新号 0122..0193（保序映射）
    batch_rows = []
    for rd in sorted((BATCH / "runs").glob("run-103493-*")):
        f = rd / "candidates.jsonl"
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                c = r.get("case") or {}
                batch_rows.append((int(re.search(r"(\d{4})", c["case_id"]).group(1)), rd.name, r))
    batch_rows.sort(key=lambda x: x[0])
    assert len(batch_rows) == 72
    assert {b[0] for b in batch_rows} == set(range(40, 112))
    mapping, new_rows = [], []
    for i, (old_n, rd_name, r) in enumerate(batch_rows):
        new_id = f"QAD1-{122 + i:04d}"
        old_id = r["case"]["case_id"]
        nr = json.loads(json.dumps(r, ensure_ascii=False))
        nr["case"]["case_id"] = new_id
        tr = nr.setdefault("trace", {})
        tr["case_id_renumber"] = {
            "renumber_demand": 103695,
            "old_case_id_conflicted": old_id,
            "new_case_id": new_id,
            "reason": "旧号与 gen_run 历史批次（98737-98974 等）实际重叠——历史题号沿用，本批按统一登记根改号",
            "original_run_dir": f"d1_batch_103493/runs/{rd_name}",
            "original_record_preserved": True,
        }
        nr["_registry_source"] = f"d1_batch_103493/runs/{rd_name}/candidates.jsonl"
        new_rows.append(nr)
        mapping.append({"old_case_id": old_id, "new_case_id": new_id,
                        "run_dir": f"d1_batch_103493/runs/{rd_name}",
                        "question_head": str(nr["case"].get("question"))[:50]})
    assert len({m["new_case_id"] for m in mapping}) == 72
    assert not ({int(m["new_case_id"][-4:]) for m in mapping} & set(hist_nums))

    # ③ 统一登记根落盘（193 行：历史 121 + 新 72）
    out_lines = []
    for n in hist_nums:
        out_lines.append(json.dumps(hist_rows[n], ensure_ascii=False))
    for nr in new_rows:
        out_lines.append(json.dumps(nr, ensure_ascii=False))
    (UNI / "candidates.jsonl").write_text("\n".join(out_lines) + "\n", encoding="utf-8", newline="\n")
    (BATCH / "case_id_renumber_map_103695.json").write_text(
        json.dumps({"schema_version": "d1-renumber-map/1", "demand": 103695,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "rule": "历史 0001..0121 沿用；本批 0040..0111（全部与 gen_run 历史批次重叠）保序映射 0122..0193",
                    "count": 72, "mapping": mapping}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    # ④ 旧 S3 包状态：待核正（被替代）
    status = {"schema_version": "d1-s3-package-status/1", "demand": 103695,
              "superseded": [
                  {"zip": "d1_103493_subbatch_1.zip", "sha256": "d633491bee08cc77c540335752866374d948ec8742c199691ebd5bbc6d3cd289", "status": "待核正——题号冲突被新包替代"},
                  {"zip": "d1_103493_subbatch_2.zip", "sha256": "86c065a994143dce31bd849869e7caafc7c7562c58688c0ad28f74711a5d01ec", "status": "待核正——题号冲突被新包替代"},
                  {"zip": "d1_103493_subbatch_3.zip", "sha256": "b618bfada92519b64e9f56532251d3fd321d1f847ed0a8baabcd80d6e31a6320", "status": "待核正——题号冲突被新包替代"}],
              "note": "原始响应与账本保留于 d1_batch_103493/runs 与 quota_ledger（未改动）"}
    (BATCH / "s3_package_status_103695.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"② 新号映射: {mapping[0]['old_case_id']}→{mapping[0]['new_case_id']} ... {mapping[-1]['old_case_id']}→{mapping[-1]['new_case_id']}")
    print(f"③ 统一登记根: {UNI/'candidates.jsonl'}（{len(out_lines)} 行=121 历史+72 新）")
    print("④ 旧 3 包状态: 待核正（被替代）；原始响应/账本保留")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
