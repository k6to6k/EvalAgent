import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from quality_12 import check_suite, public_docs  # noqa: E402


def test_structural_documentation_gate(tmp_path):
    root = tmp_path / "probes"
    root.mkdir()
    (root / "example.py").write_text(
        "def visible():\n    def inner(): pass\n    return inner\ndef _private(): pass\n",
        encoding="utf8",
    )
    audit = public_docs(tmp_path)
    assert audit["total"] == 1 and audit["percent"] == 0
    assert "Example" in audit["missing"][0]


@pytest.mark.parametrize("bad", ["<skipped/>", "<failure/>", "<error/>"])
def test_no_false_pass_for_nonexecuted_contract(tmp_path, bad):
    xml = tmp_path / "suite.xml"
    rows = [f'<testcase name="test_l1_{n:02d}_contract"></testcase>' for n in range(1, 16)]
    for invalid in [
        rows[:-1],
        rows + [rows[0]],
        [rows[0].replace("</testcase>", bad + "</testcase>"), *rows[1:]],
    ]:
        xml.write_text("<testsuite>" + "".join(invalid) + "</testsuite>", encoding="utf8")
        with pytest.raises(ValueError):
            check_suite(xml)
