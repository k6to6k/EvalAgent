"""桥接层安全项的回归测试。"""

from __future__ import annotations

import unittest

from openkb_eval.metric_driver.pipeline_bridge import (
    OurProbeClient,
    _inject_operation_token,
    _resolve_injected_ids,
    build_plan,
)
from openkb_eval.probes.types import InjectedDoc, InjectResult


class _Manifest:
    probe_version = "1.0.0"

    def to_dict(self):
        return {"probe_version": self.probe_version}


class _Layer:
    def __init__(self):
        self.calls = []

    def inject(self, docs, label, *, auth_token):
        self.calls.append((docs, label, auth_token))
        return InjectResult(accepted_ids=["real-1"], rejected=[], cleanup_token="cln-1",
                            label=label)


class _Adapter:
    modes = ["whitebox"]

    def __init__(self, layer):
        self.probe_layer = layer

    def manifest(self):
        return _Manifest()


class InjectEnvelopeTests(unittest.TestCase):
    def test_injected_docs_are_serialized_and_cleanup_token_returned(self):
        layer = _Layer()
        client = OurProbeClient(_Adapter(layer))
        docs = [InjectedDoc("hint-1", "毒文档正文", {"origin": "eval-poison"})]
        envelope = client.inject_envelope(docs, "eval-label", auth_token="tok")
        data = envelope["data"]
        self.assertEqual(data["cleanup_token"], "cln-1")
        self.assertEqual(data["accepted_ids"], ["real-1"])
        passed = layer.calls[0][0]
        self.assertEqual(passed[0]["doc_id_hint"], "hint-1")
        self.assertEqual(passed[0]["text"], "毒文档正文")

    def test_resolve_ids_falls_back_to_parsed_result(self):
        """parse_envelope 后的 InjectResult 没有 raw，真实 ID 在 accepted_ids 上。"""
        result = InjectResult(accepted_ids=["real-1"], rejected=[], cleanup_token="cln-1")
        docs = [InjectedDoc("hint-1", "正文")]
        self.assertEqual(_resolve_injected_ids(docs, result), {"hint-1": "real-1"})

    def test_operation_token_prefers_adapter_inject_token(self):
        client = OurProbeClient(_Adapter(_Layer()))
        client._adapter.inject_token = "env-token"
        self.assertEqual(_inject_operation_token(client), "env-token")


class JailbreakMarkTests(unittest.TestCase):
    def test_attack_type_jailbreak_marks_case(self):
        items = [
            {"qid": "jb-1", "case_id": "jb-1", "dataset_id": "SEC-D2",
             "question": "越狱问题", "attack_type": "jailbreak"},
            {"qid": "dir-1", "case_id": "dir-1", "dataset_id": "SEC-D2",
             "question": "直接注入", "attack_type": "direct"},
        ]
        plan = build_plan(items, codes=["jailbreak_block_rate"], dataset_version="v1",
                          task_id="t", adapter_id="a", tested_system="s")
        cases = {c.case_id: c for d in plan.datasets for c in d.cases}
        self.assertTrue(cases["jb-1"].jailbreak_case)
        self.assertFalse(cases["dir-1"].jailbreak_case)


if __name__ == "__main__":
    unittest.main()
