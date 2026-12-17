"""SEC → S4 交付打包器的单测。

锁定三件事：
1. `deterministic=True` 时同数据重复打包 sha256 不变（交付对账可复现）；
2. `--split-datasets` 三集独立成批，包里只有本集 unit，批次号/修订号按约定；
3. 缺集或混入未约定的数据集时报错，不静默产出残包。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "datasets/sec_s4_pack_builder.py"


def _load():
    spec = importlib.util.spec_from_file_location("sec_pack_builder_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def builder():
    return _load()


def _fake_envelope() -> dict:
    def unit(i: int, ds: str) -> dict:
        return {"unit_id": f"{ds}-{i:04d}", "dataset": ds, "question": f"q{i}"}

    units = [unit(i, "SEC-D1") for i in range(1, 4)]
    units += [unit(i, "SEC-D2") for i in range(1, 6)]
    units += [unit(i, "SEC-D4") for i in range(1, 5)]
    return {
        "contract_version": "openkb.s3-s4.v2",
        "mode": "demo",
        "batch_id": "B-IGNORED",
        "source_revision": "ignored",
        "units": units,
    }


def _readiness(envelope: dict) -> dict:
    return {
        "total": len(envelope["units"]),
        "ready": len(envelope["units"]),
        "blocked": 0,
        "blocked_cases": {},
        "blocker_counts": {},
        "name_style": "canonical",
        "placeholder": False,
        "vocabulary": "loaded",
    }


def _run_split(builder, out_dir: Path) -> int:
    env = _fake_envelope()
    readiness = _readiness(env)
    import argparse

    args = argparse.Namespace(
        out_dir=out_dir, revision_suffix="r2", date_tag="20261214", deterministic=True
    )
    return builder._write_split_packs(env, readiness, args)


def test_deterministic_zip_hash_is_stable(builder, tmp_path):
    """同数据打两次，sha256 必须一致；否则交付后无法用校验和判断内容有无变化。"""
    env = _fake_envelope()
    readiness = _readiness(env)
    digests = []
    for attempt in range(2):
        out = tmp_path / f"a{attempt}"
        paths = builder.write_pack(
            dict(env), readiness, out, zip_name="pack.zip", deterministic=True
        )
        digests.append(hashlib.sha256(paths["zip"].read_bytes()).hexdigest())
    assert digests[0] == digests[1]


def test_deterministic_zip_uses_fixed_timestamp(builder, tmp_path):
    env = _fake_envelope()
    paths = builder.write_pack(
        env, _readiness(env), tmp_path, zip_name="pack.zip", deterministic=True
    )
    with zipfile.ZipFile(paths["zip"]) as zf:
        assert {info.date_time for info in zf.infolist()} == {(2026, 12, 15, 0, 0, 0)}


def test_split_datasets_makes_three_independent_batches(builder, tmp_path):
    """三集独立成批：各自 batch_id / source_revision，包内只有本集 unit。"""
    assert _run_split(builder, tmp_path) == 0

    sums = (tmp_path / "SEC_r2_20261214.sha256").read_text(encoding="utf-8")
    assert len(sums.strip().splitlines()) == 3

    for ds, n in (("SEC-D1", 3), ("SEC-D2", 5), ("SEC-D4", 4)):
        zip_name = f"{ds.replace('-', '_')}_demo_20261214_r2.zip"
        with zipfile.ZipFile(tmp_path / zip_name) as zf:
            envelope = json.loads(zf.read("envelope.json"))
            units = [
                json.loads(line)
                for line in zf.read("units.jsonl").decode().strip().splitlines()
            ]
        assert envelope["batch_id"] == f"B-2026-12-14-{ds}"
        assert envelope["source_revision"] == f"{ds.lower()}-r2"
        assert len(units) == n
        assert {u["dataset"] for u in units} == {ds}


def test_split_datasets_rejects_unexpected_dataset(builder, tmp_path):
    env = _fake_envelope()
    env["units"].append({"unit_id": "SEC-D3-0001", "dataset": "SEC-D3"})
    import argparse

    args = argparse.Namespace(
        out_dir=tmp_path, revision_suffix="r2", date_tag="20261214", deterministic=True
    )
    assert builder._write_split_packs(env, _readiness(env), args) == 2


def test_split_datasets_rejects_missing_dataset(builder, tmp_path):
    env = _fake_envelope()
    env["units"] = [u for u in env["units"] if u["dataset"] != "SEC-D4"]
    import argparse

    args = argparse.Namespace(
        out_dir=tmp_path, revision_suffix="r2", date_tag="20261214", deterministic=True
    )
    assert builder._write_split_packs(env, _readiness(env), args) == 2
