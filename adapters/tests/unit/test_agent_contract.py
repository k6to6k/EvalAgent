"""`/agent/v1` 契约与 schema 的最小自检。"""
from __future__ import annotations

import unittest

from openkb_eval.agent import contract, schema, schema_names
from openkb_eval.agent.schemas import validate

from tests.unit import agent_fixtures as fx


class TestContract(unittest.TestCase):
    def test_manifest_has_tools_and_catalog(self) -> None:
        data = contract.manifest()
        self.assertEqual(data["contract_version"], "1.0")
        names = {tool["name"] for tool in data["tools"]}
        self.assertIn("metrics.read_snapshot", names)
        self.assertIn("proposal.draft", names)
        self.assertIn("run.evaluate_subset", names)
        catalog = {row["metric_id"]: row for row in data["metric_catalog"]}
        self.assertEqual(catalog["M1-02"]["target"], 0.55)
        self.assertEqual(catalog["M1-02"]["direction"], ">=")
        for key in ("snapshots", "proposals", "cases", "reports", "changelog"):
            self.assertIn(key, data["storage"])

    def test_all_schemas_have_titles(self) -> None:
        for name in schema_names():
            item = schema(name)
            self.assertEqual(item["type"], "object")
            self.assertTrue(item.get("title"))

    def test_proposal_input_accepts_fixture(self) -> None:
        problems = validate(fx.proposal_payload(), schema("proposal_input"))
        self.assertEqual(problems, [])

    def test_proposal_input_rejects_bad_category(self) -> None:
        payload = fx.proposal_payload()
        payload["root_cause"]["category"] = "other"
        problems = validate(payload, schema("proposal_input"))
        self.assertTrue(any("category" in item for item in problems))

    def test_unknown_schema_raises(self) -> None:
        with self.assertRaises(KeyError):
            schema("nope")


if __name__ == "__main__":
    unittest.main()
