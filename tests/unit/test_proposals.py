"""提案状态机：schema 校验、证据不足降级、审批/回滚/收益证伪、决策留痕。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from openkb_eval.evolve import proposals

from tests.unit import agent_fixtures as fx


def _now(days: int = 0) -> str:
    moment = datetime.now(timezone.utc).astimezone().replace(microsecond=0)
    return (moment + timedelta(days=days)).isoformat(timespec="seconds")


class TestProposalDraft(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.deadline = (date.today() + timedelta(days=20)).isoformat()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_draft_pending_with_generated_fields(self) -> None:
        proposal = proposals.draft(
            {**fx.proposal_payload(deadline=self.deadline)},
            home=self.home, now=_now())
        self.assertEqual(proposal["status"], "pending")
        self.assertRegex(proposal["proposal_id"], r"^PROP-\d{8}-\d{4}$")
        self.assertEqual(proposal["approved_by"], None)
        self.assertEqual(proposal["history"], [])
        path = self.home / "proposals" / "inbox" / f"{proposal['proposal_id']}.json"
        self.assertTrue(path.is_file())

    def test_default_deadline_is_two_weeks(self) -> None:
        proposal = proposals.draft(fx.proposal_payload(), home=self.home, now=_now())
        expected = (date.today() + timedelta(days=14)).isoformat()
        self.assertEqual(proposal["verification_deadline"], expected)

    def test_missing_changelog_downgrades_confidence(self) -> None:
        payload = fx.proposal_payload(refs=["SNAP-20260101-0001"])
        proposal = proposals.draft(payload, home=self.home, now=_now())
        self.assertEqual(proposal["confidence"], "low")
        self.assertIn("evidence_insufficient", proposal["flags"])
        with self.assertRaises(proposals.ProposalError) as ctx:
            proposals.approve(proposal["proposal_id"], by="张伟", home=self.home,
                              now=_now(1))
        self.assertIn("证据不足", str(ctx.exception))

    def test_bad_category_rejected(self) -> None:
        payload = fx.proposal_payload(deadline=self.deadline)
        payload["root_cause"]["category"] = "other"
        with self.assertRaises(proposals.ProposalError) as ctx:
            proposals.draft(payload, home=self.home, now=_now())
        self.assertTrue(any("category" in p for p in ctx.exception.problems))

    def test_unknown_field_rejected(self) -> None:
        payload = fx.proposal_payload(deadline=self.deadline)
        payload["typo_field"] = 1
        with self.assertRaises(proposals.ProposalError) as ctx:
            proposals.draft(payload, home=self.home, now=_now())
        self.assertTrue(any("typo_field" in p for p in ctx.exception.problems))

    def test_expected_metric_must_be_triggered(self) -> None:
        payload = fx.proposal_payload(deadline=self.deadline)
        payload["change"]["expected_outcome"]["metric_id"] = "M1-04"
        with self.assertRaises(proposals.ProposalError):
            proposals.draft(payload, home=self.home, now=_now())


class TestProposalTransitions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.deadline = (date.today() + timedelta(days=20)).isoformat()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _new(self):
        return proposals.draft(fx.proposal_payload(deadline=self.deadline),
                               home=self.home, now=_now())

    def test_approve_writes_applied_change_and_history(self) -> None:
        proposal = self._new()
        approved = proposals.approve(proposal["proposal_id"], by="张伟", note="同意",
                                     home=self.home, now=_now(1))
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["approved_by"], "张伟")
        self.assertRegex(approved["applied_change_id"], r"^APL-\d{8}-\d{4}$")
        self.assertEqual(len(approved["history"]), 1)
        applied = [json.loads(line) for line in
                   (self.home / "proposals" / "applied.jsonl").read_text(
                       encoding="utf-8").splitlines()]
        self.assertEqual(applied[0]["proposal_id"], proposal["proposal_id"])
        self.assertEqual(applied[0]["kind"], "apply")
        self.assertEqual(applied[0]["rollback_plan"], "恢复上一版配置并复测")

    def test_approve_requires_approver(self) -> None:
        proposal = self._new()
        with self.assertRaises(proposals.ProposalError):
            proposals.approve(proposal["proposal_id"], by="", home=self.home,
                              now=_now(1))

    def test_reject(self) -> None:
        proposal = self._new()
        rejected = proposals.reject(proposal["proposal_id"], by="李雷", note="证据不够",
                                    home=self.home, now=_now(1))
        self.assertEqual(rejected["status"], "rejected")

    def test_rollback(self) -> None:
        proposal = self._new()
        proposals.approve(proposal["proposal_id"], by="张伟", home=self.home,
                          now=_now(1))
        rolled = proposals.rollback(proposal["proposal_id"], by="张伟", note="回滚演练",
                                    home=self.home, now=_now(2))
        self.assertEqual(rolled["status"], "rolled_back")
        rows = [json.loads(line) for line in
                (self.home / "proposals" / "applied.jsonl").read_text(
                    encoding="utf-8").splitlines()]
        self.assertEqual([row["kind"] for row in rows], ["apply", "rollback"])
        self.assertEqual(rows[1]["rollback_of"], rolled["applied_change_id"])

    def test_verify_marks_verified_when_target_met(self) -> None:
        proposal = self._new()
        proposals.approve(proposal["proposal_id"], by="张伟", home=self.home,
                          now=_now(1))
        fx.export(self.home, [fx.make_run(
            "RUN-20261201-0001", _now(2),
            [fx.metric("M1-02", 0.56, light="green", ci=(0.51, 0.61))])])
        outcome = proposals.verify(proposal["proposal_id"], home=self.home, now=_now(3))
        self.assertEqual(outcome["action"], "verified")
        self.assertEqual(outcome["proposal"]["status"], "verified")
        self.assertEqual(outcome["effect"]["before"], None)  # 没有生效前快照
        self.assertTrue(outcome["effect"]["met"])
        rows = [json.loads(line) for line in
                (self.home / "proposals" / "applied.jsonl").read_text(
                    encoding="utf-8").splitlines()]
        self.assertEqual([row["kind"] for row in rows], ["apply", "verify"])
        self.assertEqual(rows[-1]["status"], "verified")

    def test_verify_falsifies_after_deadline(self) -> None:
        proposal = proposals.draft(
            fx.proposal_payload(deadline=(date.today() + timedelta(days=5)).isoformat()),
            home=self.home, now=_now())
        proposals.approve(proposal["proposal_id"], by="张伟", home=self.home,
                          now=_now(1))
        fx.export(self.home, [fx.make_run(
            "RUN-20261201-0001", _now(2),
            [fx.metric("M1-02", 0.50, light="red", ci=(0.45, 0.55))])])
        outcome = proposals.verify(proposal["proposal_id"], home=self.home, now=_now(7))
        self.assertEqual(outcome["action"], "falsified")
        self.assertEqual(outcome["proposal"]["status"], "falsified")
        self.assertFalse(outcome["effect"]["met"])
        rows = [json.loads(line) for line in
                (self.home / "proposals" / "applied.jsonl").read_text(
                    encoding="utf-8").splitlines()]
        self.assertEqual([row["kind"] for row in rows], ["apply", "verify"])
        self.assertEqual(rows[-1]["status"], "falsified")

    def test_check_due_and_decisions(self) -> None:
        proposal = self._new()
        proposals.approve(proposal["proposal_id"], by="张伟", home=self.home,
                          now=_now(1))
        due = proposals.check_due(home=self.home, now=_now(2))
        self.assertEqual(due["counts"]["waiting"], 1)
        actions = [row["action"] for row in proposals.decisions(home=self.home)]
        self.assertEqual(actions, ["approve", "draft"])

    def test_stats_counts_pending(self) -> None:
        self._new()
        stats = proposals.stats(home=self.home)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["by_status"], {"pending": 1})


if __name__ == "__main__":
    unittest.main()
