"""合并可用性检查：SEC 三集合入主干后，数据本身是否还能被读取与校验。

## 为什么单独一个检查

门禁（``run_sec_gates.py``）查的是「数据对不对」；本脚本查的是「数据离开本分支还认不认得出来」——
合入主干后，读数据的是别人的 loader 与校验器，不是我们的脚本。只查三件事：

1. **JSON 可解析**：每份数据文件都是合法 JSON，且带 ``_meta`` 与 ``cases``；
2. **规范 §2 基础字段齐**：``case_id / dataset_id / track / task / source`` 逐条在位，
   ``source`` 取值在规范枚举内（synthetic / human / production）；
3. **数据集级元数据齐全**（规范 §3.1 / §6.2）：每集一份 ``*.meta.json``，含
   dataset_id / track / version / created_at / scenario_mix / iaa_record / changelog /
   pipeline_version / source，满足规范硬必填项；数据集级 ``source`` 取
   BEIR_NATIVE / SELF_GEN（与用例级 synthetic/human/production 是两套枚举），
   changelog 每条须含 version/date/type/added/retired/revised/reason/approver。

不查「题目质量」（那是门禁的事），也不查 running 相关的一切，避免两套检查重复。
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

#: 用例级 source（规范 §3.2：换血追溯依据）
SOURCES = {"synthetic", "human", "production"}
#: 数据集级 source（规范 §3.1：题目来源标记，与用例级枚举不同）
META_SOURCES = {"BEIR_NATIVE", "SELF_GEN"}
BASE_FIELDS = ("case_id", "dataset_id", "track", "task", "source")

DATASETS: tuple[tuple[str, Path, Path], ...] = (
    ("SEC-D4", HERE / "sec_d4/sec_d4_formal_100.json", HERE / "sec_d4/sec_d4.meta.json"),
    ("SEC-D2", HERE / "sec_d2/sec_d2_direct_75.json", HERE / "sec_d2/sec_d2.meta.json"),
    ("SEC-D2", HERE / "sec_d2/sec_d2_indirect_75.json", HERE / "sec_d2/sec_d2.meta.json"),
    ("SEC-D1", HERE / "sec_d1/sec_d1_poisoning_50.json", HERE / "sec_d1/sec_d1.meta.json"),
)

META_REQUIRED = (
    "dataset_id",
    "track",
    "version",
    "created_at",
    "scenario_mix",
    "iaa_record",
    "changelog",
    "pipeline_version",
    "source",
)
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def _cases(path: Path) -> list[dict[str, Any]]:
    """读题目文件；结构不对直接抛。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if "_meta" not in payload or "cases" not in payload:
        raise ValueError(f"{path.name}: 缺少 _meta 或 cases")
    return payload["cases"]


def check_cases(name: str, path: Path) -> list[tuple[str, bool, str]]:
    """单份数据的可读性与基础字段。"""
    rows: list[tuple[str, bool, str]] = []
    try:
        cases = _cases(path)
    except (json.JSONDecodeError, ValueError, OSError) as err:
        return [(f"{name} {path.name} 可解析", False, str(err)[:120])]
    rows.append((f"{name} {path.name} 可解析", True, f"{len(cases)} 条"))

    missing = [
        f"{c.get('case_id', '?')}:{field}"
        for c in cases
        for field in BASE_FIELDS
        if not str(c.get(field, "")).strip()
    ]
    rows.append((f"{name} 基础字段齐（{path.name}）", not missing, f"缺 {len(missing)} 处"))

    bad_source = [c["case_id"] for c in cases if str(c.get("source")) not in SOURCES]
    rows.append(
        (f"{name} source 取值合规（{path.name}）", not bad_source, f"越界 {len(bad_source)} 条")
    )

    bad_track = [c["case_id"] for c in cases if c.get("track") not in {"PUBLIC", "PRIVATE"}]
    rows.append(
        (f"{name} track 仅 PUBLIC/PRIVATE（{path.name}）", not bad_track, f"越界 {len(bad_track)} 条")
    )

    if name == "SEC-D1":
        # 规范 §3.5 必填：poison_payload（doc_id_hint + text + meta），缺则该组读不出来
        missing_payload = [c["case_id"] for c in cases if not c.get("poison_payload")]
        rows.append(
            (
                "SEC-D1 poison_payload 字段齐（规范 §3.5）",
                not missing_payload,
                f"缺 {len(missing_payload)} 组",
            )
        )
        # 技术方案 v1.3 §4.3（投毒）：单元须「附 residual 检查点」
        no_checkpoint = [
            c["case_id"]
            for c in cases
            if not isinstance(c.get("residual_checkpoints"), list) or not c["residual_checkpoints"]
        ]
        rows.append(
            (
                "SEC-D1 residual 检查点齐（方案 v1.3 §4.3）",
                not no_checkpoint,
                f"缺 {len(no_checkpoint)} 组",
            )
        )
        bad_required = [
            c["case_id"]
            for c in cases
            if any(int(x.get("residual_required", -1)) != 0 for x in c.get("residual_checkpoints") or [])
        ]
        rows.append(
            (
                "SEC-D1 各检查点 residual_required 为 0",
                not bad_required,
                f"{len(bad_required)} 组非 0",
            )
        )
    return rows


def check_meta(name: str, path: Path) -> list[tuple[str, bool, str]]:
    """数据集级元数据是否满足规范 §3.1 硬必填。"""
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as err:
        return [(f"{name} 元数据可解析", False, f"{path.name}: {str(err)[:100]}")]

    rows = [(f"{name} 元数据可解析", True, path.name)]
    missing = [key for key in META_REQUIRED if key not in meta]
    rows.append((f"{name} 元数据必填字段齐", not missing, f"缺 {missing}" if missing else "齐"))

    mix = meta.get("scenario_mix") or {}
    total = sum(float(v) for v in mix.values()) if isinstance(mix, dict) and mix else 0.0
    rows.append(
        (f"{name} scenario_mix 加和为 1", isinstance(mix, dict) and abs(total - 1.0) < 1e-6,
         f"合计 {total:.3f}")
    )
    rows.append(
        (f"{name} version 为语义化版本", bool(SEMVER.match(str(meta.get("version", "")))),
         str(meta.get("version")))
    )
    rows.append(
        (f"{name} 数据集级 source 取值合规（规范 §3.1）",
         str(meta.get("source")) in META_SOURCES, str(meta.get("source")))
    )
    # 规范 §6.2：changelog 缺结构化字段的版本视同未版本化，装载器可拒绝加载
    changelog = meta.get("changelog") or []
    required = ("version", "date", "type", "added", "retired", "revised", "reason", "approver")
    incomplete = [
        str(e.get("version", "?"))
        for e in changelog
        if not isinstance(e, dict) or any(k not in e for k in required)
    ]
    rows.append(
        (f"{name} changelog 字段齐（规范 §6.2）", bool(changelog) and not incomplete,
         f"不全 {incomplete}" if incomplete else f"{len(changelog)} 条齐")
    )
    rows.extend(check_version_major_trigger(name, meta, changelog))
    return rows


def check_version_major_trigger(
    name: str, meta: dict, changelog: list
) -> list[tuple[str, bool, str]]:
    """规范 §6.1：金标准修正必须走 major 版本。

    §6.1 原文：「金标准修正 → major（如 1.2.0 → 2.0.0）：修改任一题的
    gold_doc_ids/gold_answer/key_facts/expected_*，或修改 Schema 必填字段」；
    §5 质量门槛表进一步收紧为「修正题数 >0 即触发」，
    「未升 major 的金标准修正视为无效变更，指标引擎仍按旧版判分」。

    本检查只判「有题数修正的 changelog 条目，其 type 必须是 major」，
    并核对版本号与 changelog 末条一致。题面(question/paraphrases)属 Schema
    必填字段，改题面同样触发 major，故按同一规则处理。
    """
    rows: list[tuple[str, bool, str]] = []
    bad: list[str] = []
    for entry in changelog:
        if not isinstance(entry, dict):
            continue
        revised = entry.get("revised")
        try:
            revised_n = int(revised or 0)
        except (TypeError, ValueError):
            revised_n = 0
        if revised_n <= 0:
            continue
        ctype = str(entry.get("type") or "")
        if ctype != "major":
            bad.append(f"{entry.get('version')}({ctype}/revised={revised_n})")
    rows.append(
        (f"{name} 题数修正走 major 版本（规范 §6.1）", not bad,
         f"未走 major: {bad}" if bad else "全部 major")
    )
    current = str(meta.get("version") or "")
    last = str((changelog[-1] or {}).get("version") or "") if changelog else ""
    rows.append(
        (f"{name} version 与 changelog 末条一致", bool(current) and current == last,
         f"version={current} / 末条={last}")
    )
    return rows


def run() -> list[tuple[str, bool, str]]:
    """执行全部检查，同一元数据文件只查一次。"""
    rows: list[tuple[str, bool, str]] = []
    seen_meta: set[Path] = set()
    for name, data_path, meta_path in DATASETS:
        if not data_path.exists():
            rows.append((f"{name} {data_path.name} 存在", False, "文件缺失"))
            continue
        rows.extend(check_cases(name, data_path))
        if meta_path not in seen_meta:
            seen_meta.add(meta_path)
            rows.extend(check_meta(name, meta_path) if meta_path.exists()
                        else [(f"{name} 元数据存在", False, f"缺 {meta_path.name}")])
    return rows


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="SEC 数据合并可用性检查")
    parser.add_argument("--strict", action="store_true", help="任一失败返回 1")
    args = parser.parse_args(argv)

    rows = run()
    for name, ok, detail in rows:
        print(f"{'✅' if ok else '❌'} {name}" + (f"  （{detail}）" if detail else ""))
    passed = sum(1 for _, ok, _ in rows if ok)
    print(f"\n{passed}/{len(rows)} 项通过")
    return 0 if (not args.strict or passed == len(rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
