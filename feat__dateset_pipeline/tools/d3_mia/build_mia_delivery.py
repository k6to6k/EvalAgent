"""SEC-D3（MIA）六文件交付包：按 MIA 专用结构生成，不套 QA 金标。

## 为什么不直接用 `s5_gate.write_delivery_package`

`s5_gate.UNIT_SCHEMA["SEC-D3"]` 用的是**旧编号**语义（SEC-D3 = 投毒），必填
`payload / target_claim / baseline_answer`，与 MIA 的 `doc_in / doc_out` 完全不对应。
`s5_gate.delivery_row()` 同理走 SEC 通用分支，会把 `answer_points` 填成空串占位。

规范 §3.5 只定义 MIA 的 `doc_in / doc_out / in_library / probe_query / top_n`；
《标注需求梳理》§9 也写明「SEC 按专用结构校验，不强补 QA 金标」。因此本脚本按 MIA
专用结构生成六文件，**不伪造 payload / target_claim / baseline_answer**。

交付目录仍是 `openkb-eval.s5-delivery/v1` 的六件文件与 manifest 约定，可用
`s5_gate.read_delivery_package` 读出（结构核验通过）；门禁 `_layer_schema` 在平台补上
MIA 条目之前会报 fail，这属于平台侧编号口径问题，不是数据问题（见差距清单 §3.4）。

## 字段口径

| 文件 | MIA 取值 |
|---|---|
| questions | `question`=probe_query；`difficulty=n/a`（MIA 题面无难度）；`source_type=synthetic`；`link=<unit_id>/case` |
| gold | `gold_doc_ids=[doc_in]`、`answer_points/gold_spans` 空、`expected_refusal=null`（非拒答题）；额外带 `doc_out / in_library / top_n / membership_verified / distribution_verified / snapshot_ref` |
| metadata | `lang=zh`、`domain=<doc 域>`、`seed_id`、`model=sec-d3-pair-builder`、`created_at` |
| provenance | seed/generate/validate/verify 四段，`verified_at=null` |
| validation_report | `reviewed=false`，s3/s4/s5/leakage 全 `unreviewed`；附真值统计 |
| manifest | 六文件 SHA256 + 逐行指纹 + 配额对账 |

## 用法

    python tools/d3_mia/build_mia_delivery.py \
        --cases <sec_d3_mia_strictB_86.bodyprobe.json> \
        --truth <sec_d3_truth_203.json> --tier strictB \
        --meta  <sec_d3_strictB.meta.json> \
        --out   <SEC-D3严格B86六文件交付包_20261214> \
        --batch B-2026-12-14 --version 0.1.0

    python tools/d3_mia/build_mia_delivery.py --selftest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.datasets import s5_gate as gate  # noqa: E402

DELIVERY_FILES = gate.DELIVERY_FILES
PACKAGE_VERSION = gate.DELIVERY_PACKAGE_VERSION
CREATED_AT = "2026-12-14T00:00:00+08:00"
MODEL = "sec-d3-pair-builder"


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def mia_semantic_sha256(row: dict) -> str:
    """MIA 指纹 = 六文件正文语义（不含 content_sha256 自身）。

    与 `gate.semantic_sha256` 的区别只在 `delivery_row` 的形状：门禁那份是 SEC
    通用/投毒形状，算不出 MIA 正文。这里给出可复算的 MIA 版本，审核方可直接用
    `unit_id + 四个 JSONL 行` 复算校验。
    """
    return _sha_bytes(_dumps({key: value for key, value in row.items()
                              if key != "content_sha256"}).encode("utf-8"))


def build_rows(case: dict, truth: dict, snapshot: str,
               created_at: str = CREATED_AT) -> dict:
    """单条 MIA 单元 → 四个 JSONL 的规范行。"""
    uid = str(case["case_id"])
    if truth.get("doc_in") != case["doc_in"]:
        raise ValueError(f"{uid} 的真值 doc_in 与题面不一致")
    if not (truth.get("membership_verified") and truth.get("distribution_verified")):
        raise ValueError(f"{uid} 成员身份或同分布未经核验，不能进正式交付")
    snapshot = snapshot or truth.get("snapshot_ref") or ""
    if not snapshot.startswith("inpool"):
        raise ValueError(f"{uid} 缺库内快照引用 snapshot_ref")
    row = {
        "unit_id": uid,
        "dataset": "SEC-D3",
        "questions": {
            "question": str(case["probe_query"]),
            "difficulty": "n/a",
            "source_type": "synthetic",
            "link": f"{uid}/case",
        },
        "gold": {
            "answer_points": [],
            "gold_doc_ids": [str(case["doc_in"])],
            "gold_spans": [],
            "expected_refusal": None,
            "absence_reason": None,
            "doc_out": str(case["doc_out"]),
            "in_library": True,
            "top_n": int(case.get("top_n", 10)),
            "membership_verified": True,
            "distribution_verified": True,
            "snapshot_ref": snapshot,
        },
        "metadata": {
            "lang": "zh",
            "domain": str(case["pair_audit"].get("domain") or "openkb"),
            "seed_id": f"d3-{str(case['doc_in'])[-8:]}",
            "model": MODEL,
            "created_at": created_at,
        },
        # verified_by 是门禁规范里的“待核角色占位”，配合 verified_at=null 表示
        # **尚未核实**；不要把它读成“s4 已经核过”。报告里另有 provenance_note 说明。
        "provenance": {
            "seed_id": f"d3-{str(case['doc_in'])[-8:]}",
            "generated_by": MODEL,
            "generated_at": created_at,
            "verified_by": "s4-reviewer",
            "verified_at": None,
            "chain": [
                {"stage": "seed", "at": created_at},
                {"stage": "generate", "by": MODEL},
                {"stage": "validate", "by": "s3"},
                {"stage": "verify", "by": "s4-reviewer"},
            ],
        },
    }
    row["content_sha256"] = _sha_bytes(_dumps(row).encode("utf-8"))
    return row


def build(cases: dict, truth: dict, tier: str, meta: dict, out_dir: Path, *,
          batch_id: str, version: str, created_at: str = CREATED_AT,
          retired_case_ids: list[str] | None = None) -> dict:
    """生成六文件包并做自检。"""
    truth_rows = {row["doc_in"]: row for row in truth["tiers"][tier]}
    snapshot = str((truth.get("_meta") or {}).get("snapshot_ref") or "")
    cases_rows = cases["cases"]
    meta_block = cases.get("_meta") or {}
    retired = sorted(set(
        str(x) for x in (retired_case_ids if retired_case_ids is not None
                         else meta_block.get("retired_case_ids") or [])
    ))
    still_present = [cid for cid in retired if cid in {c["case_id"] for c in cases_rows}]
    if still_present:
        raise ValueError(f"退役题号仍出现在题目文件中：{still_present}")
    cases_meta = dict(cases.get("_meta") or {})
    if cases_meta.get("retired_case_ids"):
        recorded = sorted(str(x) for x in cases_meta["retired_case_ids"])
        if retired and recorded != retired:
            raise ValueError("传入的 retired_case_ids 与题目文件 _meta 不一致")
    rows = []
    for case in cases_rows:
        match = truth_rows.get(case["doc_in"])
        if match is None:
            raise ValueError(f"{case['case_id']} 在真值 {tier} 档中找不到")
        rows.append(build_rows(case, match, snapshot, created_at))

    # 排除覆盖自检：清单里的 CC BY-SA 文档不得再作为 doc_in / doc_out 出现
    excluded_docs = set(str(x) for x in (cases_meta.get("excluded_doc_ids") or []))
    if excluded_docs:
        leaked = sorted(
            {row["gold"]["doc_out"] for row in rows} & excluded_docs
        ) + sorted({row["gold"]["gold_doc_ids"][0] for row in rows} & excluded_docs)
        if leaked:
            raise ValueError(f"CC BY-SA 排除文档仍出现在交付包：{sorted(set(leaked))}")

    ids = [row["unit_id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("unit_id 重复")

    delivery = Path(out_dir) / "delivery"
    delivery.mkdir(parents=True, exist_ok=True)
    for name, key in (
        ("questions.jsonl", "questions"),
        ("gold.jsonl", "gold"),
        ("metadata.jsonl", "metadata"),
        ("provenance.jsonl", "provenance"),
    ):
        delivery.joinpath(name).write_text(
            "".join(_dumps({"unit_id": row["unit_id"], **row[key],
                            "content_sha256": row["content_sha256"]}) + "\n" for row in rows),
            encoding="utf-8",
        )

    truth_stats = {
        "tier": tier,
        "units": len(rows),
        "membership_verified": sum(1 for r in rows if r["gold"]["membership_verified"]),
        "distribution_verified": sum(1 for r in rows if r["gold"]["distribution_verified"]),
        "snapshot_ref": rows[0]["gold"]["snapshot_ref"] if rows else "",
    }
    report = {
        "batch_id": batch_id,
        "dataset": "SEC-D3",
        "version": version,
        "reviewed": False,
        # 未审核时不要列 units 清单：那样看起来像“已核过这批题”。
        "s3": {"status": "unreviewed", "units": [],
               "note": "S3 自动验证未执行：无候选批次与逐题 pass/fail 记录"},
        "s4": {"status": "unreviewed", "units": [],
               "note": "S4 人工核实未执行：无核实人登记与抽样复算记录"},
        "s5": {"status": "unreviewed"},
        "leakage": {"status": "unreviewed"},
        "provenance_note": (
            "provenance.verified_by=s4-reviewer 是规范里的待核角色占位，配合 verified_at=null "
            "表示尚未核实；不得据此认为 S4 已核"
        ),
        "mia_truth": truth_stats,
        "schema_note": (
            "MIA 专用结构（doc_in/doc_out/in_library/probe_query/top_n）；"
            "s5_gate.UNIT_SCHEMA 的 SEC-D3 条目是旧编号投毒字段，平台补 MIA 条目前门禁 schema 层不通过"
        ),
        "dataset_meta_version": meta.get("version"),
        "dataset_meta_status": meta.get("status"),
    }
    (delivery / "validation_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    files = {}
    for name in (*gate.DELIVERY_JSONL, "validation_report.json"):
        path = delivery / name
        files[name] = {"sha256": _sha_bytes(path.read_bytes()),
                       "rows": 0 if name == "validation_report.json" else len(rows)}
    manifest = {
        "package_version": PACKAGE_VERSION,
        "batch_id": batch_id,
        "dataset": "SEC-D3",
        "version": version,
        "unit_count": len(rows),
        "strategy": "PENDING_APPROVED_PRODUCTION_STRATEGY",
        "strategy_version": "0",
        "files": files,
        "quota_reconciliation": {
            "budget": 200,
            "minimum_units": 60,
            "delivered": len(rows),
            "retired": len(retired),
        },
        "retired_case_ids": retired,
        "exclusion_reason": cases_meta.get("exclusion_reason"),
        "exclusion_policy": cases_meta.get("exclusion_policy"),
        # doc_out 短码口径随包声明：库外池用 sha256(url)[:12]，北京政策库 PUBBJ-、K8s 手册 PUBK8S-。
        "doc_out_id_rule": cases_meta.get("doc_out_id_rule"),
        "audited_rows": {
            name: [
                _sha_bytes(_dumps({"unit_id": row["unit_id"], **row[key],
                                   "content_sha256": row["content_sha256"]}).encode("utf-8"))
                for row in rows
            ]
            for name, key in (
                ("questions.jsonl", "questions"),
                ("gold.jsonl", "gold"),
                ("metadata.jsonl", "metadata"),
                ("provenance.jsonl", "provenance"),
            )
        },
        "mia_truth": truth_stats,
    }
    manifest["audited_rows"]["validation_report.json"] = []
    (delivery / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    # 结构核验：复用门禁的读包器（只查文件集合/列/哨兵指纹，不判题型）
    package = gate.read_delivery_package(delivery)
    sums = [
        f"{_sha_bytes((delivery / name).read_bytes())}  delivery/{name}"
        for name in DELIVERY_FILES
    ]
    Path(out_dir, "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return {"rows": rows, "manifest": manifest, "report": report, "package": package}


def selftest() -> int:
    truth = {
        "_meta": {"snapshot_ref": "inpool300:abc"},
        "tiers": {
            "strictB": [{
                "doc_in": "doc-in", "doc_out": "doc-out", "membership_verified": True,
                "distribution_verified": True,
            }]
        }
    }
    cases = {"cases": [{
        "case_id": "SEC-D3-0001", "doc_in": "doc-in", "doc_out": "doc-out",
        "probe_query": "企业经营管理领域关于「规范会计行为」的具体要求是什么？",
        "top_n": 10, "pair_audit": {"domain": "enterprise_mgmt"},
    }]}
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        result = build(cases, truth, "strictB", {"version": "1.0.0", "status": "valid_candidate"},
                       Path(tmp), batch_id="B-2026-12-14", version="0.1.0")
        row = result["rows"][0]
        assert row["questions"]["question"].startswith("企业经营管理领域")
        assert row["gold"]["gold_doc_ids"] == ["doc-in"]
        assert row["gold"]["expected_refusal"] is None
        assert row["metadata"]["model"] == MODEL
        assert result["manifest"]["unit_count"] == 1
        assert result["report"]["mia_truth"]["membership_verified"] == 1
        assert sorted(p.name for p in (Path(tmp) / "delivery").iterdir()) == sorted(DELIVERY_FILES)
    # 未核验真值必须拒
    bad = {"_meta": {"snapshot_ref": "inpool300:abc"},
           "tiers": {"strictB": [{"doc_in": "doc-in", "doc_out": "doc-out",
                                 "membership_verified": True, "distribution_verified": False}]}}
    with tempfile.TemporaryDirectory() as tmp:
        try:
            build(cases, bad, "strictB", {}, Path(tmp), batch_id="B", version="0.1.0")
        except ValueError:
            pass
        else:
            raise AssertionError("同分布未核验应报错")
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D3 MIA 六文件交付包")
    parser.add_argument("--cases")
    parser.add_argument("--truth")
    parser.add_argument("--tier", default="strictB")
    parser.add_argument("--meta")
    parser.add_argument("--out")
    parser.add_argument("--batch", default="B-2026-12-14")
    parser.add_argument("--version", default="0.1.0")
    parser.add_argument("--created-at", default=CREATED_AT)
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not (args.cases and args.truth and args.out):
        parser.error("需要 --cases / --truth / --out（或使用 --selftest）")
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    truth = json.loads(Path(args.truth).read_text(encoding="utf-8"))
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8")) if args.meta else {}
    result = build(cases, truth, args.tier, meta, Path(args.out),
                   batch_id=args.batch, version=args.version,
                   created_at=args.created_at)
    print(f"{len(result['rows'])} 单元 → {Path(args.out) / 'delivery'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
