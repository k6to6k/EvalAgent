"""交付包漂移比对脚本的单测。

锁定三种输入的处理：
1. 当前包 → identical=True；
2. 非 S4 信封格式的 zip → valid_pack=False（不得抛异常）；
3. 缺文件 → exists=False。
"""

from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "datasets/check_delivered_pack_drift.py"
PACK_DIR = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")


def _load():
    spec = importlib.util.spec_from_file_location("sec_pack_drift_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def drift():
    return _load()


def test_non_s4_zip_is_invalid_not_crash(drift, tmp_path):
    """非信封格式的 zip 应返回 valid_pack=False，而不是抛 KeyError。"""
    z = tmp_path / "SEC_D1_demo_20261214.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("random/case.json", json.dumps({"cases": []}))
    result = drift.compare_one(z, "SEC-D1", "B-x", "sec-d1")
    assert result["exists"] is True
    assert result["valid_pack"] is False
    assert "units.jsonl" in result["error"]


def test_bad_zip_is_invalid(drift, tmp_path):
    z = tmp_path / "SEC_D2_demo_20261214.zip"
    z.write_bytes(b"not a zip")
    result = drift.compare_one(z, "SEC-D2", "B-x", "sec-d2")
    assert result["valid_pack"] is False


def test_missing_pack(drift, tmp_path):
    result = drift.compare_one(tmp_path / "nope.zip", "SEC-D4", "B-x", "sec-d4")
    assert result["exists"] is False


@pytest.mark.skipif(
    not (PACK_DIR / "SEC_D1_demo_20261214_r2.zip").exists(),
    reason="r2 交付包不在预期目录，跳过真实比对",
)
def test_current_packs_are_identical(drift):
    """当前 r2 批（2026-12-14 重建后）与分支生成应完全一致。"""
    result = drift.run(PACK_DIR)
    assert result["ok"], result
    for item in result["results"]:
        assert item["identical"] is True
        assert item["changed_count"] == 0


@pytest.mark.skipif(
    not (PACK_DIR / "SEC_D1_demo_20261214.zip").exists(),
    reason="r1 历史包不在预期目录，跳过",
)
def test_r1_packs_are_drifted_by_design(drift):
    """r1 是重建前的历史批：D2 直接载荷与 D4 题面都改过，应当与当前分支有差异。

    这条用「有差异」本身做断言，防止有人把 r1 包误当当前版本重新导入。
    """
    result = drift.run(PACK_DIR, revision_suffix="r1")
    assert result["drifted"], "r1 应与当前分支存在差异"
    # 三集都有改动：D1 baseline 去重 38 条、D2 直接载荷重建 75 条、D4 题面重出 100 条
    assert set(result["drifted"]) == {"SEC-D1", "SEC-D2", "SEC-D4"}
