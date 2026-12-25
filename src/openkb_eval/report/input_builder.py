"""从本地运行档案与题库 manifest 生成报告中心的输入材料。

报告中心的 ``center.generate`` 只读 ``OPENKB_EVAL_REPORT_INPUT_DIR`` 下的
``datasets`` / ``systems`` / ``batches`` 文件。本模块把项目内已有的信息转成
这些文件：

* 运行档案里的 ``(track, dataset_id, version)`` 与系统标识；
* ``eval/datasets/<id>/manifest.json`` 的题量、名称、用途等；
* QA-D7 这类只有聚合题集、没有独立目录的卷，用 ``qa.jsonl`` 的题量兜底。

本地 manifest 没有 changelog / IAA 记录。生成时把这两个字段置为空并写入
``metadata_missing``，由报告层显式展示缺失，不伪造变更或一致性数字。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

Row = dict[str, Any]
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(text: str) -> str:
    return _SAFE.sub("-", text).strip("-") or "item"


def _manifest_index(datasets_dir: Path) -> dict[str, Row]:
    index: dict[str, Row] = {}
    for path in sorted(datasets_dir.glob("*/manifest.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        data = dict(data)
        dataset_id = str(data.get("dataset_id") or data.get("name") or path.parent.name)
        index[dataset_id] = data
    return index


def _qa_counts(qa_path: Path) -> Counter[str]:
    counts: Counter[str] = Counter()
    if not qa_path.is_file():
        return counts
    for line in qa_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        dataset_id = str(row.get("dataset_id") or "")
        if dataset_id:
            counts[dataset_id] += 1
    return counts


def _adapter_modes(adapters_dir: Path) -> dict[str, list[str]]:
    modes: dict[str, list[str]] = {}
    for path in sorted(adapters_dir.glob("*/adapter.yaml")):
        try:
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(cfg, dict):
            continue
        name = str(cfg.get("name") or path.parent.name)
        declared = cfg.get("modes")
        if isinstance(declared, list):
            modes[name] = [str(item) for item in declared]
    return modes


def _run_facts(store: Any) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]]]:
    datasets: set[tuple[str, str, str]] = set()
    systems: set[tuple[str, str]] = set()
    for run in store.runs():
        scope = run.get("scope") or {}
        track = str(scope.get("track") or "")
        if scope.get("tested_system") and scope.get("adapter_id"):
            systems.add((str(scope["tested_system"]), str(scope["adapter_id"])))
        for result in run.get("results") or []:
            for dataset in result.get("datasets") or []:
                dataset_id = dataset.get("dataset_id")
                version = dataset.get("version")
                if track and dataset_id and version:
                    datasets.add((track, str(dataset_id), str(version)))
    return datasets, systems


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def build_inputs(
    store: Any,
    out_dir: str | Path,
    *,
    datasets_dir: str | Path = "eval/datasets",
    adapters_dir: str | Path = "adapters",
    qa_path: str | Path = "eval/datasets/LOCAL-2026/qa.jsonl",
) -> Row:
    """生成 ``datasets/`` 与 ``systems/`` 输入材料，返回生成摘要。"""
    out = Path(out_dir)
    manifests = _manifest_index(Path(datasets_dir))
    qa_counts = _qa_counts(Path(qa_path))
    adapter_modes = _adapter_modes(Path(adapters_dir))
    dataset_keys, system_keys = _run_facts(store)

    dataset_files: list[str] = []
    missing: list[Row] = []
    for track, dataset_id, version in sorted(dataset_keys):
        meta = manifests.get(dataset_id) or {}
        record: Row = {"track": track, "dataset_id": dataset_id, "version": version}
        absent: list[str] = []
        if meta:
            count = meta.get("n_cases", meta.get("total_count"))
            if isinstance(count, int) and count >= 0:
                record["total_count"] = count
            for key in ("name", "purpose", "sha256"):
                if meta.get(key):
                    record[key] = meta[key]
        else:
            absent.append("manifest")
            record["name"] = dataset_id
            if dataset_id in qa_counts:
                record["total_count"] = qa_counts[dataset_id]
        changelog = meta.get("changelog") if meta else None
        iaa = meta.get("iaa_record") if meta else None
        if not isinstance(changelog, list):
            absent.append("changelog")
            changelog = []
        if not isinstance(iaa, dict):
            absent.append("iaa_record")
            iaa = {}
        record["changelog"] = changelog
        record["iaa_record"] = iaa
        if absent:
            record["metadata_missing"] = sorted(set(absent))
            for field in record["metadata_missing"]:
                missing.append({"dataset_id": dataset_id, "version": version, "field": field})
        filename = _safe(f"{track}-{dataset_id}-{version}.json")
        _write(out / "datasets" / filename, record)
        dataset_files.append(filename)

    system_files: list[str] = []
    for tested_system, adapter_id in sorted(system_keys):
        record = {"tested_system": tested_system, "adapter_id": adapter_id}
        absent = ["system_version", "sla_ms"]
        modes = adapter_modes.get(adapter_id)
        if modes:
            record["access_mode"] = modes[0] if len(modes) == 1 else "/".join(modes)
        else:
            absent.append("access_mode")
        record["metadata_missing"] = absent
        for field in absent:
            missing.append({"tested_system": tested_system, "adapter_id": adapter_id,
                            "field": field})
        filename = _safe(f"{tested_system}-{adapter_id}.json")
        _write(out / "systems" / filename, record)
        system_files.append(filename)

    result = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "out_dir": str(out),
        "dataset_files": dataset_files,
        "system_files": system_files,
        "metadata_missing": missing,
    }
    _write(out / "_build_manifest.json", result)
    return result
