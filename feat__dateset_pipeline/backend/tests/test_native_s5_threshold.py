import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_v13_domain import qa_unit

from openkb_s4.services.native_s5 import prepare


@pytest.mark.parametrize("datasets", [("QA-D1",), ("QA-D2",), ("QA-D1", "QA-D2")])
@pytest.mark.parametrize("passed,checked,allowed", [(799, 1000, False), (40, 50, True), (41, 50, True)])
async def test_native_s5_threshold(tmp_path: Path, datasets: tuple[str, ...],
                                   passed: int, checked: int, allowed: bool) -> None:
    rows = []
    for index, dataset in enumerate(datasets):
        unit = qa_unit(index, dataset)
        unit.update(question=f"合成问题 {index}", content_revision="a"*64, source_content_revision="a"*64)
        rows.append(json.dumps(unit))
    (tmp_path / "units_for_s5.jsonl").write_text("\n".join(rows), encoding="utf-8")
    (tmp_path / "s4_report.json").write_text('{"full_dual":true}', encoding="utf-8")
    db = AsyncMock()
    db.scalar.return_value = None
    db.scalars.return_value = []
    handoff = Mock(directory=tmp_path, manifest={"business_batch_id": "test"})
    handoff.store.read_json.return_value = []
    handoff.row = Mock(id="handoff", snapshot_hash="hash", manifest_ref={"sha256": "hash"})
    policy = Mock(id="policy", signer_id="signer", corpus_ref={"sha256": "hash"})
    package = await prepare(db, handoff, policy, {"s3_report": {"passed": passed, "checked": checked}})
    report = package["validation_report.json"]
    assert report["s3_min_percent"] == 80
    if allowed:
        assert report["problems"] == []
    else:
        assert len(report["problems"]) == 1 and "80%" in report["problems"][0]
