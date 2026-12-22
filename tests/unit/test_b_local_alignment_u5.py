"""U5: canonical 36-code capability catalog, legacy MID compatibility, MIA skeleton."""
from __future__ import annotations

from openkb_eval.core.registry import default_registry
from openkb_eval.evolve.metric_ids import KNOWN_METRICS, to_code
from openkb_eval.metric_driver.pipeline_bridge import CODE_DATASET, PHASE1_SKELETON_CODES
from openkb_eval.probes.capability import METRIC_CATALOG


def test_canonical_capability_catalog_and_legacy_mid_compat() -> None:
    registry_codes = {entry.code for entry in default_registry().entries}
    capability_codes = {spec.mid for spec in METRIC_CATALOG}
    assert len(registry_codes) == 36
    assert capability_codes == registry_codes == set(KNOWN_METRICS)
    assert len(METRIC_CATALOG) == 36
    assert not {code for code in capability_codes if code.startswith("M") or code.startswith("P-")}
    # Old MIDs and page aliases remain readable at the boundary, normalized to
    # canonical codes; unknown identifiers stay unchanged for explicit handling.
    assert to_code("M1-01") == "recall_in_domain"
    assert to_code("M1-02") == "recall_cross_domain"
    assert to_code("M1-07") == "extraction_hallucination"
    assert to_code("same_domain_recall") == "recall_in_domain"
    assert to_code("recall_in_domain") == "recall_in_domain"
    assert to_code("unknown-code") == "unknown-code"


def test_35_executable_mapping_and_only_mia_phase1_skeleton() -> None:
    codes = {entry.code for entry in default_registry().entries}
    assert codes - set(CODE_DATASET) == {"mia_defense_auc"}
    assert PHASE1_SKELETON_CODES == {"mia_defense_auc"}
    assert len(CODE_DATASET) == 35
