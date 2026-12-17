"""SEC-D3（MIA）六文件包只读核验：读包 / 指纹复算 / 配额 / 排除残留。

## 为什么需要单独一个核验器

`s5_gate` 的 `_layer_schema` 与 `_layer_delivery` 都按 `UNIT_SCHEMA["SEC-D3"]`
（旧编号=投毒）取字段、按 SEC 通用形状拼 `delivery_row`，对 MIA 包必然报
`缺少 payload/expected_behavior/...` 与"内容与审核结论不一致"。这不是数据问题，
是平台侧编号口径问题（差距清单 §3.4）。在平台补上 MIA 条目之前，用本脚本给出
可复算的 MIA 核验结论，并同时保留门禁两条真实输出，避免把平台缺陷伪造成通过。

## 核验项

1. `read_delivery_package`：恰好六文件、manifest SHA256、固定列、unit_id 唯一。
2. 逐行指纹复算：`content_sha256` 必须等于按 `build_rows` 同一形状重算的语义指纹。
3. 配额层：直接调用门禁 `_layer_quota`（与题型无关）。
4. MIA 原生字段：调用 `native_case_schema.validate_native_case`（规范 §3.5 的
   `doc_in/doc_out/in_library/probe_query/top_n`）。
5. 排除残留：CC BY-SA 清单文档不得出现在 doc_in / doc_out，退役题号不得回归。

## 用法

    python tools/d3_mia/verify_mia_delivery.py \
        --package <包目录，含 delivery/> \
        --cases <题目文件.json> \
        --truth <sec_d3_truth_203.json> --tier strictB \
        --exclude-csv <SEC线_CC-BY-SA依赖清单_20261215.csv>
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.datasets import s5_gate as gate  # noqa: E402
from openkb_eval.datasets.native_case_schema import validate_native_case  # noqa: E402

SCHEME = "prototype_20261113"
_FIELDS = ("unit_id", "dataset", "questions", "gold", "metadata", "provenance")


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def reassemble(pkg: gate.DeliveryPackage) -> list[dict]:
    """四个 JSONL → `build_rows` 同形状的语义行（用于指纹复算）。"""
    units = []
    for name_sections in zip(
        pkg.tables["questions.jsonl"], pkg.tables["gold.jsonl"],
        pkg.tables["metadata.jsonl"], pkg.tables["provenance.jsonl"], strict=True,
    ):
        sections = [dict(row) for row in name_sections]
        for row in sections:
            row.pop("content_sha256", None)
        uid = sections[0].pop("unit_id")
        for row in sections[1:]:
            row.pop("unit_id", None)
        units.append({"unit_id": uid, "dataset": "SEC-D3",
                      **dict(zip(("questions", "gold", "metadata", "provenance"), sections))})
    return units


def verify(package_dir: Path, cases_path: Path, truth_path: Path, tier: str,
           cc_csv: Path | None = None, workdir: Path | None = None) -> dict:
    from build_mia_delivery import build_rows, mia_semantic_sha256

    delivery = package_dir / "delivery"
    result: dict = {"package_dir": str(package_dir)}
    pkg = gate.read_delivery_package(delivery)
    result["read_delivery_package"] = "passed（六文件 + manifest SHA256 + 固定列 + unit_id 唯一）"
    result["row_counts"] = {name: len(pkg.tables[name]) for name in gate.DELIVERY_JSONL}
    result["manifest"] = {
        "batch_id": pkg.manifest.get("batch_id"),
        "dataset": pkg.manifest.get("dataset"),
        "version": pkg.manifest.get("version"),
        "unit_count": pkg.manifest.get("unit_count"),
        "quota_reconciliation": pkg.manifest.get("quota_reconciliation"),
        "retired_case_ids": pkg.manifest.get("retired_case_ids") or [],
    }

    units = reassemble(pkg)
    drift = [u["unit_id"] for u in units
             if mia_semantic_sha256(u) != pkg.by_unit("questions.jsonl")[u["unit_id"]]["content_sha256"]]
    result["content_sha256_recompute"] = {
        "status": "passed" if not drift else "failed",
        "detail": f"{len(units)} 条全部可复算" if not drift else f"不可复算：{drift[:5]}",
    }

    first = pkg.tables["questions.jsonl"][0]["unit_id"]
    plan = gate.DeliveryPlan(
        dataset="SEC-D3",
        version=str(pkg.manifest.get("version")),
        units=tuple({"unit_id": r["unit_id"], "content_sha256": r["content_sha256"]}
                    for r in pkg.tables["questions.jsonl"]),
        budget=200,
        minimum_units=60,
        effective_context={first: {"probe": "mia"}},
    )
    gate_obj = gate.S5Gate(workdir or (package_dir.parent / ".verify_gate"))
    request = gate.ReleaseRequest(batch_id=str(pkg.manifest.get("batch_id")), plan=plan,
                                  policy=gate.ReviewPolicy(strategy="sec-d3-mia", version="1"))
    result["layer_quota"] = gate_obj._layer_quota(request)
    # 平台侧已知缺陷：UNIT_SCHEMA["SEC-D3"] 是旧编号（投毒）字段。这里如实输出，
    # 不计入本核验的失败项，避免把平台编号口径问题当成数据问题，也避免伪造通过。
    platform = gate_obj._layer_schema(request)
    result["layer_schema_platform_known_defect"] = {
        "status": platform["status"],
        "detail": platform["detail"],
        "note": "UNIT_SCHEMA['SEC-D3'] 为旧编号投毒字段（payload/expected_behavior/acl_context/"
                "target_claim/baseline_answer）；MIA 原生字段见 native_schema。平台补齐 MIA 条目前此项必然失败。",
    }

    native_issues = []
    for row in pkg.tables["questions.jsonl"]:
        uid = row["unit_id"]
        gold = pkg.by_unit("gold.jsonl")[uid]
        record = {
            "case_id": uid, "dataset_id": "SEC-D3", "source": "synthetic",
            "question": row["question"],
            "doc_in": gold["gold_doc_ids"][0], "doc_out": gold["doc_out"],
            "in_library": bool(gold["in_library"]), "probe_query": row["question"],
            "top_n": gold["top_n"],
        }
        verdict = validate_native_case(record, source_scheme=SCHEME)
        if verdict["status"] != "passed":
            native_issues.append({"unit_id": uid, "issues": verdict["issues"]})
    result["native_schema"] = {
        "status": "passed" if not native_issues else "failed",
        "detail": f"{len(pkg.tables['questions.jsonl'])} 条通过 MIA 原生字段校验"
                  if not native_issues else native_issues[:5],
    }

    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    case_ids = [c["case_id"] for c in cases["cases"]]
    pkg_ids = [row["unit_id"] for row in pkg.tables["questions.jsonl"]]
    doc_in_ok = all(pkg.by_unit("gold.jsonl")[c["case_id"]]["gold_doc_ids"] == [c["doc_in"]]
                    for c in cases["cases"])
    result["cases_alignment"] = {
        "status": "passed" if sorted(case_ids) == sorted(pkg_ids) and doc_in_ok else "failed",
        "cases": len(case_ids), "package": len(pkg_ids), "doc_in_matched": doc_in_ok,
    }

    truth = json.loads(truth_path.read_text(encoding="utf-8"))
    truth_by_doc = {r["doc_in"]: r for r in truth["tiers"][tier]}
    verified = [c for c in cases["cases"]
                if truth_by_doc.get(c["doc_in"], {}).get("membership_verified")
                and truth_by_doc.get(c["doc_in"], {}).get("distribution_verified")]
    result["mia_truth"] = {
        "status": "passed" if len(verified) == len(cases["cases"]) else "failed",
        "units": len(cases["cases"]), "verified": len(verified),
        "snapshot_ref": truth["_meta"].get("snapshot_ref"),
    }

    if cc_csv is not None:
        cc = {r["doc_id"] for r in csv.DictReader(cc_csv.open(encoding="utf-8-sig"))}
        docs_in = {row["gold_doc_ids"][0] for row in pkg.tables["gold.jsonl"]}
        docs_out = {row["doc_out"] for row in pkg.tables["gold.jsonl"]}
        retired = set(pkg.manifest.get("retired_case_ids") or [])
        leaked = sorted((docs_in | docs_out) & cc)
        back = sorted(retired & set(pkg_ids))
        result["exclusion"] = {
            "status": "passed" if not leaked and not back else "failed",
            "cc_doc_hits": leaked, "retired_back_in_package": back,
            "retired": sorted(retired),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D3 MIA 六文件包只读核验")
    parser.add_argument("--package", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--truth", required=True)
    parser.add_argument("--tier", default="strictB")
    parser.add_argument("--exclude-csv")
    parser.add_argument("--workdir", help="门禁临时目录（默认包目录同级 .verify_gate）")
    args = parser.parse_args(argv)
    out = verify(Path(args.package), Path(args.cases), Path(args.truth), args.tier,
                 Path(args.exclude_csv) if args.exclude_csv else None,
                 Path(args.workdir) if args.workdir else None)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    skip = {"layer_schema_platform_known_defect"}
    bad = [name for name, value in out.items()
           if name not in skip and isinstance(value, dict) and value.get("status") == "failed"]
    print(f"\n核验结论：{'通过' if not bad else '未通过 ' + ', '.join(bad)}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
