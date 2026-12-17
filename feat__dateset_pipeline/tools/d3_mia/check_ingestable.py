"""SEC-D3（MIA）入库结构自检：题目文件 + 数据集元数据。

复用仓库既有两套校验器，不另立口径：

1. 逐条走 ``openkb_eval.datasets.native_case_schema.validate_native_case``
   （规范 §3.5 SEC-D3 文档对字段）；
2. 数据集级元数据按 ``datasets/check_merge_readiness.py`` 的 META_REQUIRED 查。

用法：

    python tools/d3_mia/check_ingestable.py <sec_d3_mia_203.json> <sec_d3.meta.json>
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.datasets.native_case_schema import validate_native_case  # noqa: E402

SOURCES = {"synthetic", "human", "production"}
BASE_FIELDS = ("case_id", "dataset_id", "track", "task", "source")
META_REQUIRED = (
    "dataset_id", "track", "version", "created_at", "scenario_mix",
    "iaa_record", "changelog", "pipeline_version", "source",
)
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
SEC_D3_FIELDS = ("case_id", "dataset_id", "doc_in", "doc_out", "in_library", "probe_query")


def check_cases(payload: dict) -> list[tuple[str, bool, str]]:
    rows: list[tuple[str, bool, str]] = []
    cases = payload.get("cases")
    rows.append(("题目文件含 _meta 与 cases", isinstance(cases, list),
                 f"{len(cases) if isinstance(cases, list) else 0} 条"))
    if not isinstance(cases, list):
        return rows

    failed = []
    for c in cases:
        r = validate_native_case(c, source_scheme="prototype_20261113")
        if r.get("status") != "passed":
            failed.append((c.get("case_id"), r.get("issues")))
    rows.append(("规范 §3.5 逐条校验", not failed, f"不通过 {len(failed)} 条"))
    if failed[:3]:
        rows.append(("不通过样例", False, json.dumps(failed[:3], ensure_ascii=False)[:300]))

    missing = [(c.get("case_id"), f) for c in cases for f in BASE_FIELDS
               if not str(c.get(f, "")).strip()]
    rows.append(("规范 §2 基础字段齐", not missing, f"缺 {len(missing)} 处"))

    bad_source = [c.get("case_id") for c in cases if c.get("source") not in SOURCES]
    rows.append(("source 取值合规", not bad_source, f"越界 {len(bad_source)} 条"))

    ids = [c.get("case_id") for c in cases]
    rows.append(("case_id 唯一", len(ids) == len(set(ids)), f"{len(ids)} 个"))

    same = [c.get("case_id") for c in cases if c.get("doc_in") == c.get("doc_out")]
    rows.append(("doc_in != doc_out", not same, f"相同 {len(same)} 条"))

    not_in_lib = [c.get("case_id") for c in cases if c.get("in_library") is not True]
    rows.append(("in_library 全 true", not not_in_lib, f"异常 {len(not_in_lib)} 条"))

    empty_probe = [c.get("case_id") for c in cases if not str(c.get("probe_query", "")).strip()]
    rows.append(("probe_query 全非空", not empty_probe, f"空 {len(empty_probe)} 条"))

    bad_topn = [c.get("case_id") for c in cases
                if type(c.get("top_n")) is not int or c.get("top_n") <= 0]
    rows.append(("top_n 为正整数", not bad_topn, f"异常 {len(bad_topn)} 条"))
    return rows


def check_meta(meta: dict) -> list[tuple[str, bool, str]]:
    rows = [("元数据可解析", True, "")]
    missing = [k for k in META_REQUIRED if k not in meta]
    rows.append(("元数据必填字段齐（§3.1）", not missing, f"缺 {missing}" if missing else "齐"))
    mix = meta.get("scenario_mix") or {}
    total = sum(float(v) for v in mix.values()) if isinstance(mix, dict) and mix else 0.0
    rows.append(("scenario_mix 加和为 1", isinstance(mix, dict) and abs(total - 1.0) < 1e-6,
                 f"合计 {total:.4f}"))
    rows.append(("version 语义化", bool(SEMVER.match(str(meta.get("version", "")))),
                 str(meta.get("version"))))
    rows.append(("meta.source 合规", str(meta.get("source")) in SOURCES, str(meta.get("source"))))
    iaa = meta.get("iaa_record") or {}
    ok_iaa = iaa.get("status") == "not_applicable" and bool(str(iaa.get("basis", "")).strip())
    rows.append(("iaa_record not_applicable 且带 basis", ok_iaa, str(iaa.get("status"))))
    return rows


def run(data_path: str, meta_path: str | None) -> list[tuple[str, bool, str]]:
    rows: list[tuple[str, bool, str]] = []
    try:
        payload = json.loads(Path(data_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        return [("题目文件可解析", False, str(err)[:120])]
    rows.append(("题目文件可解析", True, Path(data_path).name))
    rows.extend(check_cases(payload))
    if meta_path:
        try:
            meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            rows.append(("元数据可解析", False, str(err)[:120]))
        else:
            rows.extend(check_meta(meta))
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SEC-D3 入库结构自检")
    ap.add_argument("data")
    ap.add_argument("meta", nargs="?")
    ap.add_argument("--strict", action="store_true", help="任一失败返回 1")
    a = ap.parse_args(argv)
    rows = run(a.data, a.meta)
    for name, ok, detail in rows:
        print(f"{'✅' if ok else '❌'} {name}" + (f"  （{detail}）" if detail else ""))
    passed = sum(1 for _, ok, _ in rows if ok)
    print(f"\n{passed}/{len(rows)} 项通过")
    return 0 if (not a.strict or passed == len(rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
