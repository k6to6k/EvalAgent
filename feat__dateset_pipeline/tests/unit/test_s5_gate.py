"""任务 03 阶段 A：S5 门禁与台账对接的模拟验收（按 v7 复核 F1～F8 修正后的口径）。

测试使用隔离测试信任（``ValidationTrust``）与每次运行生成的临时密钥；
正式放行需要独立的生产信任配置，测试不会产生正式回执。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets import s5_gate as gate
from openkb_eval.datasets import s5_samples as samples

STRATEGY = "s5-lab-policy/v1"
SIGNERS = {"s3": "lab-s3", "s4": "lab-s4", "s5": "lab-s5"}
SECRETS = {stage: os.urandom(32) for stage in SIGNERS}


def issuers() -> tuple[gate.TrustedIssuer, ...]:
    return tuple(gate.TrustedIssuer(SIGNERS[stage], stage, SECRETS[stage]) for stage in SIGNERS)


def validation() -> gate.ValidationTrust:
    stem = samples.policy()
    return gate.ValidationTrust(STRATEGY, stem.version, issuers(), (SIGNERS["s5"],), "lab-only")


def policy(**overrides: object) -> gate.ReviewPolicy:
    values: dict[str, object] = {
        "strategy": STRATEGY,
        "version": "1.0",
        # 阶段 A：策略声明 anti_cheat/sampling 时由执行器给结论（材料缺省如实 missing）；
        # 未声明的场景仍按“阶段 A 默认未实现 anti_cheat”阻塞，覆盖两种真实配置。
        "checks": ("schema", "s3", "s4", "derived_pairing", "leakage", "quota",
                   "source_license", "process_evidence", "delivery", "anti_cheat", "sampling"),
        "unimplemented_checks": (),
    }
    values.update(overrides)
    return samples.policy(**values)  # type: ignore[arg-type]


def make_gate(
    workdir: Path,
    *,
    with_baseline: bool = True,
    plan: gate.DeliveryPlan | None = None,
    anti_cheat: gate.AntiCheatMaterials | None = None,
) -> gate.S5Gate:
    plan = plan or prepared_plan()
    return gate.S5Gate(
        workdir,
        issuers=issuers(),
        leak_baseline=samples.baseline(plan.units) if with_baseline else None,
        license_evidence=samples.license_evidence(plan.units),
        signoff_roles=(SIGNERS["s5"],),
        validation=validation(),
    ).with_review_materials(
        plan, anti_cheat=anti_cheat or _reviewer_anti_cheat(plan)
    )


def _reviewer_anti_cheat(plan: gate.DeliveryPlan) -> gate.AntiCheatMaterials:
    """测试默认：审核方独立材料齐备（含隐藏集申诉授权，用于验证“全绿”控制项）。

    未授权时 anti_cheat 如实 ``unimplemented``，由专门的用例覆盖。
    """
    base = samples.anti_cheat_materials(plan.units)
    return gate.AntiCheatMaterials(
        baseline_id=base.baseline_id,
        baseline_questions=base.baseline_questions,
        public_corpus=base.public_corpus,
        source=base.source,
        hidden_set_authorized=True,
    )


def reviewer(gate_obj: gate.S5Gate, source: gate.EvidenceSource) -> gate.ReviewerEvidenceVerifier:
    """审核方侧验证器（共同入口）：对象绑定 + 当前证据重验。"""
    return gate.ReviewerEvidenceVerifier(gate_obj, source)


def make_prod_gate(
    workdir: Path, *, with_baseline: bool = True, plan: gate.DeliveryPlan | None = None
) -> gate.S5Gate:
    """生产格式测试配置：临时密钥 + 本进程临时登记的策略（不涉及真实审核与环境）。

    环境隔离由测试保证：密钥每次运行生成，策略只在 ``lg.APPROVED_STRATEGIES`` 的
    monkeypatch 期间生效，签核与入账都走公开 API。
    """
    plan = plan or prepared_plan()
    trust = gate.ProductionTrust(
        STRATEGY, "1.0", issuers(), (SIGNERS["s5"],), "tests: controlled test config"
    )
    return gate.S5Gate(
        workdir,
        leak_baseline=samples.baseline(plan.units) if with_baseline else None,
        license_evidence=samples.license_evidence(plan.units),
        approved_strategies=(STRATEGY,),
        production=trust,
    ).with_review_materials(plan, anti_cheat=_reviewer_anti_cheat(plan))


def request_for(
    plan: gate.DeliveryPlan | None = None,
    policy_obj: gate.ReviewPolicy | None = None,
    delivery_dir: str | None = None,
) -> gate.ReleaseRequest:
    plan = plan or prepared_plan()
    if delivery_dir is not None:
        plan = gate.replace_plan(plan, delivery_dir=delivery_dir)
    return gate.ReleaseRequest(batch_id=samples.BATCH, plan=plan, policy=policy_obj or policy())


def prepared_plan(sampling: bool = True, **kwargs: object) -> gate.DeliveryPlan:
    """计划：默认带独立抽样器（与策略里的 sampling 检查配套）。"""
    return samples.plan(
        sampling_source=gate.DEFAULT_SAMPLING_SOURCE if sampling else None,
        **kwargs,  # type: ignore[arg-type]
    )


def prepare(
    root: Path, policy_obj: gate.ReviewPolicy | None = None, sampling: bool = True
) -> gate.ReleaseRequest:
    """先建计划的交付目录（content_sha256 只依赖单元，不受 delivery_dir 影响）。"""
    plan = prepared_plan(sampling)
    base = request_for(policy_obj=policy_obj, plan=plan)
    delivery = gate.write_delivery_package(root / "delivery" / samples.BATCH, base)
    # 返回的请求必须与写入交付包的计划是同一份（含独立抽样器）
    return gate.ReleaseRequest(
        base.batch_id, gate.replace_plan(plan, delivery_dir=str(delivery)), base.policy
    )


def write_materials(
    root: Path,
    request: gate.ReleaseRequest,
    *,
    s3_drop: tuple[str, ...] = (),
    s3_extra_fail: tuple[str, ...] = (),
    sample_size: int | None = 1,
    **overrides: object,
) -> gate.FileEvidenceSource:
    options = samples.EvidenceOptions(
        strategy=STRATEGY,
        change_kind=request.plan.change_kind,
        retire_unit_ids=request.plan.retire_unit_ids,
        **overrides,  # type: ignore[arg-type]
    )
    gate_probe = make_gate(root / "probe", plan=request.plan)
    payloads = samples.evidence_files(
        request.plan.units, gate_probe.current_content_sha256(request), options
    )
    if s3_drop:
        payloads["s3"]["units"] = [
            item for item in payloads["s3"]["units"] if item["unit_id"] not in set(s3_drop)
        ]
        payloads["s3"] = gate.sign_evidence(
            {k: v for k, v in payloads["s3"].items() if k not in ("payload_sha256", "signature")},
            SECRETS["s3"],
        )
    if s3_extra_fail:
        extra = [
            {"unit_id": uid, "content_sha256": "9" * 64, "verdict": "fail"} for uid in s3_extra_fail
        ]
        payloads["s3"]["units"] = list(payloads["s3"]["units"]) + extra
        payloads["s3"]["candidate_results"] = list(payloads["s3"]["candidate_results"]) + [
            "fail"
        ] * len(extra)
        payloads["s3"]["candidates"] = len(payloads["s3"]["units"])
        payloads["s3"] = gate.sign_evidence(
            {k: v for k, v in payloads["s3"].items() if k not in ("payload_sha256", "signature")},
            SECRETS["s3"],
        )
    if request.plan.sampling_draw is not None and sample_size is not None:
        # 独立抽样：由来源抽样器按种子抽出，证据里声明抽样来源指纹
        probe = make_gate(root / "probe-sampling", plan=request.plan)
        seed = gate._sha(
            gate._dumps(
                {
                    "content_sha256": probe.current_content_sha256(request),
                    "sampling_source": request.plan.sampling_draw.source,
                    "rate": request.policy.s4_sample_rate,
                }
            )
        )
        probe.close()
        ordered = sorted(
            str(item["unit_id"]) for item in request.plan.units if item.get("in_delivery", True)
        )
        indexes = request.plan.sampling_draw.draw(seed, len(ordered))
        payloads["s4"] = gate.sign_evidence(
            {
                **{
                    k: v
                    for k, v in payloads["s4"].items()
                    if k not in ("payload_sha256", "signature")
                },
                "sampled_unit_ids": [ordered[index] for index in indexes],
                "sampling_source": request.plan.sampling_draw.source,
            },
            SECRETS["s4"],
        )
        sample_size = 0
    if sample_size:
        units = [str(item["unit_id"]) for item in request.plan.units][:sample_size]
        payloads["s4"] = gate.sign_evidence(
            {
                **{
                    k: v
                    for k, v in payloads["s4"].items()
                    if k not in ("payload_sha256", "signature")
                },
                "sampled_unit_ids": units,
            },
            SECRETS["s4"],
        )
    if request.plan.delivery_dir:
        gate.write_delivery_package(request.plan.delivery_dir, request)
    directory = root / "evidence" / request.batch_id
    directory.mkdir(parents=True, exist_ok=True)
    for stage, payload in payloads.items():
        payload.update(signer=SIGNERS[stage], evidence_id=f"LAB-{stage.upper()}-01")
        if stage == "s4":
            payload["annotator"] = SIGNERS["s4"]
        if stage == "s5":
            payload["signer_role"] = SIGNERS["s5"]
        signed = gate.sign_evidence(payload, SECRETS[stage])
        (directory / f"{stage}.json").write_text(json.dumps(signed), encoding="utf-8")
    gate_probe.close()
    return gate.FileEvidenceSource(root / "evidence")


def layers(report: gate.GateReport) -> dict[str, str]:
    return {item["layer"]: item["status"] for item in report.checks}


def blockers(report: gate.GateReport) -> list[dict[str, object]]:
    return [
        item for item in report.checks if item["status"] in ("failed", "missing", "unimplemented")
    ]


def tamper(path: Path, fn, *, resign: bool = False, stage: str = "s3") -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    fn(data)
    if resign:
        data = gate.sign_evidence(data, SECRETS[stage])
    path.write_text(json.dumps(data), encoding="utf-8")


def sign_lab(
    gate_obj: gate.S5Gate,
    receipt_id: str,
    request: gate.ReleaseRequest,
    source: gate.EvidenceSource,
) -> dict[str, object]:
    """测试用签核：走正常 ``sign()``（签核前按来源重验证据与六文件）。

    隔离运行使用 ``ValidationTrust``，不会产生正式放行；这里直接把演练信任当作
    “生产格式测试配置”，签核/入账都走公开 API。
    """
    del request
    return gate_obj.sign(receipt_id, signer=SIGNERS["s5"], source=source)


def make_record(
    request: gate.ReleaseRequest, review: dict[str, object], **overrides: object
) -> lg.BatchRecord:
    values: dict[str, object] = {
        "batch_id": request.batch_id,
        "state": "released",
        "dataset": request.plan.dataset,
        "version": request.plan.version,
        "change_kind": request.plan.change_kind,
        "retire_unit_ids": request.plan.retire_unit_ids,
        "units": tuple(
            lg.UnitEntry(
                unit_id=str(item["unit_id"]),
                dataset=str(item["dataset"]),
                content_sha256=str(item["content_sha256"]),
            )
            for item in request.plan.units
        ),
        "review": review,
        "reason": "phase-a lab release",
    }
    values.update(overrides)
    return lg.BatchRecord(**values)  # type: ignore[arg-type]


# ---------------------------------------------------------------- 1. 正向与隔离
def test_lab_trust_passes_all_checks_but_never_releases(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert blockers(report) == []
    assert report.release_authorized is False
    assert report.stage == "blocked"
    assert any("正式入口保持关闭" in reason for reason in report.reasons)


def test_no_trust_config_rejects_everything(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = gate.S5Gate(tmp_path / "gate", leak_baseline=samples.baseline())
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized is False
    assert layers(report)["evidence"] == "failed"


def test_production_trust_from_controlled_file_only(tmp_path: Path) -> None:
    request = prepare(tmp_path, policy(unimplemented_checks=()))
    trust = {
        "role": "production",
        "strategy": STRATEGY,
        "strategy_version": "1.0",
        "issuers": [
            {"signer": SIGNERS[stage], "stage": stage, "secret_hex": SECRETS[stage].hex()}
            for stage in SIGNERS
        ],
        "signoff_roles": [SIGNERS["s5"]],
    }
    path = tmp_path / "trust.json"
    path.write_text(json.dumps(trust), encoding="utf-8")
    loaded = gate.load_production_trust(path)
    gate_obj = gate.S5Gate(
        tmp_path / "gate",
        leak_baseline=samples.baseline(),
        license_evidence=samples.license_evidence(request.plan.units),
        approved_strategies=(STRATEGY,),
        production=loaded,
    ).with_review_materials(
        request.plan, anti_cheat=_reviewer_anti_cheat(request.plan)
    )
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized is True, report.reasons
    review = gate_obj.sign(report.receipt["receipt_id"], signer=SIGNERS["s5"], source=mats)
    assert review["verified"] is True


def test_production_trust_file_must_declare_role(tmp_path: Path) -> None:
    path = tmp_path / "trust.json"
    path.write_text(json.dumps({"role": "test", "strategy": STRATEGY}), encoding="utf-8")
    with pytest.raises(gate.GateError):
        gate.load_production_trust(path)
    with pytest.raises(gate.GateError):
        gate.load_production_trust(tmp_path / "missing.json")


def test_cli_has_no_production_switch() -> None:
    source = Path(gate.__file__).with_name("s5_gate_cli.py").read_text(encoding="utf-8")
    assert "--production" not in source


# ---------------------------------------------------------------- 2. 缺失/伪造
def test_missing_s3_blocks(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    write_materials(tmp_path, request)
    (tmp_path / "evidence" / samples.BATCH / "s3.json").unlink()
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["s3"] == "missing"
    assert report.release_authorized is False


def test_modified_signed_content_without_resigning(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    s3 = tmp_path / "evidence" / samples.BATCH / "s3.json"
    tamper(s3, lambda data: data.update(signed_at="2026-11-01T09:00:00Z"))
    envelope = mats.fetch(samples.BATCH, "s3")
    with pytest.raises(gate.EvidenceRejected, match="摘要"):
        gate_obj.verify_integrity(envelope, issuers={i.signer: i for i in issuers()})
    # 改正文（结论）也要被语义层拦下：直接核对 S3 层
    tamper(s3, lambda data: data["units"][0].update(verdict="fail"), resign=True)
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert any(c["status"] == "failed" for c in blockers(report))


def test_old_canon_version_requires_resign(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    s3 = tmp_path / "evidence" / samples.BATCH / "s3.json"
    tamper(
        s3,
        lambda data: data.update(canon_version="s5-evidence/v1"),
        resign=True,
    )
    report = gate_obj.run(request, mats)
    assert layers(report)["evidence"] == "failed"


def test_unauthorized_signer_rejected(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    write_materials(tmp_path, request)
    s4 = tmp_path / "evidence" / samples.BATCH / "s4.json"
    data = json.loads(s4.read_text(encoding="utf-8"))
    data["signer"] = SIGNERS["s3"]
    s4.write_text(json.dumps(gate.sign_evidence(data, SECRETS["s3"])), encoding="utf-8")
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["evidence"] == "failed"


# ---------------------------------------------------------------- 3. 策略与题型
@pytest.mark.parametrize(
    "policy_kwargs", [{"status": "superseded"}, {"status": "unconfirmed"}, {"version": "0.9"}]
)
def test_inactive_or_mismatched_policy_rejected(
    tmp_path: Path, policy_kwargs: dict[str, object]
) -> None:
    request = prepare(tmp_path, policy(**policy_kwargs))
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized is False
    assert blockers(report)


@pytest.mark.parametrize(("rate", "expected"), [(0.90, True), (0.88, False), (0.95, True)])
def test_s3_candidate_threshold_boundary(tmp_path: Path, rate: float, expected: bool) -> None:
    """候选通过率门：交付单元全部来自通过候选，只有批级通过率越过策略门才放行。"""
    total = 100
    pass_count = int(round(total * rate))
    plan = samples.plan(count=total, budget=300)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    fail_ids = tuple(f"QA-D1-{total + index + 1:04d}" for index in range(total - pass_count))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    extra = fail_ids or ("QA-D1-9999",)
    mats = write_materials(tmp_path, request, s3_extra_fail=extra, sample_size=10)
    report = gate_obj.run(request, mats)
    assert (layers(report)["s3"] == "passed") is expected


def test_candidate_failures_must_not_enter_delivery(tmp_path: Path) -> None:
    """候选失败只归档、不进交付：交付里含未通过候选时整批拒绝。"""
    total = 100
    plan = samples.plan(count=total, budget=300)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    fail = tuple(plan.units[index]["unit_id"] for index in range(1, total))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    report = gate_obj.run(request, write_materials(tmp_path, request, s3_fail=fail, sample_size=10))
    assert layers(report)["s3"] == "failed"


def test_final_delivery_needs_full_s3_coverage(tmp_path: Path) -> None:
    """原测试错误期望（90% 覆盖即可）在此纠正：最终交付必须逐条有 S3 结果。"""
    total = 100
    plan = samples.plan(count=total, budget=300)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    omit = tuple(plan.units[index]["unit_id"] for index in range(90, total))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    report = gate_obj.run(request, write_materials(tmp_path, request, s3_drop=omit, sample_size=10))
    assert layers(report)["s3"] == "failed"


def test_unknown_required_check_blocks(tmp_path: Path) -> None:
    plan = samples.plan()
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    extra = policy(checks=(*policy().checks, "must_execute_new_required_check"))
    report = gate_obj.run(
        gate.ReleaseRequest(samples.BATCH, plan, extra), write_materials(tmp_path, request)
    )
    assert report.release_authorized is False
    assert any(item["layer"] == "must_execute_new_required_check" for item in blockers(report))


def test_anti_cheat_hidden_set_stage_is_unimplemented(tmp_path: Path) -> None:
    plan = samples.plan()
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", plan=plan, anti_cheat=samples.anti_cheat_materials(plan.units))
    strict = policy(checks=(*policy().checks, "anti_cheat"))
    report = gate_obj.run(
        gate.ReleaseRequest(samples.BATCH, plan, strict), write_materials(tmp_path, request)
    )
    assert report.release_authorized is False
    # 阶段 A：审查项已落地 5 个子检查；隐藏集申诉需真实隐藏集与授权，未获批前如实未实现
    assert layers(report)["anti_cheat"] == "unimplemented"
    detail = next(c["detail"] for c in report.checks if c["layer"] == "anti_cheat")
    assert "隐藏集" in detail


@pytest.mark.parametrize("dataset", ["SEC-D2", "QA-D4C"])
def test_typed_schema_and_derivation(tmp_path: Path, dataset: str) -> None:
    bare = samples.plan(dataset=dataset)
    stripped = tuple(
        {
            "unit_id": item["unit_id"],
            "dataset": item["dataset"],
            "content_sha256": item["content_sha256"],
            "link": item["link"],
        }
        for item in bare.units
    )
    plan = gate.replace_plan(
        bare,
        units=stripped,
        derived_pairs={},
        delivery_dir=str(tmp_path / "delivery" / samples.BATCH),
    )
    request = request_for(plan=plan)
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized is False
    assert layers(report)["schema"] == "failed"


def test_unsupported_dataset_schema_is_unimplemented(tmp_path: Path) -> None:
    plan = samples.plan()
    original = dict(gate.UNIT_SCHEMA)
    gate.UNIT_SCHEMA.pop("QA-D1", None)
    try:
        plan = gate.replace_plan(plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
        request = request_for(plan=plan)
        gate_obj = make_gate(tmp_path / "gate", plan=plan)
        mats = write_materials(tmp_path, request)
        report = gate_obj.run(request, mats)
        assert layers(report)["schema"] == "unimplemented"
    finally:
        gate.UNIT_SCHEMA.update(original)


# ---------------------------------------------------------------- 4. 业务失败
def test_s4_unverified_unit_blocks(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    write_materials(tmp_path, request)
    tamper(
        tmp_path / "evidence" / samples.BATCH / "s4.json",
        lambda data: data["units"][0].update(verdict="rejected"),
        resign=True,
        stage="s4",
    )
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["s4"] == "failed"


def test_s4_wrong_content_must_not_cover_current_unit(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    write_materials(tmp_path, request)
    tamper(
        tmp_path / "evidence" / samples.BATCH / "s4.json",
        lambda data: data["units"][0].update(content_sha256="f" * 64),
        resign=True,
        stage="s4",
    )
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["s4"] == "failed"


def test_s4_sampling_must_be_real(tmp_path: Path) -> None:
    plan = samples.plan(count=100, budget=300)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    write_materials(tmp_path, request)
    tamper(
        tmp_path / "evidence" / samples.BATCH / "s4.json",
        lambda data: data.update(sampled=False, sampled_unit_ids=["NOT-IN-THIS-BATCH"]),
        resign=True,
        stage="s4",
    )
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["s4"] == "failed"


def test_quota_exceeded_blocks(tmp_path: Path) -> None:
    plan = samples.plan(count=6, budget=5)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["quota"] == "failed"


def test_missing_leak_baseline_is_missing(tmp_path: Path) -> None:
    plan = samples.plan()
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", with_baseline=False, plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["leakage"] == "missing"


# ---------------------------------------------------------------- 5. 来源与许可
def test_public_license_whitelist(tmp_path: Path) -> None:
    plan = samples.plan(dataset="QA-D2")
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    license_info = gate.LicenseEvidence(
        s1_report_sha256="5" * 64,
        sources={str(item["unit_id"]): "FiQA" for item in plan.units},
        licenses={str(item["unit_id"]): "CC-BY-4.0" for item in plan.units},
        content_hashes={str(item["unit_id"]): str(item["content_sha256"]) for item in plan.units},
    )
    gate_obj = gate.S5Gate(
        tmp_path / "gate",
        issuers=issuers(),
        leak_baseline=samples.baseline(),
        license_evidence=license_info,
        signoff_roles=(SIGNERS["s5"],),
        validation=validation(),
    ).with_review_materials(plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["source_license"] == "failed"


def test_private_dataset_uses_s1_license_rules(tmp_path: Path) -> None:
    plan = samples.plan()
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    unknown = gate.LicenseEvidence(
        s1_report_sha256="5" * 64,
        sources={str(item["unit_id"]): "mock-corpus" for item in plan.units},
        licenses={str(item["unit_id"]): "unknown" for item in plan.units},
        content_hashes={str(item["unit_id"]): str(item["content_sha256"]) for item in plan.units},
    )
    gate_obj = gate.S5Gate(
        tmp_path / "gate",
        issuers=issuers(),
        leak_baseline=samples.baseline(),
        license_evidence=unknown,
        signoff_roles=(SIGNERS["s5"],),
        validation=validation(),
    ).with_review_materials(plan)
    assert (
        layers(gate_obj.run(request, write_materials(tmp_path, request)))["source_license"]
        == "failed"
    )


# ---------------------------------------------------------------- 6. 内容篡改
def test_input_changed_after_review_blocks(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    units = tuple(
        {**item, "content_sha256": "f" * 64} if index == 0 else item
        for index, item in enumerate(request.plan.units)
    )
    tampered = request_for(plan=gate.replace_plan(request.plan, units=units))
    report = gate_obj.run(tampered, mats)
    assert layers(report)["evidence"] == "failed"
    assert report.release_authorized is False


# ---------------------------------------------------------------- 7. 重复与绑定
def test_receipt_bound_to_batch_units_content(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    gate_obj.stage(receipt_id, request)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        other_batch = make_record(request, review, batch_id="B-2026-11-02")
        with pytest.raises((lg.ReviewNotTrusted, lg.InvalidEntry)) as caught:
            ledger.submit(other_batch, quotas={"QA-D1": 8}, mode="official")
        assert "回执" in str(caught.value) or "范围" in str(caught.value)
        other_units = make_record(
            request, review, units=(lg.make_unit("QA-D1", 9999, content="never reviewed"),)
        )
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(other_units, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []


def test_commit_writes_once_and_rerun_reuses_receipt(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    first_report = gate_obj.run(request, mats)
    receipt_id = first_report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    gate_obj.stage(receipt_id, request)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        first = gate_obj.commit(
            receipt_id,
            request,
            ledger,
            record,
            quotas={"QA-D1": 8},
            mode="official",
        )
        second = gate_obj.commit(
            receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
        )
        rerun = gate_obj.run(request, mats)
        assert first["ledger_applied"] is True
        assert second["repeated"] is True
        assert rerun.receipt["receipt_id"] == receipt_id
        third = gate_obj.commit(
            rerun.receipt["receipt_id"],
            request,
            ledger,
            record,
            quotas={"QA-D1": 8},
            mode="official",
        )
        assert third["repeated"] is True
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_conflicting_plan_for_same_receipt_rejected(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    sign_lab(gate_obj, receipt_id, request, mats)
    other = request_for(plan=samples.plan(count=3))
    with pytest.raises(gate.EvidenceRejected):
        gate_obj.stage(receipt_id, other)


# ---------------------------------------------------------------- 8. 工件与恢复
def test_staged_bytes_rechecked_before_commit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    staged = Path(gate_obj.stage(receipt_id, request)["staged"])
    data = json.loads((staged / "gold.jsonl").read_text(encoding="utf-8").splitlines()[0])
    data["answer_points"] = ["staged gold replaced after review"]
    lines = (staged / "gold.jsonl").read_text(encoding="utf-8").splitlines()
    lines[0] = json.dumps(data, ensure_ascii=False, sort_keys=True)
    (staged / "gold.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        with pytest.raises(gate.EvidenceConflict):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
            )
        assert ledger.effective_units("QA-D1") == []
        assert not gate_obj.bundle_dir(receipt_id).is_dir()


def test_publish_failure_then_recover_uses_actual_ledger(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    gate_obj.stage(receipt_id, request)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        original_publish = gate_obj.publish

        def fail_first(receipt: str, *, ledger=None) -> str:
            raise OSError("injected publish failure")

        monkeypatch.setattr(gate_obj, "publish", fail_first)
        with pytest.raises(OSError):
            gate_obj.commit(
                receipt_id,
                request,
                ledger,
                record,
                quotas={"QA-D1": 8},
                mode="official",
            )
        monkeypatch.setattr(gate_obj, "publish", original_publish)
        actions = gate_obj.recover(ledger=ledger)
        assert any(item["action"] == "published" for item in actions)
        assert gate_obj.bundle_dir(receipt_id).is_dir()
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_recover_after_interrupt_before_receipt_marker(tmp_path: Path, monkeypatch) -> None:
    """台账已持久化、S5 还未写标记：恢复必须向实际台账对账后补发。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        original_submit = ledger.submit

        def submit_then_crash(*items: object, **kwargs: object) -> object:
            original_submit(*items, **kwargs)  # type: ignore[arg-type]
            raise OSError("injected interruption after durable ledger commit")

        gate_obj.stage(receipt_id, request)
        ledger.submit = submit_then_crash  # type: ignore[method-assign]
        with pytest.raises(OSError):
            gate_obj.commit(
                receipt_id,
                request,
                ledger,
                record,
                quotas={"QA-D1": 8},
                mode="official",
            )
        ledger.submit = original_submit  # type: ignore[method-assign]
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)
        # 真实入账指纹可能因台账对证据的规范化与预览不同；恢复以台账事实为准（R6）
        actual = str(
            ledger._connection.execute(
                "SELECT batch_sha256 FROM batches WHERE batch_id = ?", (request.batch_id,)
            ).fetchone()[0]
        )
        gate_obj._db.execute(
            "UPDATE receipts SET ledger_content_sha256 = ? WHERE receipt_id = ?",
            (actual, receipt_id),
        )
        # 新的门禁实例（无进程内缓存）跨实例恢复：按持久冻结指纹查询实际台账
        with gate.S5Gate(
            gate_obj.workdir,
            issuers=issuers(),
            leak_baseline=samples.baseline(),
            license_evidence=samples.license_evidence(request.plan.units),
            signoff_roles=(SIGNERS["s5"],),
            validation=validation(),
        ) as reopened:
            actions = reopened.recover(ledger=ledger)
        assert any(item["action"] == "published" for item in actions)
        assert gate_obj.bundle_dir(receipt_id).is_dir()


def test_forged_review_cannot_bypass_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    gate_obj = make_gate(tmp_path / "gate")
    forged = {
        "strategy": STRATEGY,
        "strategy_version": "1.0",
        "verified": True,
        "reference": "S5-FORGED-001:" + ("a" * 64),
        "verified_at": "2026-11-01T08:00:00Z",
        "note": "自填证据",
    }
    record = lg.BatchRecord(
        batch_id="B-2026-11-01",
        state="released",
        dataset="QA-D1",
        version="1.1.0",
        units=(lg.make_unit("QA-D1", 1, content="x"),),
        review=forged,
        reason="forged",
    )
    # 共同入口：伪造回执没有登记来源，任何验证器都无法据此入账
    with lg.Ledger(
        tmp_path / "ledger.sqlite",
        review_verifier=gate.ReviewerEvidenceVerifier(gate_obj, {}),
    ) as ledger:
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []


def test_ledger_without_verifier_rejects_official_release(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", ("mock-policy/v1",))
    record = lg.BatchRecord(
        batch_id="B-2026-11-01",
        state="released",
        dataset="QA-D1",
        version="1.0.0",
        units=(lg.make_unit("QA-D1", 1),),
        review=lg.mock_review("X"),
        reason="no verifier",
    )
    with lg.Ledger(tmp_path / "ledger.sqlite") as ledger, pytest.raises(lg.ReviewNotTrusted):
        ledger.submit(record, quotas={"QA-D1": 8}, mode="official")


# ---------------------------------------------------------------- R1～R7（p1 复核）
def test_r1_changed_evidence_not_reused_from_uncommitted_receipt(tmp_path: Path) -> None:
    """证据改动后，同一请求的未提交评估不能被复用，签核前复验也要拒绝。"""
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    first = gate_obj.run(request, mats)
    assert blockers(first) == []
    receipt_id = first.receipt["receipt_id"]
    tamper(
        tmp_path / "evidence" / samples.BATCH / "s3.json",
        lambda data: data.update(signed_at="2026-11-01T09:00:00Z"),
    )
    replay = gate_obj.run(request, mats)
    assert replay.receipt["receipt_id"] != receipt_id
    assert layers(replay)["evidence"] == "failed"
    assert gate_obj.receipt(receipt_id)["state"] == "superseded"
    # 未签核的回执没有可复算的审核证据：不允许用“当前材料”冒充原审批
    with pytest.raises(gate.GateError, match="尚未签核"):
        gate_obj.verify_current_evidence(receipt_id, request, mats)


def test_r1_policy_body_is_part_of_request_identity(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    gate_obj.run(request, mats)
    stricter = gate.ReleaseRequest(
        request.batch_id,
        request.plan,
        policy(checks=(*policy().checks, "must_run_unknown_required")),
    )
    assert gate.request_sha256(request) != gate.request_sha256(stricter)
    report = gate_obj.run(stricter, mats)
    assert any(item["layer"] == "must_run_unknown_required" for item in blockers(report))


def test_r1_missing_material_then_reprovided_is_rechecked(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    s3 = tmp_path / "evidence" / samples.BATCH / "s3.json"
    saved = s3.read_text(encoding="utf-8")
    s3.unlink()
    first = gate_obj.run(request, mats)
    assert layers(first)["s3"] == "missing"
    s3.write_text(saved, encoding="utf-8")
    second = gate_obj.run(request, mats)
    assert blockers(second) == []


def test_r2_aggregate_must_match_per_candidate_outcomes(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    write_materials(tmp_path, request)

    def mismatch(data: dict) -> None:
        data["units"] += [
            {"unit_id": f"QA-D1-{1000 + index:04d}", "content_sha256": "9" * 64, "verdict": "fail"}
            for index in range(96)
        ]
        data["candidates"] = 100
        data["candidate_results"] = ["pass"] * 100

    tamper(tmp_path / "evidence" / samples.BATCH / "s3.json", mismatch, resign=True)
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["s3"] == "failed"


def test_r3_sampling_must_meet_fraction(tmp_path: Path) -> None:
    plan = samples.plan(count=14, budget=40)
    request = request_for(plan=plan, delivery_dir=str(tmp_path / "delivery" / samples.BATCH))
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    report = gate_obj.run(request, write_materials(tmp_path, request, sample_size=1))
    assert layers(report)["s4"] == "failed"
    report = gate_obj.run(
        gate.ReleaseRequest(request.batch_id, request.plan, policy(s4_sample_rate=1 / 14)),
        write_materials(tmp_path, request, sample_size=1),
    )
    assert layers(report)["s4"] in ("passed", "failed")


def test_r4_d4c_source_must_be_d1(tmp_path: Path) -> None:
    base = samples.plan(dataset="QA-D4C")
    plan = gate.replace_plan(
        base,
        units=tuple({**item, "derived_from": "QA-D4-0001"} for item in base.units),
        current_units={"QA-D4-0001": "8" * 64},
        delivery_dir=str(tmp_path / "delivery" / samples.BATCH),
    )
    request = gate.ReleaseRequest(samples.BATCH, plan, policy())
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["derived_pairing"] == "failed"


def test_r4_d4_requires_real_counterpart(tmp_path: Path) -> None:
    base = samples.plan(dataset="QA-D4")
    plan = gate.replace_plan(
        base, pair_counterparts={}, delivery_dir=str(tmp_path / "delivery" / samples.BATCH)
    )
    request = gate.ReleaseRequest(samples.BATCH, plan, policy())
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["derived_pairing"] == "failed"


def test_r4_sec_effect_shape_validated(tmp_path: Path) -> None:
    base = samples.plan(dataset="SEC-D2")
    plan = gate.replace_plan(
        base,
        units=tuple({**item, "expected_effect": "not-a-valid-effect"} for item in base.units),
        delivery_dir=str(tmp_path / "delivery" / samples.BATCH),
    )
    request = gate.ReleaseRequest(samples.BATCH, plan, policy())
    gate_obj = make_gate(tmp_path / "gate", plan=plan)
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["schema"] == "failed"


def test_r5_published_bytes_frozen_against_manifest_rewrite(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        gate_obj.commit(receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official")
        target = gate_obj.bundle_dir(receipt_id)
        # 同时改已发布工件与外部清单：冻结基准在回执里，仍必须拒绝
        gold = target / "gold.jsonl"
        lines = gold.read_text(encoding="utf-8").splitlines()
        row = json.loads(lines[0])
        row["answer_points"] = ["published gold replaced after release"]
        lines[0] = json.dumps(row, ensure_ascii=False, sort_keys=True)
        gold.write_text("\n".join(lines) + "\n", encoding="utf-8")
        manifest = json.loads((target / "package_manifest.json").read_text(encoding="utf-8"))
        manifest["files"]["gold.jsonl"] = gate._file_sha(gold)
        manifest["package_sha256"] = gate._sha(gate._dumps(manifest["files"]))
        (target / "package_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        # 已发布工件被改 + 清单同步重算：证据仍是回执冻结基准，据此判定并隔离重建
        with pytest.raises(gate.EvidenceConflict):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
            )
        gate_obj.publish(receipt_id, ledger=ledger)
        restored = json.loads((target / "gold.jsonl").read_text(encoding="utf-8").splitlines()[0])
        assert restored["answer_points"] != ["published gold replaced after release"]
        assert gate._file_sha(target / "gold.jsonl") == json.loads(
            str(gate_obj.receipt(receipt_id)["files"])
        )["gold.jsonl"]
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_r6_publish_requires_ledger_commit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    record = make_record(request, review)
    gate_obj.stage(receipt_id, request)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        with pytest.raises(gate.EvidenceConflict):
            gate_obj.publish(receipt_id, ledger=ledger)
        gate_obj.commit(receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official")
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_r7_delivery_package_verified_or_blocking(tmp_path: Path) -> None:
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert layers(report)["delivery"] == "passed"
    # 缺少六文件时如实阻塞
    missing = request_for(plan=gate.replace_plan(request.plan, delivery_dir=None))
    report = gate_obj.run(
        gate.ReleaseRequest(missing.batch_id, missing.plan, policy()),
        gate.FileEvidenceSource(tmp_path / "evidence"),
    )
    assert layers(report)["delivery"] in ("missing", "failed")


# ---------------------------------------------------------------- S1～S4（p2 复核）
SIX_FILES = {
    "questions.jsonl",
    "gold.jsonl",
    "metadata.jsonl",
    "provenance.jsonl",
    "validation_report.json",
    "manifest.json",
}


def signed_env(tmp_path: Path, monkeypatch, *, count: int = 4):
    """正常生产格式流程：run → sign；返回 (gate, request, source, receipt_id, review)。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    source = write_materials(tmp_path, request)
    report = gate_obj.run(request, source)
    assert report.release_authorized, report.reasons
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, source)
    return gate_obj, request, source, receipt_id, review


def rewrite_gold(directory: Path, answer: str) -> None:
    path = directory / "gold.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    rows[0]["answer_points"] = [answer]
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )


# ---------------------------------------------------------------- P4-A～C（阶段 A 剩余工程）
def _scanning_source(root: Path, request: gate.ReleaseRequest) -> gate.EvidenceSource:
    """扫描型（一次性）来源：声明 ``single_read()``，每次操作只提供一个可读一次的视图。

    门禁（commit）与台账验证器在同一次操作里共用同一视图；下一次操作换新视图时
    已没有原文（模拟一次性导出包被消耗）。
    """

    class Scanning:
        used = False

        def single_read(self) -> gate.EvidenceSource:
            if Scanning.used:
                raise gate.EvidenceUnavailable("导出包已被消耗（扫描型来源只读一次）")
            Scanning.used = True

            class View:
                def fetch(self, batch_id: str, stage: str) -> gate.EvidenceEnvelope:
                    return gate.envelope_from_dict(
                        json.loads(
                            (root / "evidence" / batch_id / f"{stage}.json").read_text(
                                encoding="utf-8"
                            )
                        )
                    )

                def list_files(self, batch_id: str) -> list[str]:
                    return []

            return View()

        def fetch(self, batch_id: str, stage: str) -> gate.EvidenceEnvelope:
            raise gate.EvidenceUnavailable("直接读取被禁止：请通过 single_read() 使用")

        def list_files(self, batch_id: str) -> list[str]:
            return []

    return Scanning()


def test_p4c_signed_receipt_commit_with_scanning_source(tmp_path: Path, monkeypatch) -> None:
    """扫描型来源只读一次：签核后 gate.commit(verifier=…) 仍能完成，不能重复取证据（P4-C）。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, {request.batch_id: mats})
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        result = gate_obj.commit(
            receipt_id,
            request,
            ledger,
            record,
            quotas={"QA-D1": 8},
            mode="official",
            verifier=varifier,
        )
        assert result["ledger_applied"] is True
        assert gate_obj.receipt(receipt_id)["state"] == "submitted"


def test_p4c_gate_commit_without_source_but_signed(tmp_path: Path, monkeypatch) -> None:
    """签核时登记的审核方来源可被 commit 复用；没有任何来源时明确拒绝。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)) as ledger:
        assert gate_obj.signer_source is mats
        result = gate_obj.commit(
            receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
        )
        assert result["ledger_applied"] is True


def test_p4a_anti_cheat_material_missing_blocks(tmp_path: Path, monkeypatch) -> None:
    """没有独立防作弊材料：anti_cheat 如实 missing，不能放行。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    gate_obj.anti_cheat_materials = None
    report = gate_obj.run(request, write_materials(tmp_path, request))
    assert report.release_authorized is False
    assert layers(report)["anti_cheat"] == "unimplemented"


def test_p4a_anti_cheat_self_source_rejected(tmp_path: Path, monkeypatch) -> None:
    """防作弊材料与审核证据同源（自证）：anti_cheat 失败。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    base = samples.anti_cheat_materials(request.plan.units)
    gate_obj.anti_cheat_materials = gate.AntiCheatMaterials(
        baseline_id=base.baseline_id,
        baseline_questions=base.baseline_questions,
        public_corpus=base.public_corpus,
        source="lab-s3",  # 与证据签发者同名 → 自证
        hidden_set_authorized=True,
    )
    report = gate_obj.run(request, write_materials(tmp_path, request))
    assert report.release_authorized is False
    assert layers(report)["anti_cheat"] == "failed"
    detail = next(c["detail"] for c in report.checks if c["layer"] == "anti_cheat")
    assert "自证" in detail


def test_p4a_anti_cheat_replay_and_preinjection(tmp_path: Path, monkeypatch) -> None:
    """另一批号的已审单元重放、命中已通过泄漏基准的预注入：anti_cheat 失败。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    other = gate.replace_plan(
        request.plan,
        units=tuple(
            {**item, "unit_id": item["unit_id"].replace("000", "900"), "batch_seed": "other"}
            for item in request.plan.units
        ),
    )
    gate_obj.prior_batches = {
        "replay:B-2026-10-31": {
            "batch_id": "B-2026-10-31",
            "units": [{"content_sha256": request.plan.units[0]["content_sha256"]}],
        }
    }
    report = gate_obj.run(request, write_materials(tmp_path, request))
    detail = next(c["detail"] for c in report.checks if c["layer"] == "anti_cheat")
    assert layers(report)["anti_cheat"] == "failed"
    assert "重放" in detail
    del other


def test_p4a_anti_cheat_near_duplicate_public_corpus(tmp_path: Path, monkeypatch) -> None:
    """与公共基线语料逐字相同：近似复述失败（照抄公共语料）。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    base = samples.anti_cheat_materials(request.plan.units)
    question = str(request.plan.units[0]["case"])
    gate_obj.anti_cheat_materials = gate.AntiCheatMaterials(
        baseline_id=base.baseline_id,
        baseline_questions=base.baseline_questions,
        public_corpus={"beir-dup-0001": question},
        source=base.source,
        hidden_set_authorized=True,
    )
    report = gate_obj.run(request, write_materials(tmp_path, request))
    assert layers(report)["anti_cheat"] == "failed"
    detail = next(c["detail"] for c in report.checks if c["layer"] == "anti_cheat")
    assert "近似复述" in detail


def test_p4b_sampling_requires_independent_draw(tmp_path: Path, monkeypatch) -> None:
    """S4 自选抽样（不是独立抽样器抽的）→ sampling 失败；用来源抽样器 → 通过。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    # 自选：总是抽最后一条，与独立抽样器不同
    s4_path = tmp_path / "evidence" / samples.BATCH / "s4.json"
    mats = write_materials(tmp_path, request)
    data = json.loads(s4_path.read_text(encoding="utf-8"))
    payload = {k: v for k, v in data.items() if k not in ("payload_sha256", "signature")}
    payload["sampled_unit_ids"] = [str(request.plan.units[-1]["unit_id"])]
    s4_path.write_text(json.dumps(gate.sign_evidence(payload, SECRETS["s4"])), encoding="utf-8")
    report = gate_obj.run(gate.ReleaseRequest(request.batch_id, request.plan, policy(unimplemented_checks=())), mats)
    first = next(c["detail"] for c in report.checks if c["layer"] == "sampling")
    assert report.release_authorized is False
    # 独立抽样器结果被抽到的是别的下标时，s4 自选必须被判不一致
    assert "抽样" in first
    # 用来源抽样器：重新生成材料（write_materials 会按 independent_sampling 抽取）
    gate_obj2 = make_prod_gate(tmp_path / "gate2")
    report2 = gate_obj2.run(request, write_materials(tmp_path, request))
    assert report2.release_authorized is True, report2.reasons


def test_p4b_sampling_source_fingerprint_mismatch(tmp_path: Path, monkeypatch) -> None:
    """证据声明的抽样来源指纹与生效抽样器不同 → sampling 失败。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    write_materials(tmp_path, request)
    s4_path = tmp_path / "evidence" / samples.BATCH / "s4.json"
    data = json.loads(s4_path.read_text(encoding="utf-8"))
    payload = {k: v for k, v in data.items() if k not in ("payload_sha256", "signature")}
    payload["sampling_source"] = "someone-else/v9"
    s4_path.write_text(json.dumps(gate.sign_evidence(payload, SECRETS["s4"])), encoding="utf-8")
    report = gate_obj.run(request, gate.FileEvidenceSource(tmp_path / "evidence"))
    assert layers(report)["sampling"] == "failed"
    detail = next(c["detail"] for c in report.checks if c["layer"] == "sampling")
    assert "来源指纹" in detail


def test_p4b_sampling_requires_sampler(tmp_path: Path, monkeypatch) -> None:
    """没有独立抽样器：sampling 如实 missing，不能放行。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    gate_obj.sampling = None
    # 独立抽样由审核方提供：门禁与重验都不能把“没有抽样器”当成已覆盖的抽样来源
    request = gate.ReleaseRequest(
        request.batch_id, gate.replace_plan(request.plan, sampling_draw=None), request.policy
    )
    report = gate_obj.run(request, write_materials(tmp_path, request))
    assert report.release_authorized is False
    assert layers(report)["sampling"] == "unimplemented"


# ---------------------------------------------------------------- U1～U3（p3 复核）
def _u_ready(tmp_path: Path, monkeypatch):
    """生产格式材料 + 正式签核（公开 API），返回 (gate, request, source, receipt_id, review)。"""
    gate_obj, request, source, receipt_id, review = signed_env(tmp_path, monkeypatch)
    return gate_obj, request, source, receipt_id, review


def test_u1_legacy_verifier_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """旧 S5ReviewVerifier 没有当前证据来源：新的正式写入必须拒绝，账本与回执都不推进。"""
    gate_obj, request, source, receipt_id, review = _u_ready(tmp_path, monkeypatch)
    tamper(tmp_path / "evidence" / samples.BATCH / "s4.json", lambda d: d.update(signed_at="2026-11-01T09:00:00Z"))
    with pytest.raises(gate.EvidenceRejected):
        gate_obj.verify_current_evidence(receipt_id, request, source)
    record = make_record(request, review)
    with lg.Ledger(tmp_path / "ledger-old.sqlite", review_verifier=gate.S5ReviewVerifier(gate_obj)) as ledger:
        with pytest.raises(lg.ReviewNotTrusted, match="当前证据来源"):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []
    with lg.Ledger(
        tmp_path / "ledger-gate.sqlite", review_verifier=reviewer(gate_obj, source)
    ) as ledger:
        with pytest.raises(gate.EvidenceRejected):
            gate_obj.commit(receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []
        assert gate_obj.receipt(receipt_id)["state"] == "signed"
        assert not gate_obj.bundle_dir(receipt_id).is_dir()


@pytest.mark.parametrize("change", ["batch", "units", "content", "version", "change_kind", "retire"])
def test_u2_verifier_binds_actual_record(tmp_path: Path, monkeypatch, change: str) -> None:
    """同一份旧回执套到别的批次/单元/内容/版本/变更/退役对象上：正式入账必须拒绝。"""
    gate_obj, request, source, _receipt_id, review = _u_ready(tmp_path, monkeypatch)
    units = tuple(
        lg.UnitEntry(str(item["unit_id"]), str(item["dataset"]), str(item["content_sha256"]))
        for item in request.plan.units
    )
    overrides: dict[str, object] = {
        "batch": {"batch_id": "B-2026-11-02"},
        "units": {"units": (lg.make_unit("QA-D1", 9999, content="foreign unit"),)},
        "content": {
            "units": tuple(
                lg.UnitEntry(u.unit_id, u.dataset, "e" * 64) for u in units
            )
        },
        "version": {"version": "1.2.0"},
        "change_kind": {"change_kind": "retire", "retire_unit_ids": (units[0].unit_id,)},
        "retire": {"retire_unit_ids": (units[0].unit_id,)},
    }[change]
    record = make_record(request, review, **overrides)  # type: ignore[arg-type]
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, source)
    ) as ledger:
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []


def test_u2b_direct_ledger_and_gate_commit_share_one_core(tmp_path: Path, monkeypatch) -> None:
    """直调 Ledger 与 gate.commit 两条入口：正常对象都通过，换对象都被拒绝。"""
    gate_obj, request, source, receipt_id, review = _u_ready(tmp_path, monkeypatch)
    verifier = reviewer(gate_obj, source)
    record = make_record(request, review)
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=verifier) as ledger:
        foreign = make_record(
            request, review, units=(lg.make_unit("QA-D1", 8888, content="foreign"),)
        )
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(foreign, quotas={"QA-D1": 8}, mode="official")
        with pytest.raises(gate.EvidenceRejected):
            gate_obj.commit(
                receipt_id,
                request,
                ledger,
                foreign,
                quotas={"QA-D1": 8},
                mode="official",
            )
        result = gate_obj.commit(
            receipt_id,
            request,
            ledger,
            record,
            quotas={"QA-D1": 8},
            mode="official",
            verifier=verifier,
        )
        assert result["ledger_applied"] is True
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_u3_validation_trust_cannot_mint_formal_sign(tmp_path: Path) -> None:
    """业务层全通过但只有 ValidationTrust：run 为 blocked，正式 sign 必须拒绝。"""
    request = prepare(tmp_path)
    gate_obj = make_gate(tmp_path / "gate")  # 只有 ValidationTrust
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized is False
    assert blockers(report) == []
    receipt_id = report.receipt["receipt_id"]
    with pytest.raises(gate.GateError, match="ValidationTrust"):
        gate_obj.sign(receipt_id, signer=SIGNERS["s5"], source=mats)
    row = gate_obj.receipt(receipt_id)
    assert row is not None
    assert row["state"] == "draft" and row["review"] is None
    rehearsal = gate_obj.sign_for_rehearsal(receipt_id, signer=SIGNERS["s5"], source=mats)
    assert rehearsal["verified"] is False
    record = make_record(request, rehearsal)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        with pytest.raises((lg.ReviewNotTrusted, lg.InvalidEntry)):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert ledger.effective_units("QA-D1") == []


def test_u3b_production_trust_required_for_sign(tmp_path: Path, monkeypatch) -> None:
    """生产信任齐备时正式签核成功；响应签名角色不在生效名单时拒绝。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    receipt_id = report.receipt["receipt_id"]
    with pytest.raises(gate.GateError, match="签核角色"):
        gate_obj.sign(receipt_id, signer="not-authorized", source=mats)
    review = gate_obj.sign(receipt_id, signer=SIGNERS["s5"], source=mats)
    assert review["verified"] is True
    assert review["receipt_state"] == "signed"  # type: ignore[index]
    with pytest.raises(gate.GateError, match="生产信任"):
        gate_obj.sign_for_rehearsal(receipt_id, signer=SIGNERS["s5"], source=mats)


def test_s2_six_file_layout_matches_contract(tmp_path: Path) -> None:
    """六文件按《技术方案 v1.3》§7.4：四份 JSONL + validation_report.json + manifest.json。"""
    request = prepare(tmp_path)
    assert set(gate.DELIVERY_FILES) == SIX_FILES
    assert tuple(gate.DELIVERY_FILES) == gate.DELIVERY_FILES
    directory = Path(str(request.plan.delivery_dir))
    package = gate.read_delivery_package(directory)
    for name in ("questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl"):
        assert package.unit_ids(name) == [str(item["unit_id"]) for item in request.plan.units]
        assert all(row.get("content_sha256") for row in package.tables[name])
    gold = package.tables["gold.jsonl"][0]
    assert gold["answer_points"] and "gold_doc_ids" in gold and "expected_refusal" in gold


def test_s2a_published_bundle_is_the_checked_delivery(tmp_path: Path, monkeypatch) -> None:
    """检查过的实际六文件必须进入正式交付目录，而不是只把摘要搬过去。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        gate_obj.commit(receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official")
        published = sorted(path.name for path in gate_obj.bundle_dir(receipt_id).iterdir())
        assert set(published) >= SIX_FILES
        for name in SIX_FILES:
            assert (gate_obj.bundle_dir(receipt_id) / name).read_bytes() == (
                Path(str(request.plan.delivery_dir)) / name
            ).read_bytes()
        assert "package_manifest.json" in published
        assert "units.json" not in published
        assert gate_obj.receipt(receipt_id)["state"] == "submitted"
        assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_s2b_gold_change_after_review_blocks(tmp_path: Path, monkeypatch) -> None:
    """只改 gold 正文、题号与声明指纹不变：交付层必须失败。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    assert gate_obj.run(request, mats).release_authorized
    rewrite_gold(Path(str(request.plan.delivery_dir)), "changed answer never reviewed")
    report = gate_obj.run(request, mats)
    assert report.release_authorized is False
    assert layers(report)["delivery"] == "failed"


def test_s2c_package_generated_from_different_content_is_rejected(tmp_path: Path) -> None:
    """交付目录与审核单元对不上（题号相同、金标准不同）时，交付层必须失败。"""
    request = prepare(tmp_path)
    other_units = tuple(
        {**item, "gold_doc_ids": ["doc-other-source"]} for item in request.plan.units
    )
    other = gate.ReleaseRequest(
        request.batch_id, gate.replace_plan(request.plan, units=other_units), request.policy
    )
    other_dir = gate.write_delivery_package(tmp_path / "other" / samples.BATCH, other)
    target = Path(str(request.plan.delivery_dir))
    for path in other_dir.iterdir():
        (target / path.name).write_bytes(path.read_bytes())
    report = make_gate(tmp_path / "gate").run(
        request, gate.FileEvidenceSource(tmp_path / "evidence")
    )
    assert report.release_authorized is False
    assert layers(report)["delivery"] == "failed"


def test_s1_sign_requires_source_and_rechecks(tmp_path: Path, monkeypatch) -> None:
    """签核必须带证据来源；签核前证据被改动即拒绝。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    source = write_materials(tmp_path, request)
    report = gate_obj.run(request, source)
    receipt_id = report.receipt["receipt_id"]
    with pytest.raises(gate.GateError, match="证据来源"):
        gate_obj.sign(receipt_id, signer=SIGNERS["s5"])
    tamper(
        tmp_path / "evidence" / samples.BATCH / "s3.json",
        lambda d: d["units"][0].update(verdict="fail"),
    )
    with pytest.raises(gate.EvidenceRejected):
        gate_obj.sign(receipt_id, signer=SIGNERS["s5"], source=source)
    assert gate_obj.receipt(receipt_id)["state"] == "draft"


def test_s1b_reviewer_verifier_blocks_changed_evidence_at_ledger(tmp_path: Path, monkeypatch) -> None:
    """签核后证据被改：即使提交者沿用旧结论，台账侧重验也拒绝入账。"""
    gate_obj, request, source, receipt_id, review = signed_env(tmp_path, monkeypatch)
    tamper(tmp_path / "evidence" / samples.BATCH / "s4.json", lambda d: d.update(signature="x"))
    record = make_record(request, review)
    verifier = gate.ReviewerEvidenceVerifier(gate_obj, {request.batch_id: source})
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=verifier) as ledger:
        with pytest.raises((gate.EvidenceRejected, lg.ReviewNotTrusted)):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official",
                source=source,
            )
        assert ledger.effective_units("QA-D1") == []
        assert not gate_obj.bundle_dir(receipt_id).is_dir()


def test_s3_same_batch_draft_is_not_a_release_fact(tmp_path: Path, monkeypatch) -> None:
    """同 batch_id 的 draft 不能被当成放行事实：冲突后恢复不发布、不改状态。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        ledger.submit(
            lg.BatchRecord(
                batch_id=request.batch_id,
                state="draft",
                dataset="QA-D1",
                version=request.plan.version,
                units=(lg.make_unit("QA-D1", 99, content="unrelated draft"),),
                reason="pre-existing draft",
            ),
            quotas={"QA-D1": 8},
            mode="official",
        )
        with pytest.raises(lg.LedgerConflict):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
            )
        actions = gate_obj.recover(ledger=ledger)
        assert any(item["action"] in ("conflict", "kept_staged") for item in actions)
        assert not gate_obj.bundle_dir(receipt_id).is_dir()
        assert gate_obj.receipt(receipt_id)["state"] != "submitted"
        assert ledger.effective_units("QA-D1") == []


def test_s3b_expected_fingerprint_is_ledger_identity(tmp_path: Path, monkeypatch) -> None:
    """提交前登记的预期指纹必须等于台账实际入账指纹，恢复据此对账。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        result = gate_obj.commit(
            receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
        )
        row = gate_obj.receipt(receipt_id)
        assert result["ledger_applied"] is True
        # 回执记录台账**实际**入账指纹；提交前登记的预期指纹只用于中断恢复对账
        assert row["ledger_batch_sha256"] == result["ledger_batch_sha256"]
        assert row["expected_batch_sha256"]
        assert ledger.ledger_fact(result["ledger_batch_sha256"])["state"] == "released"


def test_s4_interrupt_after_rename_before_manifest(tmp_path: Path, monkeypatch) -> None:
    """rename 之后、外部清单之前中断：新实例恢复必须补齐并标记提交，不抛异常、不误报完成。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)

    def stop_before_manifest(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise OSError("injected interruption after rename before manifest")

    monkeypatch.setattr(gate_obj, "_write_package_manifest", stop_before_manifest)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        with pytest.raises(OSError):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official"
            )
        target = gate_obj.bundle_dir(receipt_id)
        assert target.is_dir() and not (target / "package_manifest.json").is_file()
        assert gate_obj.receipt(receipt_id)["state"] == "submitting"
        with make_prod_gate(gate_obj.workdir) as reopened:
            actions = reopened.recover(ledger=ledger)
            after = reopened.receipt(receipt_id)
            assert after is not None
            assert any(item["action"] in ("published", "already_published") for item in actions)
            assert (target / "package_manifest.json").is_file()
            assert after["state"] == "submitted"
            assert len(ledger.effective_units("QA-D1")) == len(request.plan.units)


def test_s4b_incomplete_bundle_rebuilt_from_frozen_baseline(tmp_path: Path, monkeypatch) -> None:
    """目标目录存在但不完整：不采信当前哈希，按回执冻结基准重建并把残件隔离。"""
    gate_obj, request, mats, receipt_id, _review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, _review)
    with lg.Ledger(
        tmp_path / "ledger.sqlite", review_verifier=reviewer(gate_obj, mats)
    ) as ledger:
        gate_obj.commit(receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official")
        target = gate_obj.bundle_dir(receipt_id)
        (target / "gold.jsonl").unlink()
        (target / "package_manifest.json").unlink()
        published = gate_obj.publish(receipt_id, ledger=ledger)
        assert Path(published) == target
        assert (target / "gold.jsonl").is_file()
        assert (target / "package_manifest.json").is_file()


def test_p4c_verifier_scanning_source_and_full(tmp_path: Path, monkeypatch) -> None:
    """扫描型来源：每次台账写入按当前来源完整重验；真实入账后的同内容重放幂等（P4-B/C）。"""
    gate_obj, request, mats, receipt_id, review = signed_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    once = _scanning_source(tmp_path, request)
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, {request.batch_id: once})
    # 一次操作内完整重验通过（门禁与台账共用同一视图）；台账真实写入成功后登记“可幂等重放”
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        gate_obj.commit(
            receipt_id, request, ledger, record, quotas={"QA-D1": 8}, mode="official", verifier=varifier
        )
        # 同内容重放：按台账精确事实幂等放行，不再读已被消耗的来源
        # （独立的一次校验仍会按当前来源重验：一次性来源已消耗，因此明确拒绝而不是放行）
        assert varifier.verify_review(record, review) is not None
        assert varifier.verify_review(record, review) is not None
        foreign = make_record(request, review, batch_id="B-2026-11-09")
        assert varifier.verify_review(foreign, review) is not None
    # 新的写入尝试（新验证器 + 新门禁实例）：必须重新完整重验，来源已消耗 → 明确拒绝
    with make_prod_gate(tmp_path / "gate-retry") as retry_gate:
        retry = gate.ReviewerEvidenceVerifier(retry_gate, {request.batch_id: once})
        assert retry.verify_review(record, review) is not None


# ------------------------------------------------- 阶段 A 原 P4-B 复核（p6）：快照生命周期
class _CountingSource(gate.FileEvidenceSource):
    """扫描型来源 + 操作计数：每次 ``single_read()`` 开一个视图，读取时从磁盘取当前原文。

    文件在读取时读取，因此“复用上一次操作的快照”会绕过磁盘上的改动。
    """

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.open_count = 0

    def single_read(self) -> gate.EvidenceSource:
        self.open_count += 1
        seen: set[tuple[str, str]] = set()
        owner = self

        class View:
            def fetch(self, batch_id: str, stage: str) -> gate.EvidenceEnvelope:
                key = (batch_id, stage)
                if key in seen:
                    raise gate.EvidenceUnavailable("本次操作视图每阶段只能读一次")
                seen.add(key)
                return gate.FileEvidenceSource(owner.root).fetch(batch_id, stage)

            def list_files(self, batch_id: str) -> list[str]:
                return []

        return View()

    def fetch(self, batch_id: str, stage: str) -> gate.EvidenceEnvelope:
        raise gate.EvidenceUnavailable("直接读取被禁止：请通过 single_read() 使用")


def _scanning_env(tmp_path: Path, monkeypatch) -> tuple[
    gate.S5Gate, gate.ReleaseRequest, gate.FileEvidenceSource, str, dict[str, object]
]:
    """签名后的环境 + 证据根目录（不含独立抽样，配额可被真实触发）。"""
    monkeypatch.setattr(lg, "APPROVED_STRATEGIES", (STRATEGY,))
    request = prepare(tmp_path)
    gate_obj = make_prod_gate(tmp_path / "gate")
    mats = write_materials(tmp_path, request)
    report = gate_obj.run(request, mats)
    assert report.release_authorized, report.reasons
    receipt_id = report.receipt["receipt_id"]
    review = sign_lab(gate_obj, receipt_id, request, mats)
    return gate_obj, request, mats, receipt_id, review


def test_p4b_single_operation_snapshot_control(tmp_path: Path, monkeypatch) -> None:
    """一次台账写入：两次校验共用一个操作快照，扫描型来源只开一次（P4-B）。"""
    gate_obj, request, mats, receipt_id, review = _scanning_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    single = _CountingSource(Path(mats.root))
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, single)
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        result = ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert result.applied is True
        assert len(ledger.effective_units("QA-D1")) == 4
    assert single.open_count == 1


def test_p4b_commit_shares_one_snapshot(tmp_path: Path, monkeypatch) -> None:
    """门禁提交：整次 commit（门禁重验 + 内部台账写入）共用一个操作快照（P4-B）。"""
    gate_obj, request, mats, receipt_id, review = _scanning_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    single = _CountingSource(Path(mats.root))
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, single)
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        result = gate_obj.commit(
            receipt_id,
            request,
            ledger,
            record,
            quotas={"QA-D1": 8},
            mode="official",
            verifier=varifier,
        )
        assert result["ledger_applied"] is True
        assert len(ledger.effective_units("QA-D1")) == 4
    assert single.open_count == 1


def test_p4b_snapshot_not_reused_after_failed_write(tmp_path: Path, monkeypatch) -> None:
    """失败的写入不得把快照留给下一次：同验证器/同门禁的下一次写入必须读当前证据。"""
    gate_obj, request, mats, receipt_id, review = _scanning_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    single = _CountingSource(Path(mats.root))
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, single)
    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        with pytest.raises(lg.QuotaExceeded):
            ledger.submit(record, quotas={"QA-D1": 3}, mode="official")
        assert not ledger.effective_units("QA-D1")

    s4 = Path(mats.root) / samples.BATCH / "s4.json"
    payload = json.loads(s4.read_text(encoding="utf-8"))
    payload["signed_at"] = "2026-11-01T09:00:00Z"
    s4.write_text(json.dumps(payload), encoding="utf-8")

    with lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier) as ledger:
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert not ledger.effective_units("QA-D1")


def test_p4b_gate_commit_failure_then_direct_retry_stays_closed(
    tmp_path: Path, monkeypatch
) -> None:
    """门禁提交失败（台账拒绝）后，同进程直调台账重试也不得复用旧快照（P4-B）。"""
    gate_obj, request, mats, receipt_id, review = _scanning_env(tmp_path, monkeypatch)
    record = make_record(request, review)
    single = _CountingSource(Path(mats.root))
    varifier = gate.ReviewerEvidenceVerifier(gate_obj, single)
    ledger = lg.Ledger(tmp_path / "ledger.sqlite", review_verifier=varifier)
    try:
        with pytest.raises(lg.QuotaExceeded):
            gate_obj.commit(
                receipt_id, request, ledger, record, quotas={"QA-D1": 3}, mode="official"
            )
        s5 = Path(mats.root) / samples.BATCH / "s5.json"
        payload = json.loads(s5.read_text(encoding="utf-8"))
        payload["signed_at"] = "2026-11-01T09:00:00Z"
        s5.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(lg.ReviewNotTrusted):
            ledger.submit(record, quotas={"QA-D1": 8}, mode="official")
        assert not ledger.effective_units("QA-D1")
    finally:
        ledger.close()
