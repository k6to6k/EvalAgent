"""92486：D5 复核交接包与九次评审回传归档回归（零模型调用；材料零改动）。"""

import hashlib
import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VM = REPO / "data/s3_handover/validator_materials"
Z1 = VM / "D5_v2_复核交接包_20261117.zip"
Z2 = VM / "D5_九次评审完整回传_20261117.zip"
REG = (
    REPO
    / "data/s2_integration/qad3_d4_s3_feedback_20261115/d5_review_returns_20261117_registration.json"
)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ① 归档 ZIP 与登记 sha 一致；内层清单指纹复算通过
def test_archives_verbatim_and_manifests() -> None:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    by_path = {a["path"]: a for a in reg["archived_zips"]}
    assert _sha(Z1) == by_path[f"data/s3_handover/validator_materials/{Z1.name}"]["sha256"]
    assert _sha(Z2) == by_path[f"data/s3_handover/validator_materials/{Z2.name}"]["sha256"]
    import zipfile

    with zipfile.ZipFile(Z1) as z:
        inner = {
            n: hashlib.sha256(z.read(n)).hexdigest()
            for n in (
                "D5-review-selfcontained-20261115.zip",
                "D5_v2_R1-R7复核与诊断安排_20261117.md",
            )
        }
        assert inner["D5-review-selfcontained-20261115.zip"].startswith("664bf221")
        assert inner["D5_v2_R1-R7复核与诊断安排_20261117.md"].startswith("604999dd")
    with zipfile.ZipFile(Z2) as z:
        man = json.loads(z.read("results/MANIFEST.json"))
        for name, dig in man.items():
            assert hashlib.sha256(z.read(f"results/{name}")).hexdigest() == dig, name
        assert sum(1 for n in z.namelist() if n.endswith("_response.txt")) == 9
        assert sum(1 for n in z.namelist() if n.endswith("_result.json")) == 9
        assert reg["manifest_check"]["复核交接包"]["missing_items"] == []
    assert reg["manifest_check"]["九次评审回传"]["missing_items"] == []


# ② 进度登记：R1–R7 复核完成、独立诊断九次已行、NLI 未执行、正式未接受
def test_progress_registration() -> None:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    p = reg["progress_d5"]
    assert "R1-R7 复核" in p and "已完成" in p["R1-R7 复核"]
    assert "覆盖判断符合本组预期" in p["独立模型诊断"]
    for kw in ("年假补偿被误判为矛盾", "拆分不足", "引文不精确"):  # 三项偏差如实登记
        assert kw in p["独立模型诊断"] or kw in json.dumps(p, ensure_ascii=False)
    assert "专用 NLI" in p and "未执行" in p["专用 NLI"]
    assert "formal_accepted=false" in p["专用 NLI"] or "accepted=false" in p["专用 NLI"]
    assert reg["materials_labels_candidates_modified"] is False  # 材料/标签/候选零改动
    assert reg["model_calls_by_s2"] == 0 and reg["rerun"] is False
    assert reg["handover_package_repacked"] is False  # 未重打交接包
    # summary 与登记口径一致（9 次/11252/accepted=false/local_nli 未执行）
    import zipfile

    with zipfile.ZipFile(Z2) as z:
        s = json.loads(z.read("results/summary.json"))
    assert s["requests"] == 9 and s["accepted"] is False and s["local_nli_executed"] is False
    assert "11252" in p["独立模型诊断"]


# ③ D5 材料/候选零改动（git 断言）
def test_d5_materials_untouched() -> None:
    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "data/s2_integration/qad5_offline_samples_20261115",
            "data/s2_integration/qad5_offline_run_20261115",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status == "", status
