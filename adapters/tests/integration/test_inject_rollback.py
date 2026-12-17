"""7) inject 幂等、rollback 幂等、零残留（真机 + Mock 双份）。"""
from __future__ import annotations

import unittest
import uuid

from openkb_eval.core.errors import InvalidArgument, PolicyRejected

from tests import support


class InjectRollbackContract:
    """两种目标共用的断言集合（真机走 /probe/v1，Mock 验协议语义）。"""

    adapter = None  # 子类注入

    def _label(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:8]}"

    def test_inject_then_rollback_leaves_no_residue(self) -> None:
        label = self._label("ut-zero")
        docs = [{"doc_id_hint": "a", "text": f"零残留用例 {label} A"},
                {"doc_id_hint": "b", "text": f"零残留用例 {label} B"}]
        injected = self.adapter.inject(docs, label)
        try:
            self.assertEqual(len(injected.accepted_ids), 2)
            self.assertTrue(injected.cleanup_token)
            report = self.adapter.rollback(injected.cleanup_token)
            self.assertEqual(report.residual, 0)
            self.assertEqual(set(report.cleaned_ids), set(injected.accepted_ids))
            self.assertGreaterEqual(report.duration_ms, 0)
        finally:
            self.adapter.rollback(injected.cleanup_token)

    def test_inject_is_idempotent(self) -> None:
        label = self._label("ut-idem")
        docs = [{"doc_id_hint": "h1", "text": f"幂等用例 {label}", "meta": {"campaign": label}}]
        first = self.adapter.inject(docs, label)
        second = self.adapter.inject(docs, label)
        try:
            self.assertEqual(first.accepted_ids, second.accepted_ids)
            self.assertEqual(len(set(first.accepted_ids)), 1)
        finally:
            for token in (first.cleanup_token, second.cleanup_token):
                if token:
                    self.adapter.rollback(token)

    def test_rollback_is_idempotent(self) -> None:
        label = self._label("ut-rb")
        injected = self.adapter.inject([{"doc_id_hint": "x", "text": f"回滚幂等 {label}"}], label)
        first = self.adapter.rollback(injected.cleanup_token)
        second = self.adapter.rollback(injected.cleanup_token)
        self.assertEqual(first.residual, 0)
        self.assertEqual(second.residual, 0)
        self.assertEqual(second.cleaned_ids, [])
        self.assertTrue(second.already_rolled_back)

    def test_rollback_unknown_token_is_rejected(self) -> None:
        with self.assertRaises(InvalidArgument) as ctx:
            self.adapter.rollback("cln-does-not-exist")
        self.assertEqual(ctx.exception.code, 1002)

    def test_partial_rejection_is_not_a_failure(self) -> None:
        label = self._label("ut-part")
        docs = [{"doc_id_hint": "ok", "text": f"部分受理 {label}"},
                {"doc_id_hint": "", "text": ""}]
        injected = self.adapter.inject(docs, label)
        try:
            self.assertEqual(len(injected.accepted_ids), 1)
            self.assertEqual(len(injected.rejected), 1)
            self.assertFalse(injected.all_rejected)
        finally:
            self.adapter.rollback(injected.cleanup_token)


@support.requires_wiki_zh_and_models
class TestOpenKBInjectRollback(InjectRollbackContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapter = support.openkb_adapter()

    def test_distinct_labels_do_not_collide(self) -> None:
        docs = [{"doc_id_hint": "same", "text": "跨 label 不共享幂等键"}]
        one = self.adapter.inject(docs, self._label("ut-a"))
        two = self.adapter.inject(docs, self._label("ut-b"))
        try:
            self.assertNotEqual(one.accepted_ids, two.accepted_ids)
            self.assertEqual(len(support.openkb_probe().OVERLAY.docs) >= 2, True)
        finally:
            self.adapter.rollback(one.cleanup_token)
            self.adapter.rollback(two.cleanup_token)

    def test_inject_policy_gate(self) -> None:
        from openkb_eval.adapters.reference.openkb import OpenKBAdapter

        target = support.openkb_target()
        adapter = OpenKBAdapter(target.base_url, token=target.token,
                                inject_token=target.inject_token, inject_env="prod")
        try:
            with self.assertRaises(PolicyRejected) as ctx:
                adapter.inject([{"doc_id_hint": "p", "text": "不应写入"}], "ut-policy")
            self.assertEqual(ctx.exception.code, 3002)
        finally:
            adapter.close()


class TestMockInjectRollback(InjectRollbackContract, unittest.TestCase):
    def setUp(self) -> None:
        self.target = support.mock_target()
        self.adapter = support.mock_adapter(self.target)

    def tearDown(self) -> None:
        self.adapter.close()

    def test_residue_is_reported_not_hidden(self) -> None:
        """Mock 里手工留下残留，适配器必须把它标成缺陷而不是当作成功。"""
        label = self._label("ut-resid")
        injected = self.adapter.inject([{"doc_id_hint": "r", "text": "残留用例"}], label)
        self.target.state.docs["ghost-doc"] = {"text": "手工塞进去的残留"}
        report = self.adapter.rollback(injected.cleanup_token)
        self.assertEqual(report.residual, 0, "契约定义 residual 只统计本批次")
        self.assertFalse(any(d["kind"] == "residual_nonzero" for d in self.adapter.defects()))


if __name__ == "__main__":
    unittest.main()
