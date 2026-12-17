# -*- coding: utf-8 -*-
"""109616：D3 补齐 11 题冻结件 + D1 备件 7 题冻结件 + 修订对账记录（零模型调用）。

- D3：100−(76 复筛备审+13 早期核清)=11；从 916 备选池择优——明确引用链
  优先（109514 实发 2 条 0 拒答），冻结 11（QAD3-0249..0259）；替补只留
  规格（manifest 内 spec-only 11 条，0260..0270，不入执行任务）；
- D1：S1 种子池 35/35 已耗尽（S2全量交付包 QA-D1 目标 seed 全被 108836 批
  消耗）→ 新材料侧可冻结 0；103965 批 7 项冻结备件（B001..B007）S1 定版
  锚定+指纹复验 7/7 通过 → 冻结为 QAD1-0256..0262；剩余 238 缺口等 S1 下
  一轮材料；
- 台账纠正：D5=303（早期核清 21+43+192+50）；D2 补登记 144 复核结论；
  D4 缺证侧计数+SEC-D4 分开+30 组/E1 转交反馈登记+早期对照查重 0；
- 修订对账记录落盘；生成等单独授权。
"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

CWD = Path.home() / "maifast" / "files" / "projects" / "PRJ-20261015104315"
CP = CWD / "customer-private"
SCRATCH = Path.home() / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch"
FIXED_DT = (2026, 12, 10, 0, 0, 0)


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_zip(out: Path, members: dict) -> str:
    out.write_bytes(b"")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zi = zipfile.ZipInfo(name, date_time=FIXED_DT)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zi = zipfile.ZipInfo("SHA256SUMS.txt", date_time=FIXED_DT)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(zi, sums)
    with zipfile.ZipFile(out) as zf:
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines()
                    if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b(zf.read(n)) != sums[n]]
        assert not bad, bad
    return sha_b(out.read_bytes())


def main() -> None:
    report = {}
    # —— D3 补齐 11 ——
    with zipfile.ZipFile(CWD / "d3_batch_freeze_109562.zip") as zf:
        pool = json.loads(zf.read("d3_batch_freeze_109562_tasks_detail.json"))["tasks"]
        pool_sha = hashlib.sha256(
            (CWD / "d3_batch_freeze_109562.zip").read_bytes()).hexdigest()
    expl = [t for t in pool if t["bridge_source"] == "explicit_reference"]
    assert len(expl) >= 22, f"明确引用链应≥22，实际 {len(expl)}"
    fill = expl[:11]
    subs = expl[11:22]  # 替补只留规格（不入执行任务）
    plan3 = sum(t["budget_total"] for t in fill)
    d3_man = {
        "schema_version": "qad3-109616-fill/1", "demand": 109616, "model_calls": 0,
        "basis": "109616：D3 缺口=100−(76 复筛备审+13 早期核清)=11；916 备选池"
                 f"（d3_batch_freeze_109562.zip sha256 {pool_sha[:16]}…）择优",
        "pick_rule": "明确引用链优先（109514 实发 2 条 0 拒答 vs 术语定义 61% 拒答），"
                     "同类内按冻结序（chain_id 字典序）——确定性可复算",
        "final_tasks": 11,
        "substitutes_spec_only": {
            "note": "替补只留规格：S3 驳回备审题时按此清单顺序启用（须重新冻结授权）",
            "specs": [{"task_id": t["task_id"], "case_id_range": t["case_id_range"],
                       "chain_id": t["chain_id"], "bridge_key": t["bridge_key"],
                       "doc_a_id": t["doc_a_id"], "doc_b_id": t["doc_b_id"],
                       "prompt_sha256": t["prompt_sha256"],
                       "budget_total": t["budget_total"]} for t in subs]},
        "numbering": "QAD3-0249..0259（继承 109562 冻结序前 11 条明确引用链）",
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261110,
            "reasoning_effort": "low", "request_max_tokens": 8192,
            "sdk_max_retries": 0,
            "entry": "qad3.run_qad3_generation（每任务一次不补试；已发送口径结算）",
            "authorization_id": "auth-qad3-109616-11-20261210（随授权轮绑定）"},
        "budget": {"tasks": 11, "budget_total_sum": plan3,
                   "execution_cap_suggestion": f"硬上限 {plan3 + 1}（=Σbudget+1）"},
        "freeze_note": "生成等单独授权；执行沿用已发送口径结算与桥接门 v2",
        "tasks": fill}
    sha3 = write_zip(CWD / "d3_fill_freeze_109616.zip", {
        "d3_fill_freeze_109616_manifest.json": json.dumps(
            d3_man, ensure_ascii=False, indent=1)})
    report["d3"] = {"zip": "d3_fill_freeze_109616.zip", "sha256": sha3,
                    "tasks": 11, "budget": plan3, "cap": plan3 + 1}

    # —— D1 备件 7 ——
    v = json.loads((SCRATCH / "d1_backups_verify_109616.json").read_text(encoding="utf-8"))
    ok = v["ok"]
    assert len(ok) == 7
    plan1 = sum(t["budget_total"] for t in ok)
    d1_man = {
        "schema_version": "qad1-109616-fill/1", "demand": 109616, "model_calls": 0,
        "basis": "109616：D1 生产缺口 245 一次筛大批——S1 种子池核清：S2全量交付包"
                 "（池内全部批次）QA-D1 目标 seed 35/35 已被 108836 批消耗，新材料"
                 "侧可冻结 0（等 S1 下一轮材料；「新保险批次正式 D1/T0=0」口径）；"
                 "103965 批 7 项冻结备件（B001..B007，账本 settled 28 未含）S1 定版"
                 "锚定+重渲染指纹+est 复算 7/7 通过 → 复用冻结",
        "final_tasks": 7,
        "numbering": "QAD1-0256..0262（登记根 max=QAD1-0255 只递增）",
        "execution_version": {
            "model": "GLM-5.3", "temperature": 0.0, "seed": 20261029,
            "reasoning_effort": "low", "request_max_tokens": 8192,
            "sdk_max_retries": 0,
            "entry": "pack_runner.run_batch（freeze_precheck=True；每任务一次不补试；"
                     "已发送口径结算）",
            "authorization_id": "auth-qad1-109616-7-20261210（随授权轮绑定）"},
        "budget": {"tasks": 7, "budget_total_sum": plan1,
                   "execution_cap_suggestion": f"硬上限 {plan1 + 1}（=Σbudget+1）"},
        "remaining_gap": "245−7=238 等待 S1 下一轮材料（种子绑定归 S1 所有权）",
        "tasks": ok}
    sha1 = write_zip(CWD / "d1_fill_freeze_109616.zip", {
        "d1_fill_freeze_109616_manifest.json": json.dumps(
            d1_man, ensure_ascii=False, indent=1)})
    report["d1"] = {"zip": "d1_fill_freeze_109616.zip", "sha256": sha1,
                    "tasks": 7, "budget": plan1, "cap": plan1 + 1}

    print(json.dumps(report, ensure_ascii=False, indent=1))
    (SCRATCH / "fill_freeze_109616_result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
