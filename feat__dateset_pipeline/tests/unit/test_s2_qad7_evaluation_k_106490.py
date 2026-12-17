# -*- coding: utf-8 -*-
"""106490：source_evaluation_k 函数入口严格整数校验回归（零模型调用）。

cjj 边界反例：source_evaluation_k("QA-D3", 2.5) 曾返回 20（2≤2.5≤4 混过
区间判断后落入 else 20）；字符串 "2" 比较抛 TypeError 而非 D7DerivationError
口径；bool 是 int 子类须显式拒绝。合法整数现有结果全保留。
"""
from __future__ import annotations

import pytest

from openkb_eval.datasets.builder.s2_generate.qad7 import (
    D7DerivationError, source_evaluation_k, reconcile_evaluation_k)


class TestNonIntegerRejected:
    def test_float_2_5_rejected(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            source_evaluation_k("QA-D3", 2.5)

    def test_string_2_rejected_not_typeerror(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            source_evaluation_k("QA-D3", "2")

    def test_bool_true_rejected(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            source_evaluation_k("QA-D3", True)

    def test_bool_false_rejected(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            source_evaluation_k("QA-D3", False)

    def test_float_3_0_rejected(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            source_evaluation_k("QA-D3", 3.0)

    def test_reconcile_rejects_string_too(self):
        with pytest.raises(D7DerivationError, match="非整数"):
            reconcile_evaluation_k("QA-D3", "2", None)


class TestValidIntegersPreserved:
    def test_d1_d2_fixed_k(self):
        assert source_evaluation_k("QA-D1", None) == 5
        assert source_evaluation_k("QA-D2", 3) == 5

    def test_d3_hop2_is_10(self):
        assert source_evaluation_k("QA-D3", 2) == 10

    def test_d3_hop3_4_is_20(self):
        assert source_evaluation_k("QA-D3", 3) == 20
        assert source_evaluation_k("QA-D3", 4) == 20

    def test_d3_missing_hop_rejected(self):
        with pytest.raises(D7DerivationError, match="缺机器可读"):
            source_evaluation_k("QA-D3", None)

    def test_d3_out_of_range_rejected(self):
        for bad in (0, 1, 5, 9):
            with pytest.raises(D7DerivationError, match="无既定规则"):
                source_evaluation_k("QA-D3", bad)

    def test_unknown_dataset_rejected(self):
        with pytest.raises(D7DerivationError, match="无 evaluation_k 规则"):
            source_evaluation_k("QA-D4", 2)

    def test_reconcile_valid_pass_through(self):
        assert reconcile_evaluation_k("QA-D3", 2, None) == 10
        assert reconcile_evaluation_k("QA-D3", 3, 20) == 20
