"""确认源码示例与安装包默认示例保持一致。"""

from pathlib import Path

import pytest

from openkb_eval.evolve import demo


@pytest.mark.parametrize(
    ("default_path", "source_path"),
    [
        (demo.DEFAULT_RULES, Path("config/rules/example_rules.yaml")),
        (demo.DEFAULT_SCENARIO, Path("fixtures/scenario_cross_domain_recall.yaml")),
    ],
)
def test_demo_default_matches_packaged_example(
    project_root: Path, default_path: Path, source_path: Path
) -> None:
    source = project_root / source_path
    packaged = Path(demo.__file__).resolve().with_name("demo_defaults") / source.name

    assert default_path == source
    # Git checkout may use different line endings for the two copies.
    assert packaged.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
