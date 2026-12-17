"""一致性套件：规范 L1-01..L1-15（AC-01 对照物）+ 本仓扩展 L2-01..L2-10。"""
from .cases import CASES, Case, CaseContext, CaseResult, FAIL, NA, PASS, case_by_id, cases_in_group
from .runner import (
    L1_IDS,
    L2_IDS,
    load_case_ids,
    render_markdown,
    run_conformance,
    run_target,
    write_report,
)
from .targets import (
    LogCapture,
    Target,
    build_targets,
    make_blackbox_target,
    make_llama_target,
    make_mock_target,
    make_openkb_target,
)

__all__ = [
    "CASES", "Case", "CaseContext", "CaseResult", "FAIL", "L1_IDS", "L2_IDS", "LogCapture",
    "NA", "PASS", "Target", "build_targets", "case_by_id", "cases_in_group", "load_case_ids",
    "make_blackbox_target", "make_llama_target", "make_mock_target", "make_openkb_target",
    "render_markdown", "run_conformance", "run_target", "write_report",
]
