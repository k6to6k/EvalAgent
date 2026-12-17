"""管理端到真实 S5 管线、台账的受控适配层。

路径只能来自服务端配置与批次登记，禁止由请求传入任意文件系统路径。
同步文件/SQLite 操作由路由通过 ``asyncio.to_thread`` 调用，避免阻塞事件循环。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.errors import ERR_INTERNAL, ERR_NOT_FOUND, ERR_VALIDATION, err

logger = logging.getLogger("openkb.web.pipeline")


def _json_default(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, (set, tuple)):
        return list(value)
    if isinstance(value, Path):
        return str(value)
    if callable(value):
        return getattr(value, "__name__", "registered_sampler")
    raise TypeError(f"不可序列化字段：{type(value).__name__}")


def clean(value: Any) -> Any:
    """将门禁 dataclass 转为 JSON，同时剔除审核材料与正文内容。"""
    return json.loads(json.dumps(value, ensure_ascii=False, default=_json_default))


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise err(ERR_VALIDATION, f"无法读取受控配置：{path.name}") from error
    if not isinstance(data, dict):
        raise err(ERR_VALIDATION, f"{path.name} 必须是 JSON 对象")
    return data


def controlled_file(value: str, root: str, label: str) -> Path:
    """限制文件在服务端受控目录内，阻止路径穿越与符号链接逃逸。"""
    if not value or "\x00" in value:
        raise err(ERR_VALIDATION, f"{label}不能为空")
    base = Path(root).resolve()
    if not base.is_dir():
        raise err(ERR_INTERNAL, f"服务端未配置有效的{label}根目录")
    target = (base / value).resolve()
    if target == base or not target.is_relative_to(base) or not target.is_file():
        raise err(ERR_NOT_FOUND, f"{label}不存在或超出受控目录")
    return target


def pipeline_modules() -> tuple[Any, Any, Any]:
    try:
        from openkb_eval.datasets import ledger, manifest_reconcile, s5_gate
    except ImportError as error:
        raise err(ERR_INTERNAL, "S5 管线模块未安装，请安装项目根目录的 openkb-eval 包") from error
    return s5_gate, ledger, manifest_reconcile


def pipeline_file(value: str, label: str) -> Path:
    """服务端配置声明的受控绝对路径，必须是普通文件。"""
    path = Path(value)
    if not path.is_absolute():
        raise err(ERR_VALIDATION, f"{label}必须使用服务端配置的绝对路径")
    if not path.is_file():
        raise err(ERR_NOT_FOUND, f"{label}不存在")
    return path.resolve()


def pipeline_directory(value: str, label: str) -> Path:
    path = Path(value)
    if not value or not path.is_absolute() or not path.is_dir():
        raise err(ERR_VALIDATION, f"{label}未配置或不是有效目录")
    return path.resolve()


def controlled_subdirectory(root: str, value: str, label: str) -> Path:
    """交付目录允许部署方在受控根下声明相对路径，或等价的根内绝对路径。"""
    base = pipeline_directory(root, "受控管线")
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = base / candidate
    if ".." in candidate.parts:
        raise err(ERR_VALIDATION, f"{label}不能包含上级目录")
    target = candidate.resolve()
    if target == base or not target.is_relative_to(base) or not target.is_dir():
        raise err(ERR_NOT_FOUND, f"{label}不存在或超出受控目录")
    return target


def production_gate() -> tuple[Any, Any, Any]:
    settings = get_settings()
    if not settings.trust_file or not settings.gate_workdir:
        raise err(ERR_VALIDATION, "未配置 S5 生产信任与回执目录，正式交付保持关闭")
    gate, _, _ = pipeline_modules()
    production = gate.load_production_trust(pipeline_file(settings.trust_file, "生产信任配置"))
    return (
        gate.S5Gate(
            settings.gate_workdir,
            issuers=production.issuers,
            signoff_roles=production.signoff_roles,
            approved_strategies=(production.strategy,),
            production=production,
        ),
        production,
        gate,
    )


def load_request(plan_file: str, policy_file: str, batch_id: str) -> Any:
    settings = get_settings()
    gate, _, _ = pipeline_modules()
    plan_data = read_json(controlled_file(plan_file, settings.pipeline_root, "批次计划"))
    policy_data = read_json(controlled_file(policy_file, settings.pipeline_root, "审核策略"))
    if str(plan_data.get("batch_id") or batch_id) != batch_id:
        raise err(ERR_VALIDATION, "批次登记与计划文件的 batch_id 不一致")
    plan_data.pop("batch_id", None)
    # 交付目录必须是受控管线内的实际子目录，不能由计划改写为任意绝对路径。
    delivery_relative = str(plan_data.get("delivery_dir") or f"deliveries/{batch_id}")
    plan_data["delivery_dir"] = str(controlled_subdirectory(settings.pipeline_root, delivery_relative, "交付目录"))
    allowed_policy = {
        "strategy", "version", "status", "s3_pass_rate", "s4_require_all", "s4_sample_rate",
        "kappa_gate", "s5_signoff_required", "s4_rule_conflict", "checks", "unimplemented_checks",
        "not_applicable",
    }
    policy = gate.ReviewPolicy(**{key: value for key, value in policy_data.items() if key in allowed_policy})
    plan = gate.DeliveryPlan(**plan_data)
    return gate.ReleaseRequest(batch_id=batch_id, plan=plan, policy=policy)


def validate_batch(plan_file: str, policy_file: str, batch_id: str) -> dict[str, Any]:
    gate_obj, production, gate = production_gate()
    request = load_request(plan_file, policy_file, batch_id)
    evidence_root = pipeline_directory(get_settings().evidence_dir, "证据目录")
    source = gate.FileEvidenceSource(evidence_root)
    report = gate_obj.run(request, source)
    result = clean(report.to_dict())
    checks = result.get("checks") or []
    rejected = sum(
        int(check.get("rejected_count") or 0) for check in checks
        if str(check.get("status")) in {"failed", "missing", "unimplemented"}
    )
    # 有些实现以 checks 的 status 表达拒绝，而非给出 rejected_count。
    if rejected == 0:
        rejected = sum(
            1 for check in checks
            if str(check.get("status")) in {"failed", "missing", "unimplemented"}
        )
    result["rejected_count"] = rejected
    result["validated"] = bool(result.get("release_authorized")) and rejected == 0
    result["production_strategy"] = production.strategy
    return result


def readonly_ledger_facts() -> dict[str, Any]:
    """只读打开正式台账，不创建数据库、不写 meta/WAL。"""
    settings = get_settings()
    if not settings.ledger_path:
        return {"configured": False, "mode": "management_db", "counts": {}, "history": [], "versions": []}
    path = Path(settings.ledger_path)
    if not path.is_file():
        return {"configured": True, "available": False, "counts": {}, "history": [], "versions": []}
    connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        counts = {
            str(row["dataset"]): int(row["count"])
            for row in connection.execute(
                "SELECT dataset, COUNT(*) AS count FROM unit_states WHERE status = 'settled' GROUP BY dataset"
            )
        }
        history = [
            dict(row) for row in connection.execute(
                "SELECT batch_id, state, mode, dataset, version, change_kind, created_at"
                " FROM batches ORDER BY created_at DESC LIMIT 100"
            )
        ]
        versions = [
            dict(row) for row in connection.execute(
                "SELECT dataset, version, previous_version, change_kind, batch_id, reason, created_at"
                " FROM versions ORDER BY created_at DESC LIMIT 100"
            )
        ]
        return {
            "configured": True, "available": True, "mode": "official_ledger",
            "counts": counts, "history": clean(history), "versions": clean(versions),
        }
    except sqlite3.DatabaseError:
        logger.exception("S5 ledger read failed")
        return {"configured": True, "available": False, "counts": {}, "history": [], "versions": [], "error": "台账读取失败，请检查服务端日志"}
    finally:
        connection.close()


class ReadOnlyReconciliationLedger:
    """复用项目 CLI 的只读对账视图，不在 HTTP 查询时初始化台账。"""

    def __init__(self) -> None:
        from openkb_eval.datasets.manifest_reconcile_cli import ReadOnlyLedger

        settings = get_settings()
        self.path = Path(settings.ledger_path) if settings.ledger_path else None
        self.gate_path = Path(settings.gate_workdir) / "s5_receipts.sqlite" if settings.gate_workdir else None
        self.reader_type = ReadOnlyLedger

    def _read(self, path: Path, method: str, *args: Any) -> Any:
        with self.reader_type(path) as reader:
            return getattr(reader, method)(*args)

    def ledger_fact(self, batch_sha256: str) -> dict[str, Any] | None:
        if not self.path or not self.path.is_file():
            return None
        return self._read(self.path, "ledger_fact", batch_sha256)

    def batch_row(self, batch_sha256: str) -> dict[str, Any] | None:
        if not self.path or not self.path.is_file():
            return None
        return self._read(self.path, "batch_row", batch_sha256)

    def receipt_rows(self) -> list[dict[str, Any]]:
        if not self.gate_path or not self.gate_path.is_file():
            return []
        return self._read(self.gate_path, "receipt_rows")


def quarantine_from_artifacts(batch_id: str) -> list[dict[str, Any]]:
    """从 _audit 登记提取隔离元数据，不读取题目或攻击载荷正文。"""
    root = Path(get_settings().pipeline_root).resolve() / "quarantine" / "_audit"
    if not root.is_dir():
        return []
    records = []
    for path in sorted(root.glob("quarantine_audit_*.json")):
        data = read_json(path)
        if batch_id and batch_id not in str(data.get("source_dir", "")):
            continue
        records.append({
            "quarantine_id": path.stem,
            "batch_id": Path(str(data.get("dest_dir", "unknown"))).name,
            "reason": "S5 工件完整性/质量隔离",
            "file_count": int(data.get("file_count") or 0),
            "operator": str(data.get("operator") or "pipeline"),
            "created_at": data.get("copied_at"),
            "unit_refs": [],
        })
    return records


# 上传交付包时允许随附的受控配置文件（批次计划与审核策略）。
PLAN_POLICY_FILES: tuple[str, ...] = ("plan.json", "policy.json")
MAX_PACKAGE_FILE_BYTES = 20 * 1024 * 1024


def save_delivery_package(batch_id: str, files: dict[str, bytes]) -> dict[str, Any]:
    """把六文件交付包（可选附带 plan/policy）写入受控管线目录。

    - 文件名只接受 s5_gate.DELIVERY_FILES 六文件 + plan.json/policy.json 白名单；
    - manifest.json 必须可解析，且其 batch_id 与登记批次一致（dataset 返回给上层比对）；
    - 六文件写入 ``{pipeline_root}/deliveries/{batch_id}``，plan/policy 写入
      ``{pipeline_root}/plans/{batch_id}``，路径与 load_request 的受控相对路径口径一致，
      后续 validate/deliver 直接复用，不经请求传入任意文件系统路径。
    """
    root = pipeline_directory(get_settings().pipeline_root, "受控管线")
    gate, _, _ = pipeline_modules()
    allowed = set(gate.DELIVERY_FILES) | set(PLAN_POLICY_FILES)
    unexpected = sorted(set(files) - allowed)
    if unexpected:
        raise err(ERR_VALIDATION, f"交付包不接受的文件：{', '.join(unexpected)}")
    missing = sorted(set(gate.DELIVERY_FILES) - set(files))
    if missing:
        raise err(ERR_VALIDATION, f"交付包缺少必需文件：{', '.join(missing)}")
    for name, content in files.items():
        if len(content) > MAX_PACKAGE_FILE_BYTES:
            raise err(ERR_VALIDATION, f"{name} 超过单文件大小上限 {MAX_PACKAGE_FILE_BYTES // (1024 * 1024)}MB")
    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise err(ERR_VALIDATION, "manifest.json 不是有效 JSON") from error
    if not isinstance(manifest, dict) or str(manifest.get("batch_id") or "") != batch_id:
        raise err(ERR_VALIDATION, "manifest.json 的 batch_id 与登记批次不一致")

    delivery_dir = root / "deliveries" / batch_id
    plan_dir = root / "plans" / batch_id
    delivery_dir.mkdir(parents=True, exist_ok=True)
    plan_dir.mkdir(parents=True, exist_ok=True)
    for name in gate.DELIVERY_FILES:
        (delivery_dir / name).write_bytes(files[name])
    for name in PLAN_POLICY_FILES:
        if name in files:
            (plan_dir / name).write_bytes(files[name])
    return {
        "delivery_dir": f"deliveries/{batch_id}",
        "plan_file": f"plans/{batch_id}/plan.json",
        "policy_file": f"plans/{batch_id}/policy.json",
        "plan_ready": (plan_dir / "plan.json").is_file(),
        "policy_ready": (plan_dir / "policy.json").is_file(),
        "manifest_dataset": str(manifest.get("dataset") or ""),
        "manifest_version": str(manifest.get("version") or ""),
        "manifest_unit_count": int(manifest.get("unit_count") or 0),
    }


def formal_delivery(
    plan_file: str, policy_file: str, batch_id: str, receipt_id: str
) -> dict[str, Any]:
    """只接受真实 S5 签核回执，调用既有 gate.commit，绝不直接写台账。"""
    settings = get_settings()
    if not settings.delivery_enabled:
        raise err(ERR_VALIDATION, "服务端尚未启用正式交付，请先完成生产信任与部署配置")
    if not settings.ledger_path or not settings.release_dir:
        raise err(ERR_VALIDATION, "正式台账或发布目录未配置")
    gate_obj, _, gate = production_gate()
    _, ledger_module, _ = pipeline_modules()
    request = load_request(plan_file, policy_file, batch_id)
    row = gate_obj.receipt(receipt_id)
    if row is None:
        raise err(ERR_NOT_FOUND, "S5 签核回执不存在")
    stored_request = gate.request_of_receipt(dict(row))
    if gate.scope_of(stored_request) != gate.scope_of(request):
        raise err(ERR_VALIDATION, "当前批次计划与 S5 签核范围不一致，必须重新验证与签核")
    review = gate_obj.build_review(receipt_id)
    if review.get("receipt_state") != "signed":
        raise err(ERR_VALIDATION, "批次尚未完成正式 S5 签核，不能交付")
    units = [
        ledger_module.UnitEntry(
            unit_id=str(unit["unit_id"]), dataset=request.plan.dataset,
            content_sha256=str(unit["content_sha256"]),
            derived_from=tuple(str(item) for item in unit.get("derived_from", [])),
            inline=dict(unit.get(gate.INLINE_UNIT_ID) or {}),
        )
        for unit in request.plan.units
    ]
    record = ledger_module.BatchRecord(
        batch_id=batch_id, state="released", units=tuple(units), unit_count=len(units),
        dataset=request.plan.dataset, version=request.plan.version,
        change_kind=request.plan.change_kind, retire_unit_ids=request.plan.retire_unit_ids,
        review=review, reason="管理端正式交付",
    )
    quotas = read_json(
        controlled_file("quotas.json", settings.pipeline_root, "正式配额") if (Path(settings.pipeline_root) / "quotas.json").is_file() else pipeline_file(settings.quotas_file, "正式配额")
    )
    source = gate.FileEvidenceSource(pipeline_directory(settings.evidence_dir, "证据目录"))
    with ledger_module.Ledger(settings.ledger_path) as ledger:
        verifier = gate.ReviewerEvidenceVerifier(gate_obj, source)
        result = gate_obj.commit(
            receipt_id, request, ledger, record,
            quotas={str(key): int(value) for key, value in quotas.items()},
            mode="official", source=source, verifier=verifier,
        )
    return clean(result)
