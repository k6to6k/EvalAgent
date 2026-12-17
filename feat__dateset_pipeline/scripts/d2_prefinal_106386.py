# -*- coding: utf-8 -*-
"""106386：123 题新批离线预检 + 定版冻结包（零模型调用）。

- 按旧批实际占号重扫双根台账（REPO/data + customer-private/gen_run）：
  106378 批 21 题全部终态（QAD2-0047~0067）→ 已占 46 → 123 批新号自 QAD2-0068 起
- 定版 = d2_freeze_106383.zip 的 tasks/预算逐项全等复验 + id_allocation/run_dir
  按预检结果更新 → d2_freeze_106386.zip（SUMS+解压复验+凭据扫描）
- 实际发送参数 / 独立账本 / 预算回传口径写入 manifest；单题失败处置矩阵沿用
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN = ROOT / "customer-private/gen_run"
SRC_ZIP = ROOT / "d2_freeze_106383.zip"
OUT_ZIP = ROOT / "d2_freeze_106386.zip"
CRED_RE = re.compile(r"glpat-|ai_user:|password=|token=")


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> int:
    from openkb_eval.datasets.builder.s2_generate.qad3 import scan_qad3_allocated_ids

    # —— ① 双根台账重扫（按旧批实际占号）——
    registry: dict[str, set] = {}
    for r in (REPO / "data", GEN):
        for cid, paths in scan_qad3_allocated_ids(Path(r)).items():
            registry.setdefault(cid, set()).update(paths)
    existing_qad2 = sorted(c for c in registry if c.startswith("QAD2-"))
    nums = [int(c.rsplit("-", 1)[1]) for c in existing_qad2]
    peek_next = f"QAD2-{max(nums) + 1:04d}"
    # 期望：0001~0005 + 0027~0067（106378 批 21 题终态）= 46
    expected = sorted([f"QAD2-{i:04d}" for i in range(1, 6)] +
                      [f"QAD2-{i:04d}" for i in range(27, 68)])
    assert existing_qad2 == expected, f"台账意外：{len(existing_qad2)} 条"
    assert peek_next == "QAD2-0068", peek_next
    # 123 批不预分配具体号——按台账自 0068 起；号段 0068..0190 无既有占用
    assert all(f"QAD2-{i:04d}" not in registry for i in range(68, 191)), "号段冲突"
    print(f"① 双根台账：QAD2 已占 {len(existing_qad2)}（0001~0005+0027~0067）| "
          f"123 批新号自 {peek_next} 起 | 号段 0068~0190 无冲突")

    # —— ② 106383 件逐项复验（tasks/预算不变）——
    with zipfile.ZipFile(SRC_ZIP) as zf:
        m383 = json.loads(zf.read("d2_freeze_106383_manifest.json"))
        d383 = json.loads(zf.read("d2_freeze_106383_tasks_detail.json"))
    assert len(m383["tasks"]) == len(d383["tasks"]) == 123
    bf = m383["budget_frozen"]
    assert bf["requests"] == 123 and bf["sum_est"] == 166175 \
        and bf["plan"] == 1182100 and bf["hard_cap"] == 1182101
    # 指纹唯一
    tids = [t["frozen_task_id"] for t in d383["tasks"]]
    assert len(set(tids)) == 123
    print(f"② 106383 件复验：123 任务指纹唯一 | Σest=166,175 | plan=1,182,100 | "
          f"hard_cap=1,182,101——逐项一致")

    # —— ③ 定版 manifest（仅 id_allocation/run_dir/定版信息更新）——
    mani = dict(m383)
    mani["demand"] = 106386
    mani["status"] = ("定版冻结包（106386 预检）——123 任务与预算与 106383 件逐项"
                      "全等；仅题号起点/账本目录按旧批实际占号更新；"
                      "未获单独授权，零请求")
    mani["supersedes"] = {
        "d2_freeze_106383.zip_sha256": sha_b(SRC_ZIP.read_bytes()),
        "delta": "仅 id_allocation（0057→0068，106378 批 21 题终态后重扫）与 "
                 "new_ledger_terms.run_dir；tasks/budget 逐项全等"}
    mani["preflight_106386"] = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "dual_root_rescan": {"qad2_occupied": len(existing_qad2),
                             "occupied_list": existing_qad2,
                             "next_id": peek_next,
                             "range_check": "0068~0190 无既有占用"},
        "prior_batch_final": "batch_exec_d2_106378 21/21 终态（accepted 20 + "
                             "QAD2-0056 离线回收 1；usage 24,866；账本用尽）"}
    mani["new_ledger_terms"] = dict(m383["new_ledger_terms"])
    mani["new_ledger_terms"]["run_dir"] = "customer-private/gen_run/batch_exec_d2_106386（新批独立目录）"
    mani["new_ledger_terms"]["id_allocation"] = (
        f"双根扫描（QAD2 已占 {len(existing_qad2)}：0001~0005+0027~0067）"
        f"→ 新号自 {peek_next} 起（106386 预检重扫）")
    mani["actual_send_params"] = {
        "entry": "scripts/batch_exec_d2_106378.py 同款入口机制的 123 题批入口"
                 "（授权时按定版冻结件生成；est 升序/首题 gate/每 10 项 checkpoint/"
                 "每题一次零补试/身份守卫/frozen_task_id 白名单/暂停保全）",
        "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
        "reasoning_effort": "low", "max_tokens": 8192, "sdk_retries": 0,
        "chars_per_token": 1.633, "margin_ratio": 0.05}

    members = {
        "d2_freeze_106386_manifest.json": json.dumps(mani, ensure_ascii=False, indent=1),
        "d2_freeze_106386_tasks_detail.json": json.dumps(d383, ensure_ascii=False, indent=1)}
    OUT_ZIP.write_bytes(b"")
    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)

    # —— ④ 解压复验 + 全等断言 + 凭据扫描 ——
    work = Path(tempfile.mkdtemp(prefix="d2fin_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(OUT_ZIP) as zf:
        zf.extractall(work)
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b((work / n).read_bytes()) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d2_freeze_106386_manifest.json"))
        d2 = json.loads(zf.read("d2_freeze_106386_tasks_detail.json"))
        assert m2["tasks"] == m383["tasks"] and d2 == d383  # 与 383 件逐项全等
        assert m2["preflight_106386"]["dual_root_rescan"]["next_id"] == "QAD2-0068"
        assert m2["budget_frozen"]["plan"] == 1182100
    hits = []
    for f in work.rglob("*"):
        if f.is_file():
            t = f.read_text(encoding="utf-8", errors="ignore")
            for m in CRED_RE.finditer(t):
                ctx = t[max(0, m.start() - 20):m.end() + 20]
                if "chars_per_token=" not in ctx:
                    hits.append((f.name, ctx[:40]))
    assert not hits, hits
    shutil.rmtree(work, ignore_errors=True)
    print(f"③ 定版包：{OUT_ZIP.name} sha256={sha_b(OUT_ZIP.read_bytes())}")
    print("④ 验包：SUMS 逐成员复算+解压复验+tasks/budget 与 106383 件逐项全等"
          "+号段无冲突断言+凭据扫描零命中")
    return 0


if __name__ == "__main__":
    sys.exit(main())
