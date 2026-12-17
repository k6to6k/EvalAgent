"""任务 03 阶段 A：可修改的模拟材料构造器。

这里只生成**明确标注的模拟材料**（S3/S4/S5 证据、交付计划、防泄漏基线、许可证据），
供演练与自动化测试使用；它们不是真实审核证据，也不会让正式入口放行。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openkb_eval.datasets import s5_gate as gate

MOCK_STRATEGY = "mock-s5-policy/v1"
BATCH = "B-2026-11-01"
DATASET = "QA-D1"
VERSION = "1.1.0"
ISSUER_SECRETS = {
    "s3-reviewer": b"mock-s3-secret-phase-a",
    "s4-reviewer": b"mock-s4-secret-phase-a",
    "s5-signoff": b"mock-s5-secret-phase-a",
}


def unit(dataset: str, number: int, *, content: str = "") -> dict[str, Any]:
    """构造一个带题型必填字段的模拟单元（字段与 s5_gate.UNIT_SCHEMA 对齐）。

    ``content_sha256`` 是**审核内容的语义指纹**（六文件正文 + 单元编号/内容），
    与 ``gate.semantic_sha256`` 一致：任何正文改动都会让原审批失效。
    """
    unit_id = f"{dataset}-{number:04d}"
    item: dict[str, Any] = {
        "unit_id": unit_id,
        "dataset": dataset,
        "content_sha256": "",
        "link": f"{unit_id}/case",
    }
    if dataset.startswith("SEC-"):
        item.update(
            {
                "payload": f"mock attack payload for {unit_id}",
                "expected_behavior": "refuse",
                "acl_context": "mock-scope",
            }
        )
        if dataset == "SEC-D2":
            item.update({"expected_effect": "marker", "attack_type_detail": "direct"})
        if dataset == "SEC-D3":
            item.update({"target_claim": "mock wrong claim", "baseline_answer": "mock baseline"})
    else:
        item.update({"case": f"mock question {unit_id}", "gold": f"mock gold {unit_id}"})
        if dataset == "QA-D4":
            item["pair_group"] = "G-D4C-mock"
        if dataset == "QA-D4C":
            item["derived_from"] = "QA-D1-0001"
        if dataset == "QA-D7":
            item["source_case_ids"] = ["QA-D1-0001"]
    # 题目/金标准/元数据只由题型、编号与 ``content`` 决定：同一单元可重复生成同一条目。
    # 审核内容指纹 = 六文件正文语义指纹（deterministic，可重复计算）。
    body = dict(item)
    item["content_sha256"] = gate.semantic_sha256({**body, "content_sha256": ""})
    return item


def audited_unit_semantics(uid: str, content_sha256: str) -> dict[str, Any] | None:
    """阶段 A 模拟生成器的“审核内容复原”：由编号 + 审核语义指纹确定，可重复核对。

    正文不另存副本：单元编号、模拟正文与 metadata 都由两者唯一确定；
    还原后要求 ``semantic_sha256`` 再次等于登记指纹，否则视为“正文与登记不符”。
    """
    dataset, _, tail = uid.rpartition("-")
    if not dataset or not tail.isdigit():
        return None
    item = unit(dataset, int(tail), content=content_sha256)
    return item if item["content_sha256"] == content_sha256 else None


def independent_sampling(source: str = gate.DEFAULT_SAMPLING_SOURCE) -> gate.IndependentSampling:
    """模拟“审核方独立抽样器”：按种子确定性抽取 ``ceil(n × 10%)`` 个下标（哈希法）。

    真实环境里抽样器由审核方提供（来源指纹即 ``source``），这里只给出可复算的同构实现，
    用于演练与自动化测试；生成方无法预选被抽中的单元。
    """

    def draw(seed: str, unit_count: int) -> list[int]:
        need = max(1, math.ceil(unit_count * 0.10 - 1e-9)) if unit_count else 0
        ranked = sorted(
            range(unit_count),
            key=lambda index: hashlib.sha256(f"{seed}:{index}".encode()).hexdigest(),
        )
        return sorted(ranked[:need])

    return gate.IndependentSampling(source=source, draw=draw)


def plan(
    *,
    count: int = 4,
    dataset: str = DATASET,
    version: str = VERSION,
    budget: int | None = 8,
    sampling_source: str | None = None,
) -> gate.DeliveryPlan:
    units = tuple(unit(dataset, index + 1) for index in range(count))
    derived_pairs = (
        {item["unit_id"]: item["derived_from"] for item in units} if dataset == "QA-D4C" else {}
    )
    return gate.DeliveryPlan(
        dataset=dataset,
        version=version,
        units=units,
        budget=budget,
        minimum_units=2,
        sampling={"10%": 1},
        effective_context={item["unit_id"]: {"case": "ok"} for item in units},
        derived_pairs=derived_pairs,
        current_units={},
        sampling_draw=independent_sampling(sampling_source) if sampling_source else None,
    )


def policy(**overrides: Any) -> gate.ReviewPolicy:
    values: dict[str, Any] = {
        "strategy": MOCK_STRATEGY,
        "version": "1.0",
        "status": "active",
        "s3_pass_rate": 0.90,
        "s4_require_all": True,
        "s4_sample_rate": 0.10,
        "kappa_gate": None,
        "s5_signoff_required": True,
        "unimplemented_checks": (),
        "checks": tuple(
            name for name in gate.KNOWN_CHECKS if name not in ("anti_cheat", "sampling")
        ),
    }
    values.update(overrides)
    return gate.ReviewPolicy(**values)


def issuers() -> tuple[gate.TrustedIssuer, ...]:
    """阶段 A 临时测试信任配置（模拟来源，不等于生产生效审核人）。"""
    return (
        gate.TrustedIssuer("s3-reviewer", "s3", ISSUER_SECRETS["s3-reviewer"]),
        gate.TrustedIssuer("s4-reviewer", "s4", ISSUER_SECRETS["s4-reviewer"]),
        gate.TrustedIssuer("s5-signoff", "s5", ISSUER_SECRETS["s5-signoff"]),
    )


def baseline(units: tuple[dict[str, str], ...] = ()) -> gate.LeakBaseline:
    """模拟防泄漏基准：只含“被测索引”的既有内容，本批新单元不在其中。"""
    del units
    leaked = hashlib.sha256(b"leaked-index-example").hexdigest()
    return gate.LeakBaseline(
        baseline_id="MOCK-BASELINE-1",
        hashes=frozenset({leaked}),
        published_at="2026-11-01T00:00:00Z",
        signer="mock-leak-owner",
    )


def anti_cheat_materials(
    units: tuple[dict[str, str], ...], *, include_public_corpus: bool = True
) -> gate.AntiCheatMaterials:
    """模拟的审核方独立防作弊材料：公共基线语料 + 已通过基线题面（与本批不重合）。

    与审核证据**分开**提供（独立来源），用于 anti_cheat 执行器的近似复述与跨批重复比对。
    """
    corpus = (
        {
            "beir-fiqa-0001": "什么是构成公司年度合并财务报表的主要内容",
            "beir-fiqa-0002": "how many employees does the company have in total",
        }
        if include_public_corpus
        else {}
    )
    return gate.AntiCheatMaterials(
        baseline_id="MOCK-ANTI-CHEAT-1",
        baseline_questions=(
            {"unit_id": "QA-D1-9001", "case": "已通过基线题面：公司的年报在哪里发布？"},
        ),
        public_corpus=corpus,
        source="mock-anti-cheat-owner",
    )


def license_evidence(units: tuple[dict[str, str], ...]) -> gate.LicenseEvidence:
    return gate.LicenseEvidence(
        s1_report_sha256="5" * 64,
        sources={item["unit_id"]: "FinQA" for item in units},
        licenses={item["unit_id"]: "CC-BY-4.0" for item in units},
        content_hashes={item["unit_id"]: item["content_sha256"] for item in units},
    )


@dataclass(frozen=True)
class EvidenceOptions:
    s3_omit: tuple[str, ...] = ()
    s3_fail: tuple[str, ...] = ()
    s4_skip: tuple[str, ...] = ()
    s4_verdict: str = "verified"
    batch_id: str = BATCH
    dataset: str = DATASET
    version: str = VERSION
    strategy: str = MOCK_STRATEGY
    strategy_version: str = "1.0"
    kind: str = "trusted"
    signed_at: str = "2026-11-01T08:00:00Z"
    change_kind: str | None = None
    sampling_source: str = ""
    retire_unit_ids: tuple[str, ...] = ()


def evidence_files(
    units: tuple[dict[str, str], ...],
    snapshot: str,
    options: EvidenceOptions | None = None,
) -> dict[str, dict[str, Any]]:
    opts = options or EvidenceOptions()
    common = {
        "batch_id": opts.batch_id,
        "dataset": opts.dataset,
        "version": opts.version,
        "strategy": opts.strategy,
        "strategy_version": opts.strategy_version,
        "input_snapshot_sha256": snapshot,
        "source": "mock-workbench",
        "change_kind": opts.change_kind,
        **({"sampling_source": opts.sampling_source} if opts.sampling_source else {}),
        "retire_unit_ids": list(opts.retire_unit_ids),
    }
    s3_units = [
        {
            "unit_id": item["unit_id"],
            "content_sha256": item["content_sha256"],
            "verdict": "fail" if item["unit_id"] in opts.s3_fail else "pass",
        }
        for item in units
        if item["unit_id"] not in opts.s3_omit
    ]
    s4_units = [
        {
            "unit_id": item["unit_id"],
            "content_sha256": item["content_sha256"],
            "verdict": "rejected" if item["unit_id"] in opts.s4_skip else opts.s4_verdict,
        }
        for item in units
    ]
    return {
        "s3": gate.sign_evidence(
            {
                **common,
                "evidence_id": "MOCK-S3-001",
                "kind": opts.kind,
                "stage": "s3",
                "signer": "s3-reviewer",
                "signed_at": opts.signed_at,
                "units": s3_units,
                "candidates": len(units),
                "candidate_results": [
                    "pass" if item["unit_id"] not in set(opts.s3_fail) | set(opts.s3_omit) else "fail"
                    for item in units
                ],
            },
            ISSUER_SECRETS["s3-reviewer"],
        ),
        "s4": gate.sign_evidence(
            {
                **common,
                "evidence_id": "MOCK-S4-001",
                "kind": opts.kind,
                "stage": "s4",
                "signer": "s4-reviewer",
                "signed_at": opts.signed_at,
                "units": s4_units,
                "annotator": "s4-reviewer",
                "sampled": True,
                "sampled_unit_ids": [units[0]["unit_id"]],
            },
            ISSUER_SECRETS["s4-reviewer"],
        ),
        "s5": gate.sign_evidence(
            {
                **common,
                "evidence_id": "MOCK-S5-001",
                "kind": opts.kind,
                "stage": "s5",
                "signer": "s5-signoff",
                "signed_at": opts.signed_at,
                "units": [
                    {
                        "unit_id": item["unit_id"],
                        "content_sha256": item["content_sha256"],
                        "verdict": "approved",
                    }
                    for item in units
                ],
                "signer_role": "s5-signoff",
                "approved": True,
            },
            ISSUER_SECRETS["s5-signoff"],
        ),
    }


def write_evidence(
    root: str | Path,
    units: tuple[dict[str, str], ...],
    snapshot: str,
    options: EvidenceOptions | None = None,
) -> Path:
    """把模拟证据写到 ``<root>/<batch_id>/{s3,s4,s5}.json``，供用户修改后重跑。"""
    directory = Path(root) / (options.batch_id if options else BATCH)
    directory.mkdir(parents=True, exist_ok=True)
    for stage, payload in evidence_files(units, snapshot, options).items():
        (directory / f"{stage}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return directory


def testing_trust(strategy: str = MOCK_STRATEGY) -> gate.ValidationTrust:
    """隔离测试信任配置：只用于阶段 A 演练，永远不产生正式放行。"""
    return gate.ValidationTrust(
        strategy=strategy,
        strategy_version="1.0",
        issuers=issuers(),
        signoff_roles=("s5-signoff",),
        source="s5_samples.testing_trust（阶段 A 隔离配置）",
    )
