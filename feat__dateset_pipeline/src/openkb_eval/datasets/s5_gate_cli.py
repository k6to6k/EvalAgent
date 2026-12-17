"""任务 03 阶段 A 演练 CLI：构造模拟材料 → 门禁体检 → 演练签核 → 打印报告。

所有输入都由本机生成或读取可修改的 JSON 文件；``run`` 永远不会写台账，
``rehearse`` 只打印结果，不产生正式回执。CLI 默认只使用隔离测试信任，
**没有**任何开关能把演示材料提升为生产来源；生产信任只能通过 ``--trust-file``
从独立受控配置加载，且策略必须与生效登记一致。

用法（工程根目录）：

    python -m openkb_eval.datasets.s5_gate_cli plan --out .s5_demo
    python -m openkb_eval.datasets.s5_gate_cli run --work .s5_demo
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from openkb_eval.datasets import s5_gate as gate
from openkb_eval.datasets import s5_samples as samples


def _gate(workdir: Path, *, trust_file: str | None = None) -> gate.S5Gate:
    """演练默认只用隔离测试信任；生产信任只能通过 --trust-file 从受控配置加载。"""
    production = gate.load_production_trust(trust_file) if trust_file else None
    return gate.S5Gate(
        workdir / "gate",
        issuers=samples.issuers(),
        leak_baseline=samples.baseline(),
        license_evidence=samples.license_evidence(samples.plan().units),
        signoff_roles=("s5-signoff",),
        approved_strategies=(production.strategy,) if production else (),
        production=production,
        validation=None if production else samples.testing_trust(),
    )


def _request(policy_file: Path | None, plan_file: Path | None) -> gate.ReleaseRequest:
    plan = samples.plan()
    policy = samples.policy(unimplemented_checks=())
    if policy_file is not None:
        data = json.loads(policy_file.read_text(encoding="utf-8"))
        policy = samples.policy(**data)
    if plan_file is not None:
        data = json.loads(plan_file.read_text(encoding="utf-8"))
        plan = gate.DeliveryPlan(
            dataset=str(data["dataset"]),
            version=str(data["version"]),
            units=tuple(data["units"]),
            budget=int(data["budget"]),
            minimum_units=int(data.get("minimum_units", 1)),
            delivery_dir=data.get("delivery_dir"),
        )
    return gate.ReleaseRequest(batch_id=samples.BATCH, plan=plan, policy=policy)


def cmd_plan(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    plan = samples.plan()
    delivery = out / "delivery" / samples.BATCH
    plan = gate.replace_plan(plan, delivery_dir=str(delivery))
    gate_obj = _gate(out)
    request = gate.ReleaseRequest(
        batch_id=plan.batch_id if hasattr(plan, "batch_id") else samples.BATCH,
        plan=plan,
        policy=samples.policy(unimplemented_checks=()),
    )
    directory = samples.write_evidence(
        out / "evidence", plan.units, gate_obj.current_content_sha256(request)
    )
    (out / "plan.json").write_text(
        json.dumps(
            {
                "batch_id": samples.BATCH,
                "dataset": plan.dataset,
                "version": plan.version,
                "budget": plan.budget,
                "minimum_units": plan.minimum_units,
                "delivery_dir": plan.delivery_dir,
                "units": list(plan.units),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (out / "policy.json").write_text(
        json.dumps(
            {"strategy": samples.MOCK_STRATEGY, "version": "1.0"}, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )
    print(json.dumps({"ok": True, "out": str(out), "evidence": str(directory)}, ensure_ascii=False))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    out = Path(args.work)
    gate_obj = _gate(out, trust_file=args.trust_file)
    request = _request(
        Path(args.policy) if args.policy else out / "policy.json",
        Path(args.plan) if args.plan else out / "plan.json",
    )
    source = gate.FileEvidenceSource(out / "evidence")
    report = gate_obj.run(request, source)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    if report.release_authorized:
        print("正式放行：是（生产来源且检查全部通过）", file=sys.stderr)
    else:
        print("正式放行：否（阶段 A 模拟或材料/授权未齐）", file=sys.stderr)
    return 0


def cmd_rehearse(args: argparse.Namespace) -> int:
    out = Path(args.work)
    gate_obj = _gate(out)
    request = _request(
        Path(args.policy) if args.policy else out / "policy.json",
        Path(args.plan) if args.plan else out / "plan.json",
    )
    source = gate.FileEvidenceSource(out / "evidence")
    report = gate_obj.run(request, source)
    review = gate_obj.sign_for_rehearsal(
        report.receipt["receipt_id"], signer="s5-signoff", source=source
    )
    print(
        json.dumps(
            {
                "stage": report.stage,
                "release_authorized": report.release_authorized,
                "rehearsal_review": review,
                "note": "阶段A演练：模拟材料，不写台账、不抵扣正式目标",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="s5_gate_cli", description="任务 03 阶段 A 演练")
    sub = parser.add_subparsers(dest="command", required=True)
    plan_cmd = sub.add_parser("plan", help="生成可修改的模拟材料")
    plan_cmd.add_argument("--out", required=True)
    plan_cmd.set_defaults(func=cmd_plan)
    run_cmd = sub.add_parser("run", help="执行门禁并打印报告（不写台账）")
    run_cmd.add_argument("--work", required=True)
    run_cmd.add_argument("--policy", default=None)
    run_cmd.add_argument("--plan", default=None)
    run_cmd.add_argument(
        "--trust-file",
        default=None,
        help="受控生产信任配置（role=production）；不传时一律按隔离测试演练处理",
    )
    run_cmd.set_defaults(func=cmd_run)
    rehearse = sub.add_parser("rehearse", help="阶段 A 演练签核（不写台账）")
    rehearse.add_argument("--work", required=True)
    rehearse.add_argument("--policy", default=None)
    rehearse.add_argument("--plan", default=None)
    rehearse.set_defaults(func=cmd_rehearse)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
