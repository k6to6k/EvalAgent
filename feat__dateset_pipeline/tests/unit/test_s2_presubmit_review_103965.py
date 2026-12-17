# -*- coding: utf-8 -*-
"""103965：presubmit R3 口径修正单测（冒号/括号子句分解 + 引号实体锚）。

对应 103965 批 5 题 BLOCK 定性：0194/0202/0206 为答案内容逐字在证据、但被表格
单元格分隔/连接语稀释 LCS 的误拦；0213（数字锚缺失）/0212（分类语无证据）为真实
证据缺口，修正后必须仍 BLOCK。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.presubmit_review import (  # noqa: E402
    review_case,
)


def _rev(question: str, facts: list[str], spans: list[str]):
    return review_case(
        case_id="QAD1-TEST", question=question, paraphrases=[],
        facts=facts, gold_spans=[{"span": s} for s in spans],
    )


class ClauseDecomposition103965(unittest.TestCase):
    """冒号/括号分解：标签值型与括注重述逐段判支撑。"""

    def test_colon_label_value_supported(self):
        # 0194 形态：标签与值分处表格单元格，整句 LCS=7 < need=8 误拦
        rv = _rev(
            "某产品硼中子就医医院范围是什么？",
            ["硼中子/光免疫：日本指定医院"],
            ["| **门急诊（加油包）** | 公立医院普通部 | | **硼中子/光免疫** | 日本指定医院 | 同左 |"],
        )
        self.assertEqual(rv.disposition, "PASS")

    def test_paren_restatement_supported(self):
        # 0206 形态：括注重述逐字在证据，整句 LCS=9 < need=10 误拦
        rv = _rev(
            "自身免疫性疾病如何归类？",
            ["自身免疫性疾病归属于『属于』一类（归属自身免疫性疾病）"],
            ["| **属于** | 归属自身免疫性疾病 | > 完整122条疾病判断清单…"],
        )
        self.assertEqual(rv.disposition, "PASS")

    def test_unsupported_value_still_blocked(self):
        # 值段非逐字出现 → 标签-值锚不成立，整句 LCS 也不足 → 仍 BLOCK
        rv = _rev(
            "某产品硼中子就医医院范围是什么？",
            ["硼中子/光免疫：美国指定医院"],
            ["| **硼中子/光免疫** | 日本指定医院 |"],
        )
        self.assertEqual(rv.disposition, "BLOCK")


class QuotedEntity103965(unittest.TestCase):
    """引号实体锚：枚举型要点以引号内实体逐字出现为支撑。"""

    def test_enumerated_columns_supported(self):
        # 0202 形态：列名逐字在表头，连接语稀释 LCS
        rv = _rev(
            "产品快速索引表由哪些列字段构成？",
            ["索引表包含『一句话定位』列", "索引表包含『适用人群』列",
             "索引表包含『价格区间』列", "索引表包含『健告』列和『知识库文件名』列"],
            ["一句话定位 | 适用人群 | 价格区间 | 健告 | 知识库文件名 | |:---:| | 10 | 众民保…"],
        )
        self.assertEqual(rv.disposition, "PASS")

    def test_quoted_entity_absent_still_blocked(self):
        rv = _rev(
            "产品快速索引表由哪些列字段构成？",
            ["索引表包含『投保须知』列"],
            ["一句话定位 | 适用人群 | 价格区间 | 健告 | 知识库文件名 |"],
        )
        self.assertEqual(rv.disposition, "BLOCK")

    def test_long_residual_not_quoted_shortcut(self):
        # 残余超长（范围/条件断言）不得走引号捷径，仍按子句 LCS 拦截
        rv = _rev(
            "等待期规则是什么？",
            ["『等待期』适用于所有计划且连续投保后所有情形均豁免"],
            ["| 计划A | 等待期30天 |"],
        )
        self.assertEqual(rv.disposition, "BLOCK")

    def test_residual_number_must_anchor(self):
        # 引号外残余含数字锚且证据缺失 → 仍 BLOCK
        rv = _rev(
            "投保份数限制是什么？",
            ["『限购1份』且全家最多投保 5 份"],
            ["| 投保份数 | 1份（同一被保险人同一保险期间内限购1份） |"],
        )
        self.assertEqual(rv.disposition, "BLOCK")


class TrueGapsRemain103965(unittest.TestCase):
    """真实证据缺口：修正后必须仍 BLOCK（0213/0212 形态）。"""

    def test_missing_numeric_anchor_still_blocked(self):
        # 0213 形态：数字锚（1年）不在所选 span
        rv = _rev(
            "某产品基础身份信息是什么？",
            ["保障期限为1年，不保证续保"],
            ["| 承保年龄 | 计划A：主被保人18-45周岁 |"],
        )
        self.assertEqual(rv.disposition, "BLOCK")

    def test_classification_not_in_span_still_blocked(self):
        # 0212 形态：分类语「属于责任免除条目」不在 span，实体 LCS=8<need=9
        rv = _rev(
            "责任免除中职业病医疗事故如何约定？",
            ["职业病、医疗事故属于责任免除条目"],
            ["8. 性病、精神和行为障碍、遗传性疾病、先天性畸形/变形/染色体异常 9. 职业病、医疗事故；"],
        )
        self.assertEqual(rv.disposition, "BLOCK")


if __name__ == "__main__":
    unittest.main()
