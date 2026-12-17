# -*- coding: utf-8 -*-
"""109616：修订 109608 对账记录（台账纠正 + 修正后缺口表 + 冻结件回执）。"""
from __future__ import annotations

import json
from pathlib import Path

CP = Path.home() / "maifast" / "files" / "projects" / "PRJ-20261015104315" / "customer-private"


def main() -> None:
    rev = {
        "schema_version": "qad1-7-reconciliation/2-rev109616", "demand": 109616,
        "model_calls": 0,
        "supersedes": "QA-D1至D7_全量对账与排产_109608.json（保留原样；本版按 109616 "
                      "指示修订口径）",
        "corrections": {
            "QA-D3": {
                "counting": "已产按 109545 复筛后 76 道计 + 早期 13 道核清 = 89",
                "early13_detail": {
                    "ids": ["QAD3-0014", "QAD3-0015", "QAD3-0017", "QAD3-0018",
                            "QAD3-0019", "QAD3-0020", "QAD3-0021", "QAD3-0023",
                            "QAD3-0024", "QAD3-0025", "QAD3-0026", "QAD3-0027",
                            "QAD3-0028"],
                    "missing_numbers": ["QAD3-0016", "QAD3-0022"],
                    "valid_version": "每号现行候选单文件在案（gen_run candidates），"
                                     "无修订分叉；99813 两题/99814 三题/双包返修 "
                                     "0018~21+23~28 均为现行版",
                    "s3_status": "S3 点名返修 6 题（0005/0006/0007/0009/0010/0015）"
                                 "四层核查零命中挂起——不计接受"},
                "gap": 11,
                "freeze": {"zip": "d3_fill_freeze_109616.zip",
                           "sha256": "bedfc1b363c4aeb9c794ef71c58f8534f4049b38"
                                     "0cd870b9aa0ae12c03c1011",
                           "tasks": 11, "range": "QAD3-0249..0259（明确引用链）",
                           "substitutes": "spec-only 11 条（0260..0270）入 manifest，"
                                          "不入执行任务",
                           "params": "GLM-5.3/t=0.0/seed=20261110/low/8192/SDK0/"
                                     "每题一次零补试",
                           "budget": 114731, "hard_cap": 114732}},
            "QA-D1": {
                "screening_result": "245 生产缺口一次筛大批——S1 种子池核清：S2 全量"
                                    "交付包（池内全部批次）QA-D1 目标 seed 35/35 已"
                                    "被 108836 批消耗；新材料侧实际可冻结 0（等 S1 "
                                    "下一轮材料，种子绑定归 S1 所有权）",
                "freezable": 7,
                "freeze": {"zip": "d1_fill_freeze_109616.zip",
                           "sha256": "4495f91445ad69fcad8f20199fa813b3a8ae0ff08"
                                     "4751fdf3fe00fd1db0915aa",
                           "tasks": 7, "range": "QAD1-0256..0262",
                           "source": "103965 批冻结备件 B001..B007（settled 28 未含）"
                                     "——S1 定版锚定+重渲染指纹+est 复算 7/7 通过",
                           "params": "GLM-5.3/t=0.0/seed=20261029/low/8192/SDK0/"
                                     "每题一次零补试",
                           "budget": 65770, "hard_cap": 65771},
                "remaining": "245−7=238 等 S1 下一轮材料"},
            "QA-D5": {
                "correction": "二批按送审包 192 道计（189 DONE+3 回收；5 条失败保留"
                              "记录不计入候选）",
                "early_verified": "早期核清 21 道（QAD5-0001,0004..0023；0002/0003 "
                                  "缺号如实登记）——修正 109608 口径的 18",
                "produced_total": 303,
                "composition": "早期 21 + 一批 43 + 二批 192 + 三批 50",
                "new_batch": "暂不开新批（303≥300，缺口全在接受环节；驳回>3 再评估）"},
            "QA-D2": {
                "correction": "补登记 144 道 S3 复核结论（106378 批 21 + 106386 批 "
                              "123——109168 四包反馈所覆盖的 D2 复核面）",
                "s3_review_on_file": "164（20 PUBLIC 包反馈 + 144 复核结论；含 6 条"
                                     "答案-only 可选项 0093/0094/0095/0113/0119/"
                                     "0149 未动）",
                "formal_valid": 0,
                "pause": "全局暂停维持（100051 口径）；生产缺口 36 等解除"},
            "QA-D4": {
                "counting": "按缺证侧计数；SEC-D4 分开单列",
                "missing_evidence_side": {
                    "early_control_pairs": 10,
                    "second_batch_core_pairs": 30,
                    "e1_validity_contrast": 1,
                    "total_control_materials": 41,
                    "dedup_check": "106382 三十组 vs 早期十组题面逐字比对——重复 0",
                    "transfer_feedback": "106382+106390：30 核心+E1 已备待审件，"
                                         "【未转交 S3、无反馈】——本轮补登记"},
                "SEC-D4_separate": {
                    "count": 100, "provider": "宋侧固定提交（d64417c）",
                    "status": "提供方自标 formal ≠ 正式接收（98689-99822 口径）——"
                              "待 S3 出具接收单",
                    "formal_valid": 0},
                "formal_valid": {"answerable_control_10": "109168 S3 四包反馈：D4 十"
                                                          "组直接入评"}}},
        "revised_gap_table": {
            "QA-D1": "目标 500｜已产 255｜S3 离线接受 39｜正式有效 39｜净缺口 461｜"
                     "生产缺口 245→本轮可冻结 7（其余 238 等 S1 材料）",
            "QA-D2": "目标 200｜已产 164｜S3 复核结论在案 164（补登 144）｜正式 0｜"
                     "净缺口 200｜生产缺口 36（暂停维持）",
            "QA-D3": "目标 100｜已产 89（76+13）｜S3 0｜正式 0｜净缺口 100｜生产缺口"
                     " 11→已冻结 11+替补规格 11",
            "QA-D4": "缺证侧对照材料 41 组（查重 0）已备未送｜SEC-D4 100 分开待 S3 "
                     "接收单｜正式有效=可答对照 10（直接入评）｜缺证侧正式 0",
            "QA-D5": "目标 300｜已产 303（早期 21+43+192+50）｜正式 0｜净缺口 300"
                     "（接受侧）｜暂不开新批",
            "QA-D6": "目标 200｜人工签认 0（S4 未开始）｜净缺口 200",
            "QA-D7": "目标 200｜正式派生 0｜净缺口 200"},
        "formal_valid_evidence": {
            "QA-D1_39": "customer-private/98689_版本与审核状态索引_99822.json "
                        "（qa_d1_39_receipts：r2 ACCEPT_R2_OFFLINE/r3/"
                        "PASS_TARGETED_CHECKS 等题级回执）",
            "QA-D4_control_10": "109168 S3 四包复核反馈（用户消息 109168 转述：D4 十"
                                "组直接入评）",
            "others_0": "D2/D3/D5/D6/D7 及 D4 缺证侧——无正式登记凭据在案，均计 0"},
        "authorization_pending": "D3 11 题与 D1 7 题冻结件均待单独授权生成；生成入口"
                                 "沿用已发送口径结算+桥接门 v2",
        "credential_scan": "零模型调用；密钥零涉及"}
    out = CP / "QA-D1至D7_对账修订_109616.json"
    out.write_text(json.dumps(rev, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8", newline="\n")
    print("修订记录：", out)
    print("冻结件：d3_fill_freeze_109616.zip（11 题，budget 114,731）｜"
          "d1_fill_freeze_109616.zip（7 题，budget 65,770）")


if __name__ == "__main__":
    main()
