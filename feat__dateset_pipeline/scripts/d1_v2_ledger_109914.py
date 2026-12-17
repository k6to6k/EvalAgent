# -*- coding: utf-8 -*-
"""109914：D1 反向验证 v2 处置台账（零模型调用）。"""
from __future__ import annotations

import json
from pathlib import Path

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
OUT = C / "customer-private/D1反向验证v2处置_109914.json"


def main() -> int:
    ledger = {
        "schema_version": "d1-revval-v2-disposition/1", "demand": 109914,
        "model_calls": 0,
        "feedback_package": {
            "file": "S3_反向验证回传S2_20261209(1).zip",
            "sha256": "fd677c5aa61c93be48f6817964f848630afba1ce29096112"
                      "0ead1e64fc452edd",
        },
        "a_class_fixes": {
            "revision_dir": "customer-private/revision_r4_109914/",
            "files": ["candidates_r4_109914.json", "diff_r4_109914.json",
                      "version_summary_109914.md"],
            "cases": ["QAD1-0014 r3→r4", "QAD1-0109 r1→r2",
                      "QAD1-0092 r1→r2", "QAD1-0093 r1→r2",
                      "QAD1-0086 r1→r2"],
            "old_versions_kept": True,
            "qad1_0086_source_supply": "受控原文已含完整先决条件段"
                                       "（3.1.0+/1.12+ 字面在案），证据跨度"
                                       "补齐为整段——不列补源项；chunk#56 "
                                       "尾部截断登记数据侧（切块维护方）",
            "cross_language_note": "0092/0093 现行版证据为英文原文（旧中文 "
                                   "span 系翻译版漂移），中文要点跨语言 "
                                   "NLI 属 premise 策略问题（同 B2）",
        },
        "b_class_s3_attribution": {
            "B1_json_premise_pollution": {
                "cases": ["QAD1-0001（已随补丁修复，0.64→0.99）",
                          "QAD1-0105 要点 1"],
                "status": "S3 代码已改、重算生效；归因 S3 验证器",
            },
            "B2_long_premise_short_points": {
                "cases": ["QAD1-0118（4 条要点全 neutral，内容与原文一致）"],
                "status": "判定器局限——等 premise 策略定稿后重判，"
                           "归因 S3；不按现分数改题",
            },
            "B3_markdown_fragment_evidence": {
                "cases": ["QAD1-0087 要点 2（0.89，差 0.01）"],
                "status": "证据形态问题，归因数据侧待办（markdown 残片 "
                           "chunk）；不改题",
            },
        },
        "c_class_manual_judgment": {
            "criteria": "逐要点与现行版原文（版本账感知）人工比对：要点事实"
                        "是否能在证据原文中逐字/单句核验",
            "judged": [
                {"case": "QAD1-0004", "verdict": "维持",
                 "basis": "六要点数值阶梯（5,000/10,000/15,000/全额/递增5,000/"
                          "核保前提）均在原文逐字命中"},
                {"case": "QAD1-0005", "verdict": "维持",
                 "basis": "原文含「产品互斥/升级关系」标题与升级链；「不能同时"
                          "持有」为注意细则概括，要点与原文一致，低分属 NLI "
                          "概括局限"},
                {"case": "QAD1-0018", "verdict": "维持（登记微调建议）",
                 "basis": "15%/2%/1% 数值逐字命中；要点 2 尾部括号注"
                          "「（该条所称其他高校，不含第（二）项211高校）」为"
                          "证据外注释，建议随下一修订版去除（同 A1 形态）"},
                {"case": "QAD1-0075", "verdict": "维持",
                 "basis": "时间（2026年9月7日（星期一）14时）与地点"
                          "（通北路540号（沪东工人文化宫职工文体中心））逐字"
                          "命中"},
                {"case": "QAD1-0081", "verdict": "维持",
                 "basis": "授权依据 12 U.S.C. 5512、5581 与 15 U.S.C. 1718 "
                          "均在 span 逐字命中"},
                {"case": "QAD1-0083", "verdict": "维持",
                 "basis": "三条标准（完整性/充足性/充分性）逐字命中"},
                {"case": "QAD1-0088", "verdict": "维持",
                 "basis": "三类停车设施列举逐字命中（含原文「通 讯」空格"
                          "变体）"},
                {"case": "QAD1-0089", "verdict": "维持",
                 "basis": "两个目的（验证已建立关系/借助大语言模型创建新论"
                          "点）逐字命中"},
                {"case": "QAD1-0090", "verdict": "维持",
                 "basis": "四类专家构成逐字命中"},
                {"case": "QAD1-0115", "verdict": "维持",
                 "basis": "立法目的句逐字命中"},
            ],
            "a_c_overlap_merged": ["QAD1-0014（A1/C 并列，按 A 处理）",
                                    "QAD1-0093（A4/C 并列，按 A 处理）"],
        },
        "qad1_0105_pending_s3": {
            "point": "消费者为生活消费需要购买、使用商品或者接受服务，其权益受本法保护",
            "nli_v2": "contradiction 0.79（B1 修复后仍失败）",
            "our_check": "与现行版《消费者权益保护法》第二条原句逐字一致",
            "action": "单列请 S3 确认：同文本在纯文本 premise 下判 contradiction，"
                      "疑与 B1 修复不同批/不同通道，请 S3 复核其 premise 构造"
                      "与重算批次",
        },
        "old_1_of_58_withdrawn": {
            "status": "已撤回（v2 §0）",
            "reason": "12-09 送审包 NLI 诊断加载量化件 onnx（27c39e88…）而非"
                      "冻结件 model.safetensors（65af59b1…），entailment 分数"
                      "被系统性压低",
            "controlled_experiment": "同 premise 只换推理件：要点通过 23/158→"
                                      "129/158；全要点通过题 1/58→36/58；"
                                      "判定翻转 108 条",
        },
    }
    OUT.write_text(json.dumps(ledger, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8", newline="\n")
    print(f"台账：{OUT.name}｜A 5 题 + B 3 项归因 + C 10 判定 + 0105 单列 + "
          f"撤回登记")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())