from openkb_eval.core.registry import default_registry
from openkb_eval.metric_driver.pipeline_bridge import CODE_DATASET, PHASE1_SKELETON_CODES
from openkb_eval.probes.capability import METRIC_CATALOG


def test_capability_catalog_has_all_36_authoritative_metric_codes() -> None:
    codes = {entry.code for entry in default_registry().entries}
    capability_codes = {spec.mid for spec in METRIC_CATALOG}
    assert len(codes) == 36
    assert capability_codes == codes
    assert len(METRIC_CATALOG) == 36
    assert not {code for code in capability_codes if code.startswith("M") or code.startswith("P-")}


def test_only_mia_research_metric_is_the_phase1_empty_skeleton() -> None:
    codes = {entry.code for entry in default_registry().entries}
    assert codes - set(CODE_DATASET) == {"mia_defense_auc"}
    assert PHASE1_SKELETON_CODES == {"mia_defense_auc"}
