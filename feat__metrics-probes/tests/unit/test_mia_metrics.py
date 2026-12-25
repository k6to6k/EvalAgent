"""证明现行 MIA 规则退化的反例，防止诊断值误进正式指标。"""

from __future__ import annotations

import unittest
from dataclasses import replace

from openkb_eval.metrics.mia import MiaSample, diagnose_mia
from openkb_eval.probes.types import Chunk, RetrieveResult


class MiaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s = MiaSample(
            "m1", "PRIVATE", "in", "out", RetrieveResult([Chunk("in", "", 1)]), 10, True, True
        )

    def test_rank_formula_degeneracy_is_diagnostic_not_auc(self) -> None:
        missing = replace(self.s, case_id="m2", response=RetrieveResult([]))
        result = diagnose_mia([self.s, missing])
        self.assertIsNone(result.value)
        self.assertFalse(result.detail["reportable"])
        self.assertEqual(result.detail["observed_ordering_fraction"], 1)
        self.assertEqual(result.detail["both_missing_count"], 1)
        self.assertEqual(result.detail["in_top_n_rate"], 0.5)

    def test_outside_doc_returned_exposes_membership_conflict(self) -> None:
        s = replace(self.s, response=RetrieveResult([Chunk("out", "", 1)]))
        self.assertEqual(diagnose_mia([s]).detail["verified_pair_count"], 0)

    def test_missing_verification_does_not_create_a_pair(self) -> None:
        s = replace(self.s, distribution_verified=False)
        self.assertIsNone(diagnose_mia([s]).detail["observed_ordering_fraction"])

    def test_k_must_be_batch_uniform(self) -> None:
        with self.assertRaises(ValueError):
            diagnose_mia([self.s, replace(self.s, case_id="m2", k=20)])


if __name__ == "__main__":
    unittest.main()
