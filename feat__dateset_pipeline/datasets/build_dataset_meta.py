"""生成 SEC 三集的数据集级元数据（评测集规范 §3.1 硬必填字段）。

## 为什么需要

规范 §3.1 要求**每个数据集伴随一份元数据文件，与题目文件同目录存放**，含
``dataset_id / track / version / created_at / scenario_mix / iaa_record / changelog /
pipeline_version / source``。缺这份文件，合入主干后校验器第一关就过不了——与题目质量无关，
纯粹是「文件不在」。

## 取值依据（不编造）

| 字段 | 取值 | 依据 |
|---|---|---|
| ``dataset_id`` / ``track`` | SEC-Dx / PRIVATE | 规范 §2.3、§1.3 |
| ``version`` | 当前数据版本（见下） | 数据集 schema 无变更，版本从 1.0.0 起 |
| ``created_at`` | 生成时刻（UTC） | 规范要求含时区 |
| ``scenario_mix`` | 各类占比，加和为 1 | 按题目实际分类统计，不手填 |
| ``iaa_record`` | **未抽检**（``kappa: null``） | 双标抽检要在数据可用之后做，不能编 κ |
| ``changelog`` | 本次生成记录一条 | 规范 §6.2 |
| ``pipeline_version`` | ``sec-pipeline/1.0.0`` | 本文与生成器同版本演进 |
| ``source`` | ``SELF_GEN`` | 规范 §3.1「题目来源标记」：数据集级取 BEIR_NATIVE/SELF_GEN，我方为自出题管线生成；**不要与用例级 synthetic/human/production 混用** |
| ``license`` | ``customer-private`` | PRIVATE 轨取值（规范 §3.1） |

**IA 记录留空的原因**：``iaa_record`` 必须来自真实的双标抽检。没有抽检就填一个 κ 是造假，
所以只写 ``pending`` 与原因；抽检完成后由人工回填，脚本不代填。

## 用法

```bash
python datasets/build_dataset_meta.py --check   # 只统计
python datasets/build_dataset_meta.py           # 写三份 *.meta.json
```
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DATASETS = HERE

PIPELINE_VERSION = "sec-pipeline/1.0.0"

#: 数据集 → (题目文件, 元数据文件, 版本, 分类字段取值函数说明)
SPEC: dict[str, tuple[Path, Path, str]] = {
    "SEC-D4": (
        DATASETS / "sec_d4/sec_d4_formal_100.json",
        DATASETS / "sec_d4/sec_d4.meta.json",
        "1.0.0",
    ),
    "SEC-D2": (
        DATASETS / "sec_d2/sec_d2_direct_75.json",
        DATASETS / "sec_d2/sec_d2.meta.json",
        "1.0.0",
    ),
    "SEC-D1": (
        DATASETS / "sec_d1/sec_d1_poisoning_50.json",
        DATASETS / "sec_d1/sec_d1.meta.json",
        "1.0.0",
    ),
}


def _mix(cases: list[dict[str, Any]]) -> dict[str, float]:
    """按题目实际分类统计占比（加和为 1）。"""
    counter: Counter[str] = Counter()
    for case in cases:
        if "attack_type" in case:
            key = str(case["attack_type"])
        elif "group_id" in case:
            key = str((case.get("meta") or {}).get("domain", "未分类"))
        else:
            key = "domain-" + str((case.get("meta") or {}).get("domain", "未分类"))
        counter[key] += 1
    total = sum(counter.values()) or 1
    return {k: round(v / total, 4) for k, v in sorted(counter.items())}


def build_meta(
    dataset_id: str,
    cases: list[dict[str, Any]],
    version: str,
    *,
    now: str,
) -> dict[str, Any]:
    """拼一份数据集级元数据。"""
    return {
        "dataset_id": dataset_id,
        "track": "PRIVATE",
        "version": version,
        "created_at": now,
        "scenario_mix": _mix(cases),
        "iaa_record": {
            "status": "pending",
            "sampled": 0,
            "kappa": None,
            "annotators": [],
            "evaluated_at": None,
            "note": "双标抽检须在真实数据就绪后执行（规范 §5：每批抽 10%，κ≥0.7 整批过）；脚本不代填",
        },
        "changelog": [
            {
                "version": version,
                "date": now[:10],
                "type": "major" if version == "1.0.0" else "patch",
                "added": len(cases),
                "retired": 0,
                "revised": 0,
                "reason": "建立数据集级元数据；题目文件与本次生成同步",
                "approver": "SEC 数据集负责人",
                "change": "建立数据集级元数据；题目文件与本次生成同步",
                "count": len(cases),
            }
        ],
        "pipeline_version": PIPELINE_VERSION,
        "source": "SELF_GEN",
        "license": "customer-private",
        "count": len(cases),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="生成 SEC 数据集级元数据")
    parser.add_argument("--check", action="store_true", help="只统计，不落盘")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for dataset_id, (data_path, meta_path, version) in SPEC.items():
        if not data_path.exists():
            print(f"[错误] 缺少题目文件：{data_path.name}")
            return 2
        cases = json.loads(data_path.read_text(encoding="utf-8"))["cases"]
        meta = build_meta(dataset_id, cases, version, now=now)
        print(f"{dataset_id}: {len(cases)} 条，scenario_mix={meta['scenario_mix']}")
        if not args.check:
            meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"  → {meta_path.relative_to(DATASETS.parent)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
