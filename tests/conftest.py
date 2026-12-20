"""pytest 公共夹具。

包导入由 ``pyproject [tool.pytest.ini_options] pythonpath = ["src"]`` 保证
（等价于安装态 ``pip install -e .``），这里**不再手工修改 sys.path**。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture(scope="session")
def fixtures_dir(project_root: Path) -> Path:
    return project_root / "fixtures"


@pytest.fixture(scope="session")
def rules_dir(project_root: Path) -> Path:
    return project_root / "config" / "rules"


@pytest.fixture(scope="session")
def scenario_raw(fixtures_dir: Path) -> dict[str, Any]:
    path = fixtures_dir / "scenario_cross_domain_recall.yaml"
    data: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "场景 fixture 根节点必须是对象"
    return data


@pytest.fixture
def scenario(scenario_raw: dict[str, Any]) -> dict[str, Any]:
    """每个用例拿到独立副本，避免用例之间互相污染。"""
    return copy.deepcopy(scenario_raw)


@pytest.fixture(scope="session")
def rules_path(rules_dir: Path) -> Path:
    return rules_dir / "example_rules.yaml"
