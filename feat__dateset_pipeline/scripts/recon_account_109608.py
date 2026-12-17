# -*- coding: utf-8 -*-
"""109608：QA-D1~D7 全量对账 + 按净缺口排产（零模型调用，只读+落一份对账记录）。

口径：
- 目标=PRD v1.4 配额（12 数据集/2200 单元：D1 500/D2 200/D3 100/D4 100/
  D5 300/D6 200/D7 200 派生 125:50:25）；
- 已产候选=唯一题号并集（统一登记根+gen_run+送审包，有效版本=各题现行
  revision，早期批次计入性逐类核对）；
- S3 离线接受=题级回执/复核反馈在案数（98689-99822 索引、109168 四包
  反馈、106390 状态核对、SEC-D5 入池回执等原始记录汇列）；
- 正式有效=S3 正式接受/入评确认数；
- 净缺口=目标−正式有效；生产缺口=目标−已产候选（去重后）。
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

CWD = Path.home() / "maifast" / "files" / "projects" / "PRJ-20261015104315"
CP = CWD / "customer-private"
SCRATCH = Path.home() / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch"
UNION = json.loads((SCRATCH / "recon_union_109608.json").read_text(encoding="utf-8"))

QUOTA = {"QAD1": 500, "QAD2": 200, "QAD3": 100, "QAD4": 100,
         "QAD5": 300, "QAD6": 200, "QAD7": 200}


def d3_pick(freeze_zip: Path, n_fill: int, n_sub: int) -> dict:
    """从 916 备选池按证据质量择优：明确引用优先（历史拒答 0），术语定义
    按冻结序；返回补齐/替补题号与依据。"""
    with zipfile.ZipFile(freeze_zip) as zf:
        tasks = json.loads(zf.read("d3_batch_freeze_109562_tasks_detail.json"))["tasks"]
    expl = [t for t in tasks if t["bridge_source"] == "explicit_reference"]
    tdef = [t for t in tasks if t["bridge_source"] == "term_definition"]
    ranked = sorted(expl, key=lambda t: t["chain_id"]) + \
             sorted(tdef, key=lambda t: t["chain_id"])
    fill = ranked[:n_fill]
    sub = ranked[n_fill:n_fill + n_sub]
    return {"fill": [{"task_id": t["task_id"], "case_id_range": t["case_id_range"],
                      "chain_id": t["chain_id"], "source": t["bridge_source"]}
                     for t in fill],
            "substitutes": [{"task_id": t["task_id"], "case_id_range": t["case_id_range"],
                             "chain_id": t["chain_id"], "source": t["bridge_source"]}
                            for t in sub],
            "basis": "明确引用链优先（109514 实发 2 条 0 拒答；术语定义链 61% 拒答），"
                     "同类内按冻结序（chain_id 字典序）——确定性可复算"}


def main() -> None:
    qad1 = len(UNION.get("QAD1", []))
    qad2 = len(UNION.get("QAD2", []))
    qad3 = len(UNION.get("QAD3", []))
    qad4 = len(UNION.get("QAD4", []))
    qad5 = len(UNION.get("QAD5", []))
    pick = d3_pick(CWD / "d3_batch_freeze_109562.zip", 6, 12)

    account = {
        "schema_version": "qad1-7-reconciliation/1", "demand": 109608,
        "model_calls": 0,
        "quota_basis": "OpenKB-Eval 一期 PRD v1.4（12 数据集/2200 单元）",
        "dedup_rule": "唯一题号并集（统一登记根 registry_qad1/qad5 + gen_run 全部 "
                      "candidates.jsonl + 已打送审包 candidates）×有效版本（各题现行 "
                      "revision；旧 revision 不重复计）",
        "per_type": {
            "QA-D1": {
                "目标": QUOTA["QAD1"], "已产候选": qad1,
                "候选构成": "统一登记根 221（QAD1-0001..0221，含 pilot/补充 32/"
                            "103965 批 28 实发与 7 备冻结未发）+ 108836 批 34"
                            "（QAD1-0222..0255；T033 duplicate 关闭不占号）",
                "早期批次计入性": "计入——登记根 221 号全部现行版本在案；103965 批"
                                   " 28 题候选在根；49 题 S3 送审包（0073..0121）与"
                                   " d1_s3_submission_109514（34 题）待 S3 回执",
                "S3离线接受": 39, "S3接受依据": "98689-99822 版本与审核状态索引：39 题"
                                                 "题级回执（r2 ACCEPT_R2_OFFLINE/r3/"
                                                 "PASS_TARGETED_CHECKS 等）",
                "正式有效": 39, "净缺口": QUOTA["QAD1"] - 39,
                "生产缺口": QUOTA["QAD1"] - qad1},
            "QA-D2": {
                "目标": QUOTA["QAD2"], "已产候选": qad2,
                "候选构成": "首批 20（0027..0046，S3 PUBLIC 包）+ 98793 终版 7 任务 + "
                            "106378 批 21 + 106386 批 123（0027..0190 连续 164）",
                "早期批次计入性": "计入——164 号全部登记在案（99836 超支事故 20 题"
                                   " 第一次结果已删不占号，第二次 20 全 accepted）",
                "S3离线接受": "复核反馈在案 20（109168 四包反馈；6 条答案-only 可选"
                              " 规范化 0093/0094/0095/0113/0119/0149 未动）",
                "正式有效": 0, "净缺口": QUOTA["QAD2"],
                "生产缺口": QUOTA["QAD2"] - qad2,
                "备注": "D2 全局暂停口径（100051）未解除；生产缺口 36 等批准"},
            "QA-D3": {
                "目标": QUOTA["QAD3"], "已产候选": qad3,
                "候选构成": "早期 13（0014..0028：99813 两题/99814 三题/双包返修"
                            " 0018~21+23~28）+ 108836 批 accepted 81（0029..0248 段）",
                "早期批次计入性": "计入登记；S3 点名返修 6 题（0005/0006/0007/0009/"
                                   "0010/0015）四层核查零命中——映射挂起不计接受；"
                                   "109545 复筛后 76 题备审（81−5 形态淘汰）",
                "S3离线接受": 0, "正式有效": 0, "净缺口": QUOTA["QAD3"],
                "生产缺口": QUOTA["QAD3"] - qad3,
                "916备选池": "d3_batch_freeze_109562.zip（SHA 467eacb9…b7ef0e）保留"
                             "作备选池，暂不授权整批"},
            "QA-D4": {
                "目标（不可答侧）": QUOTA["QAD4"],
                "不可答侧": {"已产候选": "SEC-D4 100 题（宋侧固定提交 d64417c，"
                                          "status=formal 为提供方自标）",
                             "S3离线接受": 0, "正式有效": 0,
                             "净缺口": QUOTA["QAD4"],
                             "计入性": "待 S3 出具接收单——自标 formal≠正式接收"
                                       "（98689-99822 明示口径）"},
                "可答对照": {"已产候选": 10,
                             "构成": "QAD4-0004..0013 十组配对（d4c 诊断批）",
                             "S3离线接受": 10, "正式有效": 10,
                             "依据": "109168 S3 四包反馈：D4 十组直接入评",
                             "备注": "对照侧无独立配额（控偏用）；106382 第二批 "
                                     "30+E1 已备待审未送"}},
            "QA-D5": {
                "目标": QUOTA["QAD5"], "已产候选": qad5,
                "候选构成": "早期 18（0001..0023 段，含 16 题包/QAD5-0005 恢复；"
                            "0002/0003 缺号如实登记）+ 一批 43（0024..0066）+ 二批 "
                            "195（0067..0258：189 DONE+3 回收；5 失败保留记录）+ "
                            "三批 50（0264..0313，含 P048 回收 QAD5-0313）",
                "早期批次计入性": "计入——早期 18 号在统一登记根；16 题包/恢复题均为"
                                   "现行有效版本",
                "S3离线接受": "一批 43 送审待回执（106390）；二批 192 包送 S3 二次"
                              "确认中（109168）；三批 50 备送审包已出（109491）",
                "正式有效": 0, "净缺口": QUOTA["QAD5"],
                "生产缺口": max(0, QUOTA["QAD5"] - qad5),
                "旧批核对结论": "已产 306 ≥ 目标 300——生产侧已满，缺口在 S3 回执/"
                                "确认环节；驳回超 6（306−300 余量）才需新批",
                "SEC-D5": "判分专批单列：6 篇判分语料 12-09 入池完成（85 真值 "
                          "100% 保留），不计 QA-D5 300 配额"},
            "QA-D6": {
                "目标": QUOTA["QAD6"], "已产候选": "200 片段抽样清单（陈宇→郑松屹，"
                                             "10 域×20）",
                "人工签认": "0——正式标注在 S4 侧未开始（106390）；首批联调 5 片段"
                            "（S0079/S0041/S0196/S0056/S0046）demo 预检被拒"
                            "（difficulty_is_placeholder），预标回流 7 条在李悦台账",
                "正式有效": 0, "净缺口": QUOTA["QAD6"],
                "备注": "S2 侧消费/校验/导出链已通；缺口在人工标注（S4），非 S2 "
                        "生产"},
            "QA-D7": {
                "目标": QUOTA["QAD7"], "已产候选": "3 条诊断候选（QAD7-0001..0003）",
                "正式派生": "0——formal_quota_registered=false（102886/105097：正式"
                            "源资格与台账 unit_id 由控制层核定，输出恒诊断）",
                "正式有效": 0, "净缺口": QUOTA["QAD7"],
                "派生比例": "125:50:25（D1:D2:D3 源题分层派生；禁跨题并集）",
                "备注": "派生链已通（qad7 0.3.x），零模型调用可离线派生，待控制层"
                        "登记+源题（D1/D2/D3 正式有效）就绪"}},
        "production_plan": {
            "QA-D1": {"动作": "按去重后缺口组织大批", "生产缺口": QUOTA["QAD1"] - qad1,
                      "安排": "245 题大批（材料=S1 现行版种子；建议 3~4 个子批分块"
                              "授权，沿用登记根只递增）；并行推 S3 对 216 无回执"
                              "候选的回执（49 包+35+34+108836 各包）"},
            "QA-D3": {"动作": "从 916 备选池按证据质量择优补齐",
                      "生产缺口": QUOTA["QAD3"] - qad3,
                      "安排": f"补齐 {len(pick['fill'])} 题 + 替补 {len(pick['substitutes'])} 题"
                              f"（结合 76 备审题实际状态：S3 驳回即启用替补）",
                      "pick": pick},
            "QA-D5": {"动作": "先核旧批，确认还差多少再开",
                      "安排": "旧批核对完成：已产 306≥300，零新批；等 S3 对一批 43/"
                              "二批 195/三批 50 的回执，驳回>6 再评估补产"},
            "QA-D2": {"动作": "待全局暂停解除", "生产缺口": QUOTA["QAD2"] - qad2,
                      "安排": "36 题（100051 口径 D2 暂不批准——维持）"},
            "QA-D4": {"动作": "S3 确认宋侧 SEC-D4 100 接收；自产不重复",
                      "可答对照": "106382 第二批 30+E1 已备待审，等 S3 窗口"},
            "QA-D6": {"动作": "人工签认推进在 S4；S2 侧无生产任务"},
            "QA-D7": {"动作": "待控制层登记正式源资格后离线派生（零模型）"}},
        "receipts_basis": [
            "98689_版本与审核状态索引_99822.json（D1 39 题级回执/未审 26/SEC-D4 口径）",
            "109168 S3 四包复核反馈（D2 20 反馈+6 可选/D3 映射挂起/D4 十组直接入评/"
            "D5 二批硬伤已修）",
            "exec_103999/108833/108672（D5 一二批执行终态）",
            "exec_103965（D1 28 实发+7 备冻结）/exec_109191/109491（D1 108836 批）",
            "exec_109514/109545（D3 220 实发→81 accepted→76 复筛备审）",
            "exec_109562（D3 916 备选池冻结件）",
            "106390（D4/D5/D6/D7 第二批状态核对）",
            "SEC-D5入池回执_B-2026-12-09.md（判分语料 6 篇入池）",
            "D5真值映射验收结论_20261130.md（SEC-D5 判分基准验收通过）"],
        "credential_scan": "零模型调用；本轮只读对账+一份记录落盘，密钥零涉及"}
    out = CP / "QA-D1至D7_全量对账与排产_109608.json"
    out.write_text(json.dumps(account, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    print("对账记录：", out)
    for ds, v in account["per_type"].items():
        gap = v.get("净缺口")
        print(f"{ds}: 目标 {v.get('目标', v.get('目标（不可答侧）'))}｜已产 "
              f"{v.get('已产候选')}｜S3 {v.get('S3离线接受')}｜正式 "
              f"{v.get('正式有效')}｜净缺口 {gap}")
    print("\nD3 择优：", json.dumps(pick["basis"], ensure_ascii=False))
    print("补齐：", [t["case_id_range"] for t in pick["fill"]])
    print("替补：", [t["case_id_range"] for t in pick["substitutes"]])


if __name__ == "__main__":
    main()
