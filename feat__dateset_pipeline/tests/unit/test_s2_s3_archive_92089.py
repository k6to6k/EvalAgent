"""S3 独立诊断 ZIP 归档与进度登记回归（需求 92089）：零模型调用。

校验：归档 ZIP 与登记 sha 一致且含完整 15 对请求/result；摘要核对五项全真；
诊断状态保持（accepted=false、完整双验未完成）；历史候选零改动（git 断言）。
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ZIP = REPO / "data/s3_handover/validator_materials/D3_D4_independent_20261116.zip"
REG = (
    REPO
    / "data/s2_integration/qad3_d4_s3_feedback_20261115/s3_independent_diagnostic_20261116_registration.json"
)
CONCLUSIONS_91906 = REG.parent / "s3_review_conclusions.json"


# ① 归档 ZIP 完整：sha 与登记一致；内含 15 对 response/result 与清单
def test_archive_zip_verbatim_and_complete() -> None:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    assert hashlib.sha256(ZIP.read_bytes()).hexdigest() == reg["archived_zip"]["sha256"]
    with zipfile.ZipFile(ZIP) as zf:
        names = zf.namelist()
        assert sum(1 for n in names if n.endswith("_response.txt")) == 15
        assert sum(1 for n in names if n.endswith("_result.json")) == 15
        for must in (
            "diagnostic_summary.json",
            "SHA256_manifest.json",
            "回传说明.md",
            "source.json",
        ):
            assert must in names
        diag = json.loads(zf.read("diagnostic_summary.json"))
        src = json.loads(zf.read("source.json"))
    assert diag["new_requests"] == 15 and diag["all_behavior_matched"] is True
    assert diag["formal_accepted"] is False and src["accepted"] is False


# ② 摘要核对五项全真（登记与 ZIP 内实际数据一致，非转抄）
def test_summary_checks_all_true() -> None:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    checks = {c["claim"]: c["verified"] for c in reg["summary_check"]["checks"]}
    assert len(checks) == 5 and all(checks.values())
    assert reg["verification_model"]  # 独立验证模型在册
    # 逐项与 ZIP 内 diagnostic_summary 重算对照
    with zipfile.ZipFile(ZIP) as zf:
        items = json.loads(zf.read("diagnostic_summary.json"))["items"]
    d3_ablation = [
        i for i in items if i["case_id"].startswith("QAD3") and i["mode"] in ("only_a", "only_b")
    ]
    assert len(d3_ablation) == 6 and all(not i["answerable"] for i in d3_ablation)
    d4_missing = [
        i for i in items if i["case_id"].startswith("QAD4") and i["mode"] == "missing_version"
    ]
    assert len(d4_missing) == 3 and all(not i["answerable"] for i in d4_missing)


# ③ 诊断状态保持：accepted=false、完整双验未完成、NLI 异常不改候选
def test_diagnostic_status_preserved() -> None:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    s = reg["status_update"]
    assert s["accepted"] is False and s["complete_dual_verification"] is False
    assert "NLI" in s["nli_anomaly"] and "不因 NLI 异常修改" in s["nli_anomaly"]
    assert reg["model_calls_by_s2"] == 0 and reg["rerun"] is False
    assert reg["historic_candidates_modified"] is False
    assert (
        "s3_review_conclusions.json" in s["previous_record"] and "保持不动" in s["previous_record"]
    )


# ④ 历史候选与 91906 登记零改动（git 断言）
def test_historic_candidates_untouched() -> None:
    import subprocess

    paths = [
        "data/s2_integration/qad3_selected4_real_run",
        "data/s2_integration/qad4_offline_run_20261115",
        "data/s2_integration/qad4_offline_pairs_20261115",
        "data/s2_integration/qad3_d4_s3_feedback_20261115/s3_review_conclusions.json",
    ]
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *paths], cwd=REPO, capture_output=True, text=True
    ).stdout.strip()
    assert status == "", status
    # 91906 结论文件仍为 7 条 accepted=false（未被本轮改动语义）
    c = json.loads(CONCLUSIONS_91906.read_text(encoding="utf-8"))
    assert len(c["conclusions"]) == 7 and all(x["accepted"] is False for x in c["conclusions"])
