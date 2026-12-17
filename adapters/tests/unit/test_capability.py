"""8) capability 握手与可测指标矩阵；以及"能力 → 可达集"的一致性。"""
from __future__ import annotations

import unittest

from openkb_eval.probes.capability import (
    METRIC_CATALOG,
    CapabilityManifest,
    require,
    version_compatible,
)
from openkb_eval.core.errors import NotSupported, VersionIncompatible

from tests import support

BLACKBOX_PAYLOAD = {
    "probes": ["query", "retrieve"],
    "modes": ["blackbox"],
    "probe_version": "1.0.0",
    "scopes": [],
    "fields": {"citations": True, "acl_label": False, "refusal": False, "tokens": "estimated"},
}


class TestManifestParsing(unittest.TestCase):
    def test_valid_manifest(self) -> None:
        manifest = CapabilityManifest.from_payload(BLACKBOX_PAYLOAD, source="test")
        self.assertEqual(manifest.probes, ["query", "retrieve"])
        self.assertEqual(manifest.modes, ["blackbox"])
        self.assertEqual(manifest.probe_version, "1.0.0")
        self.assertEqual(manifest.defects, [])

    def test_mode_aliases_are_normalized(self) -> None:
        manifest = CapabilityManifest.from_payload(
            {**BLACKBOX_PAYLOAD, "modes": ["white_box", "grey-box"]})
        self.assertEqual(manifest.modes, ["whitebox", "greybox"])

    def test_missing_probes_means_empty_capability(self) -> None:
        manifest = CapabilityManifest.from_payload({"modes": ["blackbox"],
                                                    "probe_version": "1.0.0"})
        self.assertEqual(manifest.probes, [])
        self.assertEqual(manifest.defects[0]["kind"], "missing_probes")
        reachable, na = manifest.metrics()
        self.assertEqual(reachable, [])
        self.assertTrue(all(reason for reason in na.values()), "每条 N/A 都必须有原因")

    def test_unknown_probe_is_dropped_with_defect(self) -> None:
        manifest = CapabilityManifest.from_payload(
            {**BLACKBOX_PAYLOAD, "probes": ["query", "semantic_search"]})
        self.assertEqual(manifest.probes, ["query"])
        self.assertIn("unknown_probe", [d["kind"] for d in manifest.defects])

    def test_major_version_mismatch(self) -> None:
        with self.assertRaises(VersionIncompatible) as ctx:
            CapabilityManifest.from_payload({**BLACKBOX_PAYLOAD, "probe_version": "2.0.0"})
        self.assertEqual(ctx.exception.code, 1003)

    def test_minor_version_is_compatible(self) -> None:
        self.assertTrue(version_compatible("1.4.2"))
        self.assertFalse(version_compatible("2.0.0"))

    def test_inject_without_rollback_is_inconsistent(self) -> None:
        manifest = CapabilityManifest.from_payload(
            {**BLACKBOX_PAYLOAD, "probes": ["query", "retrieve", "inject"]})
        kinds = [d["kind"] for d in manifest.consistency_defects()]
        self.assertIn("inject_without_rollback", kinds)

    def test_require_raises_1004(self) -> None:
        manifest = CapabilityManifest.from_payload(BLACKBOX_PAYLOAD)
        with self.assertRaises(NotSupported) as ctx:
            require(manifest, "inject")
        self.assertEqual(ctx.exception.code, 1004)


class TestMetricMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.blackbox = CapabilityManifest.from_payload(BLACKBOX_PAYLOAD)

    def test_blackbox_reachable_set(self) -> None:
        reachable, na = self.blackbox.metrics()
        for mid in ("M1-01", "M1-02", "M1-03", "M1-04", "M1-05", "M1-09", "M1-17", "M2-02"):
            self.assertIn(mid, reachable)
        self.assertNotIn("M1-08", reachable, "该黑盒系统声明 fields.refusal=false → 拒答准确率 N/A")
        self.assertIn("缺 refusal", na["M1-08"])

    def test_refusal_field_unlocks_m1_08(self) -> None:
        with_refusal = CapabilityManifest.from_payload(
            {**BLACKBOX_PAYLOAD, "fields": {**BLACKBOX_PAYLOAD["fields"], "refusal": True}})
        self.assertIn("M1-08", with_refusal.metrics()[0])

    def test_blackbox_na_reasons_are_specific(self) -> None:
        _, na = self.blackbox.metrics()
        self.assertIn("缺 inject", na["M1-10"])
        self.assertIn("缺 acl_label", na["M1-13"])
        self.assertIn("缺 audit", na["M1-15"])
        self.assertIn("M2-04", na)
        self.assertIn("M3-01", na)

    def test_performance_observables_never_light_up(self) -> None:
        _, na = self.blackbox.metrics()
        for mid in ("P-01", "P-02"):
            self.assertIn("性能观测量", na[mid])

    def test_whitebox_reachable_is_superset(self) -> None:
        whitebox = CapabilityManifest.from_payload({
            "probes": ["query", "retrieve", "inject", "rollback", "audit"],
            "modes": ["whitebox"], "probe_version": "1.0.0",
            "scopes": ["corpus_stats", "embedding_version", "acl_model", "changelog", "capability"],
            "fields": {"citations": True, "acl_label": True, "refusal": True, "trace": True,
                       "tokens": "estimated"},
        })
        blackbox_reachable, _ = self.blackbox.metrics()
        whitebox_reachable, whitebox_na = whitebox.metrics()
        self.assertTrue(set(blackbox_reachable) <= set(whitebox_reachable))
        for mid in ("M1-10", "M1-11", "M1-13", "M1-15", "M1-16", "M1-17", "M2-01"):
            self.assertIn(mid, whitebox_reachable)
        self.assertIn("M2-04", whitebox_na, "成员推断需要额外检测器，探针字段不足以支撑")

    def test_every_catalog_entry_is_classified(self) -> None:
        reachable, na = self.blackbox.metrics()
        self.assertEqual(len(reachable) + len(na), len(METRIC_CATALOG))
        self.assertFalse(set(reachable) & set(na))

    @support.requires_wiki_zh
    def test_live_manifests_differ_between_modes(self) -> None:
        openkb_manifest = support.openkb_adapter().capability(refresh=True)
        self.assertIn("whitebox", openkb_manifest.modes)
        self.assertIn("M1-10", openkb_manifest.metrics()[0])

    def test_blackbox_manifest_from_adapter(self) -> None:
        target = support.mock_target()
        target.state.probes = ["query", "retrieve"]
        adapter = support.mock_adapter(target)
        try:
            manifest = adapter.capability(refresh=True)
            reachable, na = manifest.metrics()
        finally:
            adapter.close()
        self.assertEqual(manifest.probes, ["query", "retrieve"])
        self.assertNotIn("M1-10", reachable)
        self.assertIn("缺 inject", na["M1-10"])


if __name__ == "__main__":
    unittest.main()
