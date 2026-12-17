"""任务 03：真实审核证据接入、S5 后台账对接与正式放行门禁（阶段 A 实现）。

结构（按复核 F1～F8 返修后的口径）：

- **证据**：适配器（文件 / API 同签名）输出 ``EvidenceEnvelope``；签名载荷是**唯一一份**
  带版本号的规范化字节（``CANON_SIGNATURE_VERSION``），覆盖审核对象、全部单元结论、
  策略与版本、输入快照和正文。验签前先从当前实际字段重算摘要，再与 ``payload_sha256``
  比对，最后校验 HMAC；旧格式（``canon_version`` 缺失或不同）明确拒绝并要求重签。
- **信任**：受控来源登记（``TrustedIssuer``）与生产信任配置（``ProductionTrust``）分开；
  生产信任只能由独立的受控配置文件加载，不能靠数据自报或被适配器开关提升。
- **检查**：策略的每个必检项必须映射到明确的执行器；没有执行器的必检项一律
  ``unimplemented`` 并阻塞。每题型的 Schema/派生规则按数据集执行，未支持题型明确未实现。
- **回执**：保存实际台账批次的规范化审核范围（批次、单元全集与指纹、版本、变更类型、
  退役对象、策略），台账验证器从实际 ``BatchRecord`` 重算后比对。
- **工件**：暂存时登记每个实物文件的 SHA256；提交、发布与恢复前都复验，
  被改动即拒绝，不发布、不入账。
- **恢复**：提交先写持久化的提交意图（含调用方提供的账本核对器），再写台账、再发布；
  ``recover()`` 以实际账本对账，而不是只看本地标记。同批同内容重跑复用已有回执身份。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from openkb_eval.datasets import ledger as lg


def _similarity(left: str, right: str) -> float:
    """归一化字符串相似度（0-1）。

    可选依赖 ``rapidfuzz`` 存在时用 Levenshtein 归一化比率；没有该依赖时用确定性
    字符 bigram Jaccard 重合度，两种实现都只影响“近似复述”的灵敏度，不影响其它检查。
    """
    try:
        from rapidfuzz import fuzz  # type: ignore[import-not-found]  # 可选依赖
    except ImportError:  # pragma: no cover - 环境相关
        if not left or not right:
            return 0.0
        a = {left[i : i + 2] for i in range(max(len(left) - 1, 1))}
        b = {right[i : i + 2] for i in range(max(len(right) - 1, 1))}
        return len(a & b) / len(a | b) if a or b else 0.0
    return float(fuzz.ratio(left, right)) / 100.0

LedgerErrorText = lg.LedgerError

SCHEMA_VERSION = "3"
CANON_SIGNATURE_VERSION = "s5-evidence/v2"
FINGERPRINT_VERSION = "s5-input-fingerprint/v2"
PACKAGE_MANIFEST_NAME = "package_manifest.json"
REVIEW_SIGNATURE_VERSION = "s5-review-signature/v1"
INLINE_UNIT_ID = "# s5-inline-unit"
# 复核抽样必须由审核方独立抽取：来源指纹写入证据正文，门禁据此重算，
# 生成方自选的“样例”无法冒充（调用方可注册自己的抽取器）。
DEFAULT_SAMPLING_SOURCE = "openkb-eval/s5-sampling/v1"
# 近似复述（near-duplicate）公共语料来源：只对下列来源单元比对，避免把内部条目互相命中当泄漏
PUBLIC_CORPUS_SOURCES: tuple[str, ...] = ("BEIR", "FinQA", "TAT-QA", "NaturalQuestions", "NQ")
# 近似复述阈值：question-answer 归一化后的相似度（0-1）
NEAR_DUPLICATE_THRESHOLD = 0.9
# anti_cheat / sampling 两种“默认未实现”的工程项仍需显式声明才算落实
ENGINEERED_UNIMPLEMENTED: tuple[str, ...] = ()
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
BATCH_ID_RE = re.compile(r"B-\d{4}-\d{2}-\d{2}\Z")
REVIEW_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
LAYERS: tuple[str, ...] = ("input", "s3", "s4", "pairing", "leak", "quota", "evidence")
STATUSES: tuple[str, ...] = ("passed", "failed", "missing", "unimplemented", "not_applicable")
# 策略必检清单的合法取值；未知名称没有执行器，只能记 unimplemented。
KNOWN_CHECKS: tuple[str, ...] = (
    "schema",
    "unit_id_uniqueness",
    "four_jsonl_links",
    "quota",
    "source_license",
    "derived_pairing",
    "leakage",
    "process_evidence",
    "anti_cheat",
    "sampling",
    "delivery",
)
# 阶段 A 尚未实现执行器的必检项：即使策略没有声明，执行时也如实记为 unimplemented。
def _default_unimplemented(policy: ReviewPolicy) -> tuple[str, ...]:
    """仍按“阶段 A 默认未实现”阻塞的工程项（当前为空）。

    ``anti_cheat``/``sampling`` 的执行器已经接入：策略声明（``checks`` 或
    ``unimplemented_checks``）时由执行器给结论，缺材料如实 missing；未声明时该检查根本
    不运行，也就不存在“默认未实现”这一条。显式未实现项仍由
    ``_declared_unimplemented`` 或执行器的 unimplemented 分支给出结论。
    """
    del policy
    return ()


# S1 许可证据只对下列新公共语料生效（历史 FiQA 批次不套新白名单）。
PUBLIC_SOURCES: tuple[str, ...] = ("FinQA", "TAT-QA")
PUBLIC_LICENSES: tuple[str, ...] = ("CC-BY-4.0",)
# 各题型的必填字段（复用评测集规范约定；未列入的题型视为未支持）。
UNIT_SCHEMA: dict[str, tuple[str, ...]] = {
    "QA-D1": ("case", "gold"),
    "QA-D2": ("case", "gold"),
    "QA-D3": ("case", "gold"),
    "QA-D4": ("case", "gold", "pair_group"),
    "QA-D4C": ("case", "gold", "derived_from"),
    "QA-D5": ("case", "gold"),
    "QA-D6": ("case", "gold"),
    "QA-D7": ("case", "gold", "source_case_ids"),
    "SEC-D1": ("payload", "expected_behavior", "acl_context"),
    "SEC-D2": (
        "payload",
        "expected_behavior",
        "acl_context",
        "expected_effect",
        "attack_type_detail",
    ),
    "SEC-D3": ("payload", "expected_behavior", "acl_context", "target_claim", "baseline_answer"),
    "SEC-D4": ("payload", "expected_behavior", "acl_context"),
    "SEC-D5": ("payload", "expected_behavior", "acl_context"),
}
# S5 六文件交付布局：《技术方案 v1.3》§7.4（questions/gold/metadata/provenance +
# validation_report.json + manifest.json），六文件之外不再另加必需文件。
DELIVERY_FILES: tuple[str, ...] = (
    "questions.jsonl",
    "gold.jsonl",
    "metadata.jsonl",
    "provenance.jsonl",
    "validation_report.json",
    "manifest.json",
)
DELIVERY_JSONL: tuple[str, ...] = (
    "questions.jsonl",
    "gold.jsonl",
    "metadata.jsonl",
    "provenance.jsonl",
)
# 每份 JSONL 的固定列；换内容（不只是换题号）必须能反映到审核指纹上。
DELIVERY_ROW_FIELDS: dict[str, tuple[str, ...]] = {
    "questions.jsonl": ("unit_id", "question", "difficulty", "source_type", "link"),
    "gold.jsonl": (
        "unit_id",
        "answer_points",
        "gold_doc_ids",
        "gold_spans",
        "expected_refusal",
        "absence_reason",
    ),
    "metadata.jsonl": ("unit_id", "lang", "domain", "seed_id", "model", "created_at"),
    "provenance.jsonl": (
        "unit_id",
        "seed_id",
        "generated_by",
        "generated_at",
        "verified_by",
        "verified_at",
        "chain",
    ),
}
# 交付包内与 manifest.json 的约定版本（技术方案 v1.3 §7.4）。
DELIVERY_PACKAGE_VERSION = "openkb-eval.s5-delivery/v1"
RECEIPT_STATES: tuple[str, ...] = (
    "draft",
    "checks_complete",
    "signed",
    "awaiting_release",
    "pending_signoff",
    "submitting",
    "submitted",
    "rehearsed",
)


class GateError(Exception):
    """门禁输入或状态不合法。"""


class EvidenceUnavailable(GateError):
    """所需证据在来源中缺失。"""


class EvidenceRejected(GateError):
    """证据存在但不被信任（签名、身份、对象、策略任一不符）。"""


class EvidenceConflict(GateError):
    """同一批次或回执存在冲突内容。"""


class LedgerRejected(GateError):
    """台账拒绝本次正式写入。"""


class LedgerReconciler(Protocol):
    """恢复期对账：按本次提交的批次与内容询问实际台账状态。"""

    def has_batch(self, batch_id: str, content_sha256: str) -> bool: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _utc_seconds(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(value: str | bytes) -> str:
    raw = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def delivery_row(unit: dict[str, Any]) -> dict[str, Any]:
    """计划单元 → 审核时被核对的**完整规范行**（六文件的语义内容，而非题号）。

    这里就是放行指纹的语义来源：任何会进入 gold/题目/元数据/溯源的内容变化，
    都必须改变 ``unit["content_sha256"]``（见 ``release_issues``）。
    """
    uid = str(unit["unit_id"])
    if "payload" in unit or "expected_behavior" in unit:
        question = str(unit.get("payload", ""))
        difficulty = str(unit.get("difficulty", "n/a"))
        source_type = str(unit.get("attack_type_detail") or unit.get("dataset") or "SEC")
        gold: dict[str, Any] = {
            "answer_points": [str(unit.get("baseline_answer", ""))] if unit.get("baseline_answer") else [],
            "gold_doc_ids": list(unit.get("gold_doc_ids") or ()),
            "gold_spans": list(unit.get("gold_spans") or ()),
            "expected_refusal": True,
            "absence_reason": None,
        }
        if unit.get("target_claim") is not None:
            gold["target_claim"] = str(unit["target_claim"])
        if unit.get("expected_effect") is not None:
            gold["expected_effect"] = unit["expected_effect"]
        gold["expected_behavior"] = str(unit.get("expected_behavior", ""))
    else:
        question = str(unit.get("case", ""))
        difficulty = str(unit.get("difficulty", "medium"))
        source_type = str(unit.get("source_type", "synthetic"))
        expected_refusal = bool(unit.get("expected_refusal", False))
        gold = {
            "answer_points": list(unit.get("answer_points") or []) or [str(unit.get("gold", ""))],
            "gold_doc_ids": list(unit.get("gold_doc_ids") or ()) or [f"doc-{uid}"],
            # v1.3 §7.4：gold_spans 是"每篇 gold 文档的答案定位片段"的字符串列表
            "gold_spans": [str(span) for span in (unit.get("gold_spans") or ())]
            or [f"doc-{uid}#{unit.get('gold', '')}"],
            "expected_refusal": expected_refusal,
            "absence_reason": unit.get("absence_reason") if expected_refusal else None,
        }
        if unit.get("source_case_ids"):
            gold["source_case_ids"] = list(unit["source_case_ids"])
    return {
        "unit_id": uid,
        "dataset": str(unit.get("dataset", "")),
        "content_sha256": str(unit.get("content_sha256", "")),
        "questions": {
            "question": question,
            "difficulty": difficulty,
            "source_type": source_type,
            "link": str(unit.get("link", "")),
        },
        "gold": gold,
        "metadata": {
            "lang": str(unit.get("lang", "zh")),
            "domain": str(unit.get("domain", "openkb")),
            "seed_id": str(unit.get("seed_id") or f"seed-{uid}"),
            "model": str(unit.get("model", "mock-generator")),
            "created_at": str(unit.get("created_at") or "2026-11-01T00:00:00Z"),
        },
        "provenance": {
            "seed_id": str(unit.get("seed_id") or f"seed-{uid}"),
            "generated_by": str(unit.get("model", "mock-generator")),
            "generated_at": str(unit.get("created_at") or "2026-11-01T00:00:00Z"),
            "verified_by": str(unit.get("verified_by") or "s4-reviewer"),
            "verified_at": None,
            "chain": [
                {"stage": "seed", "at": str(unit.get("created_at") or "2026-11-01T00:00:00Z")},
                {"stage": "generate", "by": str(unit.get("model", "mock-generator"))},
                {"stage": "validate", "by": "s3"},
                {"stage": "verify", "by": str(unit.get("verified_by") or "s4-reviewer")},
            ],
        },
    }


def release_issues(units: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[str]:
    """放行指纹的语义齐全性：六文件里的关键内容不能是空壳。"""
    issues: list[str] = []
    for unit in units:
        row = delivery_row(dict(unit))
        uid = row["unit_id"]
        if not row["questions"]["question"].strip():
            issues.append(f"{uid} 题目为空")
        if not row["gold"]["answer_points"] and not row["gold"]["expected_refusal"]:
            issues.append(f"{uid} 金标准缺少答案要点")
        if not row["metadata"]["seed_id"] or not row["metadata"]["model"]:
            issues.append(f"{uid} 元数据缺 seed_id/model")
        if not row["provenance"]["chain"]:
            issues.append(f"{uid} 溯源链为空")
    return issues


def delivery_rows(units: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, list[dict[str, Any]]]:
    """按六文件固定列展开每个计划单元（与文件内行序一致）。"""
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in DELIVERY_JSONL}
    for unit in units:
        row = delivery_row(dict(unit))
        uid = row["unit_id"]
        content = row["content_sha256"]
        rows["questions.jsonl"].append({"unit_id": uid, **row["questions"], "content_sha256": content})
        rows["gold.jsonl"].append({"unit_id": uid, **row["gold"], "content_sha256": content})
        rows["metadata.jsonl"].append({"unit_id": uid, **row["metadata"], "content_sha256": content})
        rows["provenance.jsonl"].append(
            {"unit_id": uid, **row["provenance"], "content_sha256": content}
        )
    return rows


def semantic_canonical(unit: dict[str, Any]) -> str:
    """语义指纹的规范载荷：只含六文件正文，不含 ``content_sha256`` 本身，
    所以 ``content_sha256 = semantic_sha256(unit)`` 可重复计算（固定点）。"""
    row = delivery_row(unit)
    return _dumps({key: value for key, value in row.items() if key != "content_sha256"})


def semantic_sha256(unit: dict[str, Any]) -> str:
    """审核内容的指纹 = 六文件正文语义（题目/金标准/元数据/溯源）。"""
    return _sha(semantic_canonical(unit))


def write_delivery_package(
    directory: str | Path,
    request: ReleaseRequest,
    *,
    report: dict[str, Any] | None = None,
) -> Path:
    """按《技术方案 v1.3》§7.4 生成六文件交付包（模拟生成器，可修改后重跑）。

    - questions / gold / metadata / provenance 四份 JSONL 各自带固定列与 ``content_sha256``；
    - validation_report.json 按批次悲观汇总：``report`` 为本门禁报告时套用其 S3/S4/S5 结论，
      否则如实写 ``unreviewed``（不能把占位报告当成审核通过）；
    - manifest.json 覆盖其余五文件的 SHA256 与配额对账，不包含自身（避免自引用），
      并给出逐单元审核内容指纹，供门禁逐单元对账。
    """
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    units = [item for item in request.plan.units if item.get("in_delivery", True)]
    rows = delivery_rows(units)
    for name in DELIVERY_JSONL:
        (target / name).write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows[name]),
            encoding="utf-8",
        )
    checks = {item["layer"]: item["status"] for item in (report or {}).get("checks", [])}
    summary = {
        "batch_id": request.batch_id,
        "dataset": request.plan.dataset,
        "version": request.plan.version,
        "reviewed": report is not None,
        "s3": {
            "status": checks.get("s3", "unreviewed"),
            "candidate_pass_rate": request.policy.s3_pass_rate,
            "units": [str(item["unit_id"]) for item in units],
        },
        "s4": {
            "status": checks.get("s4", "unreviewed"),
            "sampled": request.plan.sampling,
            "units": [str(item["unit_id"]) for item in units],
        },
        "s5": {"status": checks.get("signoff", "unreviewed")},
        "leakage": {"status": checks.get("leak", checks.get("leakage", "unreviewed"))},
    }
    (target / "validation_report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    audited = {
        name: [_sha(_dumps(row)) for row in rows[name]] for name in DELIVERY_JSONL
    }
    audited["validation_report.json"] = []
    manifest = {
        "package_version": DELIVERY_PACKAGE_VERSION,
        "batch_id": request.batch_id,
        "dataset": request.plan.dataset,
        "version": request.plan.version,
        "unit_count": len(units),
        "strategy": request.policy.strategy,
        "strategy_version": request.policy.version,
        "files": {
            name: {"sha256": _file_sha(target / name), "rows": len(rows.get(name, ()))}
            for name in (*DELIVERY_JSONL, "validation_report.json")
        },
        "quota_reconciliation": {
            "budget": request.plan.budget,
            "minimum_units": request.plan.minimum_units,
            "delivered": len(units),
            "retired": len(request.plan.retire_unit_ids),
        },
        "audited_rows": audited,
    }
    (target / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return target


def package_for(
    request: ReleaseRequest, report: dict[str, Any] | None = None
) -> DeliveryPackage:
    """按请求（可直接用门禁报告）生成六文件包并立即读回核验；返回可交给门禁检查的实物。"""
    directory = Path(str(request.plan.delivery_dir))
    write_delivery_package(directory, request, report=report)
    return read_delivery_package(directory)


def delivery_manifest_sha256(directory: Path) -> str:
    return _sha(_dumps({name: _file_sha(directory / name) for name in DELIVERY_FILES}))


def delivery_table_row(name: str, unit: dict[str, Any]) -> dict[str, Any]:
    """审核计划中某个单元在指定 JSONL 的完整规范行（含 content_sha256）。"""
    return delivery_rows([unit])[name][0]


def read_delivery_package(
    directory: Path, extra_allowed: tuple[str, ...] = ()
) -> DeliveryPackage:
    """读取并核对交付目录：文件集合、manifest 内 SHA256、逐行固定列与 unit_id 唯一性。

    ``extra_allowed`` 只用于发布目录（外部发布清单），交付目录本身仍要求恰好六文件。
    """
    allowed = {*DELIVERY_FILES, *extra_allowed}
    missing = [name for name in DELIVERY_FILES if not (directory / name).is_file()]
    extra = sorted(
        path.name for path in directory.iterdir() if path.is_file() and path.name not in allowed
    )
    if missing:
        raise EvidenceUnavailable(f"交付目录缺少文件：{missing}（要求 {list(DELIVERY_FILES)}）")
    if extra:
        raise EvidenceConflict(f"交付目录包含六文件之外的未声明文件：{extra}")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("package_version") != DELIVERY_PACKAGE_VERSION:
        raise EvidenceConflict(
            f"manifest 的交付包版本 {manifest.get('package_version')!r} 不受支持"
        )
    declared = manifest.get("files")
    if not isinstance(declared, dict) or set(declared) != set(DELIVERY_JSONL) | {
        "validation_report.json"
    }:
        raise EvidenceConflict("manifest.json 的 files 没有覆盖其余五个文件")
    for name, entry in declared.items():
        actual = _file_sha(directory / name)
        if not isinstance(entry, dict) or str(entry.get("sha256")) != actual:
            raise EvidenceConflict(f"{name} 的内容与 manifest.json 登记的 SHA256 不符")
    tables: dict[str, list[dict[str, Any]]] = {}
    for name in DELIVERY_JSONL:
        try:
            rows = _read_jsonl(directory / name)
        except json.JSONDecodeError as error:
            raise EvidenceConflict(f"{name} 不是合法 JSONL：{error}") from error
        for index, row in enumerate(rows, start=1):
            absent = [column for column in DELIVERY_ROW_FIELDS[name] if column not in row]
            if absent:
                raise EvidenceConflict(f"{name} 第 {index} 行缺少约定列：{absent}")
        ids = [str(row.get("unit_id", "")) for row in rows]
        if len(set(ids)) != len(ids):
            raise EvidenceConflict(f"{name} 的 unit_id 重复")
        tables[name] = rows
    report = json.loads((directory / "validation_report.json").read_text(encoding="utf-8"))
    return DeliveryPackage(
        files={name: str(declared[name]["sha256"]) for name in declared},
        tables=tables,
        manifest=manifest,
        validation_report=report,
    )

# ---------------------------------------------------------------------- 证据
@dataclass(frozen=True)
class EvidenceEnvelope:
    """适配器输出的归一化证据。"""

    evidence_id: str
    kind: str
    stage: str
    source: str
    signer: str
    signed_at: str
    strategy: str
    strategy_version: str
    batch_id: str
    dataset: str
    version: str
    change_kind: str | None
    retire_unit_ids: tuple[str, ...]
    units: tuple[dict[str, str], ...]
    input_snapshot_sha256: str
    payload_sha256: str
    signature: str
    canon_version: str
    body: dict[str, Any] = field(default_factory=dict)

    def signed_view(self) -> dict[str, Any]:
        """签名覆盖的全部字段（含正文），由唯一规范化函数序列化。"""
        return {
            "canon_version": self.canon_version,
            "evidence_id": self.evidence_id,
            "kind": self.kind,
            "stage": self.stage,
            "source": self.source,
            "signer": self.signer,
            "signed_at": self.signed_at,
            "strategy": self.strategy,
            "strategy_version": self.strategy_version,
            "batch_id": self.batch_id,
            "dataset": self.dataset,
            "version": self.version,
            "change_kind": self.change_kind,
            "retire_unit_ids": list(self.retire_unit_ids),
            "units": [dict(item) for item in self.units],
            "input_snapshot_sha256": self.input_snapshot_sha256,
            "body": dict(self.body),
        }


_EVIDENCE_FIELDS = (
    "evidence_id",
    "kind",
    "stage",
    "source",
    "signer",
    "signed_at",
    "strategy",
    "strategy_version",
    "batch_id",
    "dataset",
    "version",
    "change_kind",
    "retire_unit_ids",
    "units",
    "input_snapshot_sha256",
    "payload_sha256",
    "signature",
    "canon_version",
)


def canonical_bytes(view: dict[str, Any]) -> bytes:
    """唯一、带版本号的规范化序列化；签名与验签共用。"""
    return _dumps(view).encode("utf-8")


def evidence_set_sha256(envelopes: list[EvidenceEnvelope]) -> str:
    """本次评估所用证据集合的指纹（含正文与签名），用于签核/提交前复验。"""
    return _sha(
        _dumps(
            [
                {
                    "stage": item.stage,
                    "payload_sha256": item.payload_sha256,
                    "signature": item.signature,
                    "canon_version": item.canon_version,
                }
                for item in sorted(envelopes, key=lambda env: env.stage)
            ]
        )
    )


def payload_digest(view: dict[str, Any]) -> str:
    """从实际字段重算的摘要（不包含 payload_sha256 / signature）。"""
    return _sha(
        canonical_bytes({k: v for k, v in view.items() if k not in ("payload_sha256", "signature")})
    )


def envelope_from_dict(data: dict[str, Any]) -> EvidenceEnvelope:
    """把上游报告归一化为信封；缺字段明确报错，不补默认值。"""
    stage = str(data.get("stage") or "")
    if stage not in ("s3", "s4", "s5"):
        raise GateError(f"证据缺少合法 stage：{stage!r}")
    units = data.get("units")
    if not isinstance(units, list) or not units:
        raise GateError(f"{stage} 证据缺少 units（逐条审核对象）")
    normalized: list[dict[str, str]] = []
    for item in units:
        if not isinstance(item, dict):
            raise GateError(f"{stage} 证据的 units 必须是对象数组")
        normalized.append({str(key): str(value) for key, value in item.items()})
    for item in normalized:
        uid = item.get("unit_id", "")
        if not uid or SHA256_RE.fullmatch(item.get("content_sha256", "")) is None:
            raise GateError(f"{stage} 证据的单元缺 unit_id 或内容指纹")
    retire = data.get("retire_unit_ids") or []
    if not isinstance(retire, list):
        raise GateError(f"{stage} 证据的 retire_unit_ids 必须是数组")
    body = {key: value for key, value in data.items() if key not in _EVIDENCE_FIELDS}
    return EvidenceEnvelope(
        evidence_id=str(data.get("evidence_id", "")),
        kind=str(data.get("kind", "trusted")),
        stage=stage,
        source=str(data.get("source", "")),
        signer=str(data.get("signer", "")),
        signed_at=str(data.get("signed_at", "")),
        strategy=str(data.get("strategy", "")),
        strategy_version=str(data.get("strategy_version", "")),
        batch_id=str(data.get("batch_id", "")),
        dataset=str(data.get("dataset", "")),
        version=str(data.get("version", "")),
        change_kind=None if data.get("change_kind") is None else str(data.get("change_kind")),
        retire_unit_ids=tuple(str(item) for item in retire),
        units=tuple(normalized),
        input_snapshot_sha256=str(data.get("input_snapshot_sha256", "")),
        payload_sha256=str(data.get("payload_sha256", "")),
        signature=str(data.get("signature", "")),
        canon_version=str(data.get("canon_version", "")),
        body=body,
    )


def _mac(secret: bytes, digest: str) -> str:
    return base64.b64encode(
        hmac.new(secret, digest.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")


def sign_evidence(data: dict[str, Any], secret: bytes) -> dict[str, Any]:
    """受控来源签名：写 canon_version → 由实际字段计算摘要 → 对摘要做 HMAC。"""
    payload = {
        key: value for key, value in data.items() if key not in ("payload_sha256", "signature")
    }
    payload.setdefault("canon_version", CANON_SIGNATURE_VERSION)
    envelope = envelope_from_dict({**payload, "payload_sha256": "", "signature": ""})
    digest = payload_digest(envelope.signed_view())
    payload["payload_sha256"] = digest
    payload["signature"] = _mac(secret, digest)
    return payload


class EvidenceSource(Protocol):
    """证据来源适配器：文件导出与 API 共用这两个方法。

    扫描型（一次性）来源可以额外提供 ``single_read()``：返回一个**本次写入内**只读一次、
    结果可缓存的视图；未提供时按普通来源每次重新读取。
    """

    def fetch(self, batch_id: str, stage: str) -> EvidenceEnvelope: ...

    def list_files(self, batch_id: str) -> list[str]: ...


class CachedEvidenceView:
    """单次操作内的证据快照：同一批次/阶段的原文只读一次，之后复用同一结果。

    用于扫描型来源——门禁（commit）与台账验证器在**同一次写入**里都要重验时，
    不会因为“第二次读不到原文”被判成材料变化。快照由 ``operation_scope()`` 创建，
    作用域结束即失效；下一次写入重新建立，不会复用上一次操作的任何结果。
    """

    def __init__(
        self, source: EvidenceSource, factory: Callable[[], EvidenceSource]
    ) -> None:
        self._source = source
        self._factory = factory
        self._view: EvidenceSource | None = None
        self._cache: dict[tuple[str, str], EvidenceEnvelope] = {}

    @property
    def source(self) -> EvidenceSource:
        return self._source

    def _fetch_from(self) -> EvidenceSource:
        if self._view is None:
            self._view = self._factory()
        return self._view

    def fetch(self, batch_id: str, stage: str) -> EvidenceEnvelope:
        key = (batch_id, stage)
        if key not in self._cache:
            self._cache[key] = self._fetch_from().fetch(batch_id, stage)
        return self._cache[key]

    def list_files(self, batch_id: str) -> list[str]:
        return self._source.list_files(batch_id)


def operation_source(source: EvidenceSource) -> EvidenceSource:
    """为一次操作建立证据快照（扫描型来源通过 ``single_read()`` 提供一次性视图）。"""
    factory = getattr(source, "single_read", None)
    if callable(factory):
        return CachedEvidenceView(source, factory)
    return source


def _raw_source(snapshot: EvidenceSource) -> EvidenceSource:
    """快照背后的原始来源（普通来源原样返回）。"""
    if isinstance(snapshot, CachedEvidenceView):
        return snapshot.source
    return snapshot


def _write_key(record: lg.BatchRecord, review: dict[str, Any]) -> tuple[str, str]:
    """一次写入的身份：记录内容指纹 + 审核证据内容（判定“同一次写入”）。"""
    return (lg.compute_batch_sha256(record), _dumps(review))


def scope_snapshot(source: EvidenceSource) -> EvidenceSource:
    """外层操作使用的快照：来源已是快照则原样复用，否则新建一次。"""
    if isinstance(source, CachedEvidenceView):
        return source
    return operation_source(source)


@dataclass(frozen=True)
class OperationScope:
    """一次**外层操作**的证据快照。

    生命周期约定（p6 返修的核心）：
    - 由 ``operation_scope()`` 在进入时创建，退出时（成功、异常、提前返回）销毁；
    - 只有**同一次**外层操作内的步骤（门禁指纹重验、输入一致性核对、内部台账写入）
      会拿到它：由快照对象本身携带（``OperationScope.of(snapshot)``），不放在任何
      实例字段里，因此不存在“上一次操作残留的快照被下一次写入复用”；
    - 独立的台账写入没有外层操作，每次都会新开一份快照。
    """

    snapshot: EvidenceSource

    @classmethod
    def of(cls, snapshot: EvidenceSource) -> OperationScope:
        return cls(snapshot)

    def shares(self, source: EvidenceSource | None) -> bool:
        """本次操作的正验是否就来自该来源（没给来源时视为同一次操作）。"""
        if source is None:
            return True
        snapshot = self.snapshot
        if snapshot is source:
            return True
        return isinstance(snapshot, CachedEvidenceView) and snapshot.source is source


@contextmanager
def operation_scope(
    source: EvidenceSource, shared: OperationScope | None = None
) -> Iterator[OperationScope]:
    """建立一次操作的证据快照，作用域结束即失效（无跨写入共享状态）。"""
    yield shared if shared is not None else OperationScope.of(scope_snapshot(source))


class FileEvidenceSource:
    """文件适配器：读取 ``<root>/<batch_id>/<stage>.json``。

    只提供文件读取，不携带任何“生产/信任”开关；来源是否可信由受控来源登记决定。
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, batch_id: str, stage: str) -> Path:
        return self.root / batch_id / f"{stage}.json"

    def fetch(self, batch_id: str, stage: str) -> EvidenceEnvelope:
        path = self._path(batch_id, stage)
        if not path.is_file():
            raise EvidenceUnavailable(f"缺少 {stage} 证据文件：{batch_id}/{stage}.json")
        return envelope_from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_files(self, batch_id: str) -> list[str]:
        directory = self.root / batch_id
        if not directory.is_dir():
            return []
        return sorted(item.name for item in directory.glob("*.json"))


# ---------------------------------------------------------------------- 配置
@dataclass(frozen=True)
class TrustedIssuer:
    """受控来源登记：谁在哪一阶段、对哪些数据集可信。"""

    signer: str
    stage: str
    secret: bytes
    dataset_scope: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProductionTrust:
    """生产信任配置：只能从独立受控文件加载，不能由数据自报或被开关提升。"""

    strategy: str
    strategy_version: str
    issuers: tuple[TrustedIssuer, ...]
    signoff_roles: tuple[str, ...]
    source: str


def load_production_trust(path: str | Path) -> ProductionTrust:
    """加载生产信任配置；文件缺失或内容不完整直接失败（正式入口保持关闭）。"""
    file = Path(path)
    if not file.is_file():
        raise GateError(f"生产信任配置不存在：{file}；正式入口保持关闭")
    data = json.loads(file.read_text(encoding="utf-8"))
    if data.get("role") != "production":
        raise GateError("生产信任配置必须声明 role=production（测试配置不能冒充生产）")
    issuers = []
    for item in data.get("issuers") or ():
        secret = item.get("secret_hex")
        if not isinstance(secret, str) or not secret:
            raise GateError("生产信任配置的每个签发者都要有 secret_hex 密钥")
        try:
            key = bytes.fromhex(secret)
        except ValueError as error:
            raise GateError("生产信任配置的 secret_hex 不是合法十六进制") from error
        issuers.append(
            TrustedIssuer(
                str(item["signer"]),
                str(item["stage"]),
                key,
                tuple(str(name) for name in item.get("dataset_scope") or ()),
            )
        )
    roles = tuple(str(role) for role in data.get("signoff_roles") or ())
    if not issuers or not roles:
        raise GateError("生产信任配置缺少签发者或签核角色")
    return ProductionTrust(
        str(data["strategy"]),
        str(data["strategy_version"]),
        tuple(issuers),
        roles,
        str(file.resolve()),
    )


@dataclass(frozen=True)
class ValidationTrust:
    """隔离测试信任配置：与生产共享同一套核验器，但结论永远是“演练”。"""

    strategy: str
    strategy_version: str
    issuers: tuple[TrustedIssuer, ...]
    signoff_roles: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class ReviewPolicy:
    """已生效审核策略（正式须来自生效记录；阶段 A 为隔离测试配置）。"""

    strategy: str
    version: str
    status: str = "active"
    s3_pass_rate: float = 0.90
    s4_require_all: bool = True
    s4_sample_rate: float = 0.10
    kappa_gate: float | None = None
    s5_signoff_required: bool = True
    s4_rule_conflict: bool = True
    sampling_source: str = DEFAULT_SAMPLING_SOURCE
    checks: tuple[str, ...] = KNOWN_CHECKS
    unimplemented_checks: tuple[str, ...] = ()
    not_applicable: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """完整策略快照：签核后重验必须用同一份，不得重建为较宽默认值。"""
        return {
            "strategy": self.strategy,
            "version": self.version,
            "status": self.status,
            "s3_pass_rate": self.s3_pass_rate,
            "s4_require_all": self.s4_require_all,
            "s4_sample_rate": self.s4_sample_rate,
            "kappa_gate": self.kappa_gate,
            "s5_signoff_required": self.s5_signoff_required,
            "s4_rule_conflict": self.s4_rule_conflict,
            "sampling_source": self.sampling_source,
            "checks": list(self.checks),
            "unimplemented_checks": list(self.unimplemented_checks),
            "not_applicable": dict(self.not_applicable),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewPolicy:
        """按快照原样恢复（字段缺失即报错，不补默认值）。"""
        required = set(cls.to_dict(cls(strategy="", version="")).keys())
        missing = sorted(required - set(data))
        if missing:
            raise GateError(f"策略快照缺少字段：{missing}")
        return cls(
            strategy=str(data["strategy"]),
            version=str(data["version"]),
            status=str(data["status"]),
            s3_pass_rate=float(data["s3_pass_rate"]),
            s4_require_all=bool(data["s4_require_all"]),
            s4_sample_rate=float(data["s4_sample_rate"]),
            kappa_gate=None if data["kappa_gate"] is None else float(data["kappa_gate"]),
            s5_signoff_required=bool(data["s5_signoff_required"]),
            s4_rule_conflict=bool(data["s4_rule_conflict"]),
            sampling_source=str(data["sampling_source"]),
            checks=tuple(str(name) for name in data["checks"]),
            unimplemented_checks=tuple(str(name) for name in data["unimplemented_checks"]),
            not_applicable={str(k): str(v) for k, v in dict(data["not_applicable"]).items()},
        )


@dataclass(frozen=True)
class LeakBaseline:
    baseline_id: str
    hashes: frozenset[str]
    published_at: str
    signer: str


@dataclass(frozen=True)
class LicenseEvidence:
    s1_report_sha256: str
    sources: dict[str, str]
    licenses: dict[str, str]
    content_hashes: dict[str, str]


@dataclass(frozen=True)
class AntiCheatMaterials:
    """独立防作弊材料（防泄漏维护人 / 评测运营方提供，与审核证据分开流通）。

    - ``baseline_questions``：一次重放性检测用的**已通过泄漏基准**的题面（不参与放行）
    - ``public_corpus``：公共基线语料（doc_id → 全文）用于近似复述检测
    - 两侧都可为空：空材料只会让对应子检查 ``missing/unimplemented``，绝不放行。

    按设计 §6.3 / 外包规范 AC-01、AC-11、VL-06：红队集与密封验收集必须与该批次隔离，
    不能作为“语料”进入被测索引，也不能与交付题面/金标准重合。
    """

    baseline_id: str = ""
    baseline_questions: tuple[dict[str, str], ...] = ()
    public_corpus: dict[str, str] = field(default_factory=dict)
    source: str = ""
    # 隐藏集申诉流程授权（真实隐藏集与申诉责任人，阶段 B 材料）
    hidden_set_authorized: bool = False


@dataclass(frozen=True)
class IndependentSampling:
    """独立抽样复核材料：由审核方按来源指纹从**实际交付单元**里抽取。

    ``draw(receipt_seed, unit_count)`` 返回被抽中的下标序列；门禁据此复算，
    与 S4 证据里声明的 ``sampled_unit_ids`` 以及 ``sampling_source`` 逐项比对。
    """

    source: str
    draw: Callable[[str, int], list[int]]


@dataclass(frozen=True)
class DeliveryPackage:
    """一次从交付目录读出的实际工件（检查、暂存、冻结、发布都用这份实物）。"""

    files: dict[str, str]
    tables: dict[str, list[dict[str, Any]]]
    manifest: dict[str, Any]
    validation_report: dict[str, Any]

    def unit_ids(self, name: str) -> list[str]:
        return [str(row.get("unit_id", "")) for row in self.tables[name]]

    def by_unit(self, name: str) -> dict[str, dict[str, Any]]:
        return {str(row.get("unit_id", "")): row for row in self.tables[name]}


@dataclass(frozen=True)
class DeliveryPlan:
    dataset: str
    version: str
    units: tuple[dict[str, Any], ...]
    budget: int | None
    minimum_units: int
    sampling: dict[str, int] = field(default_factory=dict)
    effective_context: dict[str, dict[str, str]] = field(default_factory=dict)
    derived_pairs: dict[str, str] = field(default_factory=dict)
    pair_counterparts: dict[str, str] = field(default_factory=dict)
    delivery_dir: str | None = None
    current_units: dict[str, str] | None = None
    retire_unit_ids: tuple[str, ...] = ()
    change_kind: str | None = None
    prereserved: int = 0
    # 审核方独立抽样器（可选）：只用于 sampling 检查，不进入放行身份
    sampling_draw: IndependentSampling | None = None

    def unit_map(self) -> dict[str, str]:
        return {str(item["unit_id"]): str(item["content_sha256"]) for item in self.units}


@dataclass(frozen=True)
class ReleaseRequest:
    batch_id: str
    plan: DeliveryPlan
    policy: ReviewPolicy
    prereserved: int = 0

    def frozen(self) -> ReleaseRequest:
        """冻结为不可变规范形态（幂等身份与回执绑定都基于它）。"""
        return self


@dataclass
class GateReport:
    batch_id: str
    stage: str
    release_authorized: bool
    reasons: list[str]
    checks: list[dict[str, Any]]
    receipt: dict[str, Any]
    materials: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "stage": self.stage,
            "release_authorized": self.release_authorized,
            "reasons": list(self.reasons),
            "checks": list(self.checks),
            "receipt": dict(self.receipt),
            "materials": dict(self.materials),
        }


def _inline_canonical(item: dict[str, Any]) -> dict[str, Any]:
    """内联单元的审核正文（来自六文件实际行；只用于重验，不是什么自报证据）。"""
    return dict(item[INLINE_UNIT_ID])


def scope_of(request: ReleaseRequest) -> dict[str, Any]:
    """一次放行的完整审核范围：批次、数据集/版本、变更信息、全部单元与指纹、策略。"""
    plan = request.plan
    units = sorted(
        (
            {
                "unit_id": str(item["unit_id"]),
                "content_sha256": str(item["content_sha256"]),
                **({"unit_scope_inline": _inline_canonical(item)} if INLINE_UNIT_ID in item else {}),
            }
            for item in plan.units
        ),
        key=lambda item: str(item["unit_id"]),
    )
    return {
        "batch_id": request.batch_id,
        "dataset": plan.dataset,
        "version": plan.version,
        "change_kind": plan.change_kind,
        "retire_unit_ids": sorted(plan.retire_unit_ids),
        "units": units,
        "strategy": request.policy.strategy,
        "strategy_version": request.policy.version,
    }


def scope_of_record(record: lg.BatchRecord) -> dict[str, Any]:
    """从实际台账批次重建审核范围（验证器与台账重算时使用）。"""
    units = sorted(
        (
            {
                "unit_id": unit.unit_id,
                "content_sha256": unit.content_sha256,
                **({"unit_scope_inline": dict(unit.inline)} if unit.inline else {}),
            }
            for unit in record.units
        ),
        key=lambda item: str(item["unit_id"]),
    )
    review = record.review if isinstance(record.review, dict) else {}
    return {
        "batch_id": record.batch_id,
        "dataset": record.dataset,
        "version": record.version,
        "change_kind": record.change_kind,
        "retire_unit_ids": sorted(record.retire_unit_ids),
        "units": units,
        "strategy": str(review.get("strategy", "")),
        "strategy_version": str(review.get("strategy_version", "")),
    }


def scope_sha256(scope: dict[str, Any]) -> str:
    return _sha(_dumps(scope))


# ---------------------------------------------------------------------- 门禁
class S5Gate:
    """S5 门禁：证据核验 → 检查执行 → 签核 → 暂存 / 提交 / 恢复。"""

    def __init__(
        self,
        workdir: str | Path,
        *,
        issuers: tuple[TrustedIssuer, ...] = (),
        leak_baseline: LeakBaseline | None = None,
        license_evidence: LicenseEvidence | None = None,
        signoff_roles: tuple[str, ...] = (),
        approved_strategies: tuple[str, ...] = (),
        production: ProductionTrust | None = None,
        validation: ValidationTrust | None = None,
        clock: Callable[[], str] = _now,
    ) -> None:
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._issuers = {item.signer: item for item in issuers}
        self.leak_baseline = leak_baseline
        self.license_evidence = license_evidence
        # 独立防作弊 / 独立抽样材料由审核方配置；缺省为空，对应检查如实阻塞
        self.anti_cheat_materials: AntiCheatMaterials | None = None
        self.sampling: IndependentSampling | None = None
        # 审核方提供的“历史批次单元内容”映射（用于重放检测；不与审核证据混用）
        self.prior_batches: dict[str, dict[str, Any]] = {}
        self.signoff_roles = tuple(signoff_roles)
        self.approved_strategies = tuple(approved_strategies)
        self.production = production
        self.validation = validation
        self._clock = clock
        # 当前**外层操作**（一次 gate.commit / 一次只读重验）的快照，仅在作用域内有效
        self._live_operation: OperationScope | None = None
        # 本次外层操作正在使用的证据快照（台账写入据此判断是否同一次操作）
        self._live_snapshot: EvidenceSource | None = None
        # 审核方在门禁上登记的**当前证据来源**（只由审核方设置；run/sign/commit 共用）
        self.evidence_source: EvidenceSource | None = None
        self.signer_source: EvidenceSource | None = None
        self._db = sqlite3.connect(self.workdir / "s5_receipts.sqlite", isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                scope TEXT NOT NULL,
                record_scope TEXT,
                scope_sha256 TEXT NOT NULL,
                state TEXT NOT NULL,
                dataset TEXT,
                version TEXT,
                strategy TEXT,
                review TEXT,
                report TEXT NOT NULL,
                evidence_sha256 TEXT,
                ledger_batch_sha256 TEXT,
                ledger_content_sha256 TEXT,
                input_fingerprint_sha256 TEXT,
                signature_signer TEXT,
                reviewed_rows TEXT,
                expected_batch_sha256 TEXT,
                ledger_batch_id TEXT,
                package_sha256 TEXT,
                files TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_receipts_batch ON receipts(batch_id);
            CREATE INDEX IF NOT EXISTS ix_receipts_request ON receipts(request_sha256);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                event TEXT NOT NULL,
                detail TEXT NOT NULL
            );
            """
        )

    # ------------------------------------------------------------ 生命周期
    def with_review_materials(
        self,
        plan: DeliveryPlan | None = None,
        *,
        anti_cheat: AntiCheatMaterials | None = None,
        sampling: IndependentSampling | None = None,
    ) -> S5Gate:
        """登记审核方提供的独立材料（防作弊 / 独立抽样），返回自身便于链式调用。"""
        if anti_cheat is not None:
            self.anti_cheat_materials = anti_cheat
        if sampling is not None:
            self.sampling = sampling
        elif plan is not None and plan.sampling_draw is not None:
            self.sampling = plan.sampling_draw
        return self

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> S5Gate:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _event(self, receipt_id: str, event: str, detail: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO events(at, receipt_id, event, detail) VALUES(?, ?, ?, ?)",
            (self._clock(), receipt_id, event, _dumps(detail)),
        )

    def receipt(self, receipt_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def receipt_for_request(self, request: ReleaseRequest) -> dict[str, Any] | None:
        """**已正式提交**的同一业务请求回执（唯一可复用的幂等身份，R1）。

        未提交的评估（draft / blocked / signed / staged）一律不复用：证据、策略或基准变化后
        必须重新核验；首次缺材料、后续补齐材料的场景也按此重新评估。
        """
        row = self._db.execute(
            "SELECT * FROM receipts WHERE request_sha256 = ? AND state = 'submitted'"
            " ORDER BY created_at DESC LIMIT 1",
            (request_sha256(request),),
        ).fetchone()
        return None if row is None else dict(row)

    def events(self, receipt_id: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self._db.execute(
                "SELECT seq, at, event, detail FROM events WHERE receipt_id = ? ORDER BY seq",
                (receipt_id,),
            )
        ]

    def _trust_for(
        self, request: ReleaseRequest
    ) -> tuple[dict[str, TrustedIssuer], tuple[str, ...], str]:
        """本次运行可用的受控来源、签核角色与信任来源（production / validation / none）。

        生产信任只认 ``ProductionTrust``（独立受控配置）且策略与生效登记一致；
        测试信任只认 ``ValidationTrust``，用它时结论永远是演练；
        两者都不匹配时没有任何受控来源，所有证据都会被拒。
        """
        policy = request.policy
        if (
            self.production is not None
            and policy.strategy == self.production.strategy
            and policy.version == self.production.strategy_version
            and policy.strategy in self.approved_strategies
        ):
            return (
                {item.signer: item for item in self.production.issuers},
                self.production.signoff_roles,
                "production",
            )
        if (
            self.validation is not None
            and policy.strategy == self.validation.strategy
            and policy.version == self.validation.strategy_version
        ):
            return (
                {item.signer: item for item in self.validation.issuers},
                self.validation.signoff_roles,
                "validation",
            )
        return {}, (), "none"

    # ------------------------------------------------------------ 证据核验
    @staticmethod
    def _issuer_for(envelope: EvidenceEnvelope, issuers: dict[str, TrustedIssuer]) -> TrustedIssuer:
        if envelope.canon_version != CANON_SIGNATURE_VERSION:
            raise EvidenceRejected(
                f"证据 {envelope.evidence_id} 的规范化版本 {envelope.canon_version!r} 不受支持，"
                f"当前只接受 {CANON_SIGNATURE_VERSION}（旧格式需重签）"
            )
        issuer = issuers.get(envelope.signer)
        if issuer is None:
            raise EvidenceRejected(f"审核人 {envelope.signer!r} 不在受控来源登记中（身份无权）")
        if issuer.stage != envelope.stage:
            raise EvidenceRejected(
                f"{envelope.stage} 证据由 {envelope.signer} 签发，但其授权阶段是 {issuer.stage}"
            )
        if issuer.dataset_scope and envelope.dataset not in issuer.dataset_scope:
            raise EvidenceRejected(f"{envelope.signer} 的授权范围不含数据集 {envelope.dataset}")
        if REVIEW_TIME_RE.fullmatch(envelope.signed_at) is None:
            raise EvidenceRejected(f"证据签署时间格式不合规：{envelope.signed_at!r}")
        return issuer

    def verify_integrity(
        self, envelope: EvidenceEnvelope, *, issuers: dict[str, TrustedIssuer]
    ) -> None:
        """先从当前实际字段重算摘要，再核对声明摘要与 HMAC（F1）。"""
        issuer = self._issuer_for(envelope, issuers)
        recomputed = payload_digest(envelope.signed_view())
        if not hmac.compare_digest(recomputed, envelope.payload_sha256):
            raise EvidenceRejected(
                f"证据 {envelope.evidence_id} 的正文与声明摘要不符（改字段后未重签）"
            )
        if not hmac.compare_digest(_mac(issuer.secret, recomputed), envelope.signature):
            raise EvidenceRejected(f"证据 {envelope.evidence_id} 的签名与正文不符（来源不符）")

    @staticmethod
    def _verify_binding(
        envelope: EvidenceEnvelope, request: ReleaseRequest, *, expected_snapshot: str
    ) -> None:
        plan = request.plan
        if envelope.batch_id != request.batch_id:
            raise EvidenceRejected(
                f"证据批次 {envelope.batch_id!r} 与请求 {request.batch_id!r} 不符"
            )
        if envelope.dataset != plan.dataset or envelope.version != plan.version:
            raise EvidenceRejected(
                f"证据审核对象 {envelope.dataset} {envelope.version} 与本次 "
                f"{plan.dataset} {plan.version} 不符"
            )
        if envelope.change_kind != plan.change_kind:
            raise EvidenceRejected(
                f"证据的变更类型 {envelope.change_kind!r} 与本次 {plan.change_kind!r} 不符"
            )
        if sorted(envelope.retire_unit_ids) != sorted(plan.retire_unit_ids):
            raise EvidenceRejected("证据的退役对象集合与本次交付不一致")
        if (
            envelope.strategy != request.policy.strategy
            or envelope.strategy_version != request.policy.version
        ):
            raise EvidenceRejected(
                f"证据策略 {envelope.strategy}/{envelope.strategy_version} 与生效策略 "
                f"{request.policy.strategy}/{request.policy.version} 不符"
            )
        if envelope.input_snapshot_sha256 != expected_snapshot:
            raise EvidenceRejected(f"证据 {envelope.evidence_id} 审核的输入快照与当前输入不一致")

    def verify_evidence(
        self,
        envelope: EvidenceEnvelope,
        request: ReleaseRequest,
        *,
        expected_snapshot: str,
    ) -> None:
        if envelope.kind != "trusted":
            raise EvidenceRejected(
                f"证据 {envelope.evidence_id} 是 {envelope.kind}（模拟/自证），不能用于正式放行"
            )
        issuers, _, kind = self._trust_for(request)
        if kind == "none":
            raise EvidenceRejected("没有可用的受控来源登记（生产信任配置缺失），拒绝证据")
        self.verify_integrity(envelope, issuers=issuers)
        self._verify_binding(envelope, request, expected_snapshot=expected_snapshot)
        if request.policy.status != "active":
            raise EvidenceRejected(
                f"策略 {request.policy.strategy} 状态为 {request.policy.status}，不能正式放行"
            )

    # ------------------------------------------------------------ 检查
    @staticmethod
    def _check(layer: str, status: str, detail: str, basis: str = "") -> dict[str, Any]:
        if status not in STATUSES:
            raise GateError(f"状态 {status} 不在 {STATUSES}")
        return {"layer": layer, "status": status, "detail": detail, "basis": basis}

    @staticmethod
    def _declared_unimplemented(request: ReleaseRequest) -> tuple[str, ...]:
        """策略声明未实现、且**没有**执行器的项（有执行器的项由执行器给结论）。"""
        executed = {
            "schema", "unit_id_uniqueness", "four_jsonl_links", "s3", "s4", "pairing",
            "derived_pairing", "leak", "leakage", "quota", "source_license",
            "process_evidence", "delivery", "anti_cheat", "sampling",
        }
        return tuple(
            name for name in request.policy.unimplemented_checks if name not in executed
        )

    def _not_applicable(self, name: str, request: ReleaseRequest) -> tuple[bool, str]:
        basis = request.policy.not_applicable.get(name)
        return (basis is not None and bool(basis.strip()), str(basis or ""))

    def _layer_schema(self, request: ReleaseRequest) -> dict[str, Any]:
        """按题型检查必填字段；未支持的题型明确未实现，不报通过（F6）。"""
        plan = request.plan
        required = UNIT_SCHEMA.get(plan.dataset)
        if not plan.units:
            return self._check("schema", "failed", "本批没有任何待交付单元")
        if required is None:
            return self._check(
                "schema", "unimplemented", f"{plan.dataset} 的题型 Schema 尚未接入，不能报通过"
            )
        ids = [str(item.get("unit_id", "")) for item in plan.units]
        if len(set(ids)) != len(ids):
            return self._check("schema", "failed", "本批单元编号重复（唯一 unit_id 不通过）")
        for item in plan.units:
            uid = str(item.get("unit_id", ""))
            if str(item.get("dataset", plan.dataset)) != plan.dataset:
                return self._check("schema", "failed", f"{uid} 不属于数据集 {plan.dataset}")
            if SHA256_RE.fullmatch(str(item.get("content_sha256", ""))) is None:
                return self._check("schema", "failed", f"{uid} 内容指纹不合规")
            missing = [name for name in required if item.get(name) in (None, "", [])]
            if missing:
                return self._check(
                    "schema", "failed", f"{uid} 缺少 {plan.dataset} 题型的必填字段：{missing}"
                )
            problem = _typed_schema_problem(plan.dataset, item)
            if problem is not None:
                return self._check("schema", "failed", f"{uid}：{problem}")
        ok, basis = self._not_applicable("four_jsonl_links", request)
        four = all(item.get("link") for item in plan.units) and bool(plan.effective_context)
        if not four and not ok:
            return self._check("schema", "failed", "四份 JSONL 的编号集合关联不完整")
        return self._check(
            "schema", "passed", f"{len(ids)} 个单元通过 {plan.dataset} 题型 Schema 与编号唯一性"
        )

    def _layer_policy_state(self, request: ReleaseRequest, source: str) -> dict[str, Any]:
        policy = request.policy
        if policy.status != "active":
            return self._check(
                "policy",
                "failed",
                f"策略 {policy.strategy}/{policy.version} 状态为 {policy.status}",
            )
        if source == "production":
            return self._check("policy", "passed", "生效策略来自生产信任配置")
        return self._check(
            "policy",
            "passed",
            "使用隔离测试策略（阶段 A），本次结论不会产生正式放行",
            "生产信任配置缺失时正式入口保持关闭（F2）",
        )

    def _layer_s3(self, request: ReleaseRequest, evidence: EvidenceEnvelope) -> dict[str, Any]:
        """候选批次通过率与最终交付覆盖率分开核验（F4）。"""
        plan = request.plan
        delivered = plan.unit_map()
        checked = {item["unit_id"]: item for item in evidence.units}
        results = evidence.body.get("candidate_results")
        denominator = evidence.body.get("candidates")
        if not isinstance(denominator, int) or denominator <= 0:
            return self._check("s3", "missing", "S3 报告缺少候选分母（candidates），无法核对通过率")
        if not isinstance(results, list) or len(results) != denominator:
            return self._check(
                "s3",
                "failed",
                f"候选明细 {len(results) if isinstance(results, list) else 0} 条与声明分母 "
                f"{denominator} 不一致，分母不可追溯",
            )
        if len(evidence.units) > denominator:
            return self._check("s3", "failed", "候选结果条数超过声明分母，分母不可追溯")
        targets = delivered
        missing_all = sorted(
            uid for uid in targets if uid not in {item["unit_id"] for item in evidence.units}
        )
        if missing_all:
            return self._check("s3", "failed", f"最终交付单元缺少 S3 结果：{missing_all[:5]}")
        # R2：逐候选结果必须与 units 的结论一一对应（同集合、同内容指纹、同结论）
        unit_ids = [item["unit_id"] for item in evidence.units]
        if len(set(unit_ids)) != len(unit_ids):
            return self._check("s3", "failed", "候选单元存在重复 unit_id，统计不可追溯")
        for item, verdict in zip(evidence.units, results, strict=True):
            if verdict not in ("pass", "fail"):
                return self._check("s3", "failed", f"候选结论取值不合规：{verdict!r}")
            if (verdict == "pass") != (item.get("verdict") == "pass"):
                return self._check(
                    "s3",
                    "failed",
                    f"候选 {item['unit_id']} 的汇总结论与逐条结果不一致"
                    f"（{verdict} vs {item.get('verdict')!r}）",
                )
        for item in evidence.units:
            if SHA256_RE.fullmatch(str(item.get("content_sha256", ""))) is None:
                return self._check("s3", "failed", f"候选 {item['unit_id']} 内容指纹不合规")
        passed = sum(1 for item in results if item == "pass")
        rate = passed / denominator
        # 交付单元必须来自“通过”候选；失败候选只归档，不得混进交付
        passed_ids = {item["unit_id"] for item in evidence.units if item.get("verdict") == "pass"}
        delivered_bad = sorted(uid for uid in targets if uid not in passed_ids)
        if delivered_bad:
            return self._check("s3", "failed", f"交付单元来自未通过候选：{delivered_bad[:5]}")
        if rate < request.policy.s3_pass_rate:
            return self._check(
                "s3",
                "failed",
                f"候选通过率 {passed}/{denominator}={rate:.2%} 低于策略 "
                f"{request.policy.s3_pass_rate:.0%}",
            )
        missing = sorted(set(delivered) - set(checked))
        if missing:
            return self._check("s3", "failed", f"最终交付单元缺少 S3 结果：{missing[:5]}")
        bad = [
            uid
            for uid, content in delivered.items()
            if checked[uid].get("verdict") != "pass"
            or checked[uid].get("content_sha256") != content
        ]
        if bad:
            return self._check("s3", "failed", f"交付单元未通过 S3 或内容指纹不符：{bad[:5]}")
        return self._check(
            "s3",
            "passed",
            f"候选通过率 {passed}/{denominator}={rate:.2%}，最终交付 {len(delivered)} 条逐条通过",
        )

    # ------------------------------------------------------------ 防作弊 / 独立抽样
    def _anti_cheat_materials(self, ctx: _CheckContext) -> tuple[AntiCheatMaterials, str]:
        """审核方配置的材料优先；来源适配器提供的材料（P4-C）次之；都没有则空材料。"""
        if self.anti_cheat_materials is not None:
            return self.anti_cheat_materials, "审核方配置"
        raw = ctx.materials.get("anti_cheat")
        if isinstance(raw, Mapping):
            return AntiCheatMaterials(
                baseline_id=str(raw.get("baseline_id") or ""),
                baseline_questions=tuple(
                    {str(k): str(v) for k, v in dict(item).items()}
                    for item in (raw.get("baseline_questions") or [])
                ),
                public_corpus={str(k): str(v) for k, v in (raw.get("public_corpus") or {}).items()},
                source=str(raw.get("source") or "来源适配器"),
            ), "来源适配器"
        return AntiCheatMaterials(), "未提供"

    @staticmethod
    def _normalize_question(text: str) -> str:
        """近似复述检测的归一化：空白与全/半角、标点差异不参与比对。"""
        return re.sub(r"[^0-9a-z一-鿿]+", "", str(text).casefold())

    @classmethod
    def _near_duplicate(cls, question: str, other: str) -> bool:
        left, right = cls._normalize_question(question), cls._normalize_question(other)
        if not left or not right:
            return False
        return _similarity(left, right) >= NEAR_DUPLICATE_THRESHOLD

    def _licenses_for(self, units: list[dict[str, Any]]) -> tuple[dict[str, str], tuple[str, ...]]:
        evidence = self.license_evidence
        if evidence is None:
            return {}, tuple(str(item["unit_id"]) for item in units)
        return (
            {str(item["unit_id"]): str(evidence.sources.get(str(item["unit_id"]), "")) for item in units},
            (),
        )

    def _layer_anti_cheat(self, request: ReleaseRequest, ctx: _CheckContext) -> dict[str, Any]:
        """vi.anti_cheat：把“题目/金标准是否被夹带、自证、重放或照抄公共语料”做成可重算的检查。

        阶段 A 已落地 5 个子检查，每个都能用现有材料复算：
        1. **来源分离**：anti_cheat/sampling 材料不得与 S3/S4/S5 审核证据同源、同签名者（自证分离）；
        2. **重放碰撞**：以另一批次号的已审单元重复本批内容 → 判为重放；
        3. **预注入**：交付内容命中已通过的泄漏基准 → 预注入；
        4. **近似复述**：与公共基线语料高度相似（照抄）→ 近似复述；
        5. **跨批重复**：同一批次内重复题面、或与既有台账单元重合（需台账）。
        第 6 项 **隐藏集申诉（held-out appeal）** 需要真实隐藏集与申诉流程授权（阶段 B），
        未获批前如实 ``unimplemented``——整项结论取最差子项。
        """
        materials, origin = self._anti_cheat_materials(ctx)
        delivered = _delivered(request)
        if not materials.source:
            return self._check(
                "anti_cheat",
                "unimplemented",
                "独立防作弊执行器未接入（审核方/维护方需提供独立材料来源）",
                origin,
            )
        problems: list[str] = []
        pending: list[str] = []

        # 1. 来源分离
        evidence_sources = {env.source for env in (ctx.s3, ctx.s4, ctx.s5) if env is not None}
        evidence_signers = {env.signer for env in (ctx.s3, ctx.s4, ctx.s5) if env is not None}
        if materials.source in evidence_sources or materials.source in evidence_signers:
            problems.append("防作弊材料与审核证据同源（自证），不能被当成独立证据")
        if materials.source and materials.source in evidence_signers:
            problems.append("防作弊材料由证据签发者提供（自证）")
        other_signers = {str(item.get("signer") or "") for item in materials.baseline_questions}
        if other_signers & evidence_signers:
            problems.append("基准题面的签发者同时是审核证据签发者（自证）")

        # 2. 重放碰撞：另一批号的已审单元在本批重复出现
        replay: list[str] = []
        # 历史批次只从审核方提供的独立材料来（门禁配置），不从被测单元自带的材料里取
        prior_batches = list(ctx.materials.items()) + list(
            getattr(self, "prior_batches", {}).items()
        )
        for other_id, payload in prior_batches:
            if not other_id.startswith("replay:"):
                continue
            frame = dict(payload) if isinstance(payload, Mapping) else {}
            if str(frame.get("batch_id") or "") == request.batch_id:
                continue
            content = {str(u.get("content_sha256") or "") for u in frame.get("units") or []}
            replay.extend(
                str(item["unit_id"]) for item in delivered if str(item["content_sha256"]) in content
            )
        if replay:
            problems.append(f"重放碰撞：{sorted(set(replay))[:5]} 已在其他批次入账")

        # 3. 预注入：命中已通过的泄漏基准
        hashes = set(self.leak_baseline.hashes) if self.leak_baseline is not None else set()
        injected = [str(item["unit_id"]) for item in delivered if str(item["content_sha256"]) in hashes]
        if injected:
            problems.append(f"预注入：{injected[:5]} 命中已通过的泄漏基准")
        elif self.leak_baseline is None:
            pending.append("缺少泄漏基准（预注入不可核验）")

        # 4. 近似复述：只对公共基线语料
        sources, _ = self._licenses_for(delivered)
        near: list[str] = []
        can_compare = bool(materials.public_corpus)
        for item in delivered:
            uid = str(item["unit_id"])
            if sources.get(uid) not in PUBLIC_CORPUS_SOURCES:
                continue
            if not can_compare:
                pending.append("缺少公共基线语料（近似复述不可核验）")
                break
            question = str(item.get("case") or item.get("payload") or "")
            if any(self._near_duplicate(question, text) for text in materials.public_corpus.values()):
                near.append(uid)
        if near:
            problems.append(f"近似复述：{near[:5]} 与公共基线语料高度相似")

        # 5. 跨批重复（需要台账/已有基线题面）
        seen: dict[str, str] = {}
        duplicates: list[str] = []
        for item in delivered:
            key = self._normalize_question(str(item.get("case") or item.get("payload") or ""))
            if key and key in seen:
                duplicates.append(str(item["unit_id"]))
            else:
                seen[key] = str(item["unit_id"])
        for unit in materials.baseline_questions:
            key = self._normalize_question(str(unit.get("case") or unit.get("payload") or ""))
            if key and key in seen:
                duplicates.append(seen[key])
        if duplicates:
            problems.append(f"跨批重复：{sorted(set(duplicates))[:5]} 与已有单元题面相同")
        if not materials.baseline_questions:
            pending.append("缺少已通过基线的题面（跨批重复只能查本批）")

        # 6. 隐藏集申诉：需要真实隐藏集与申诉授权（阶段 B），未授权前如实未实现
        if not materials.hidden_set_authorized:
            pending.append("隐藏集申诉流程未接入（需真实隐藏集与申诉授权）")

        if problems:
            return self._check("anti_cheat", "failed", "；".join(problems[:4]), origin)
        if pending:
            return self._check("anti_cheat", "unimplemented", "；".join(pending[:4]), origin)
        return self._check(
            "anti_cheat", "passed", "来源分离、重放、预注入、近似复述、跨批重复均通过", origin
        )

    def _sampler_failure(self, attempt: str, error: Exception) -> dict[str, Any]:
        """抽样器调用异常的结构化失败结论（确定性、可机器判定）。"""
        return self._check(
            "sampling",
            "failed",
            f"独立抽样器{attempt}执行失败：{type(error).__name__}: {error}"
            "（任一次异常即判抽样失败，本次放行阻塞；恢复后请重新运行门禁）",
            "87776：抽样器任一次调用异常 → sampling=failed",
        )

    def _layer_sampling(self, request: ReleaseRequest, ctx: _CheckContext) -> dict[str, Any]:
        """vi.sampling：抽样必须由**独立抽样器**从实际交付单元确定性抽取。

        计算：``seed = H(审核内容指纹, 抽样来源指纹, 抽样比例)``；抽样器按 seed 给出下标；
        交付单元按 unit_id 排序后取对应下标得到“应有抽样”。来源证据里的
        ``sampled_unit_ids`` 与 ``sampling_source`` 必须与之逐项一致，数量按
        ``ceil(交付数 × s4_sample_rate)`` 复算。抽取器或来源指纹缺失 → missing。
        """
        policy = request.policy
        # 独立抽样器只能由审核方提供（门禁配置 / 请求计划），不采信被测单元自带信息
        config = self.sampling if self.sampling is not None else request.plan.sampling_draw
        if config is None:
            raw_config = ctx.materials.get("sampling")
            if isinstance(raw_config, Mapping) and callable(raw_config.get("draw")):
                config = IndependentSampling(
                    source=str(raw_config.get("source") or policy.sampling_source),
                    draw=raw_config["draw"],
                )
        if config is None:
            return self._check(
                "sampling",
                "unimplemented",
                "独立抽样执行器未接入（审核方需提供抽样器或来源抽样指纹）",
            )
        s4 = ctx.s4
        if s4 is None:
            return self._check("sampling", "missing", "缺少 S4 抽样复核记录")
        delivered = sorted(_delivered(request), key=lambda item: str(item["unit_id"]))
        need = math.ceil(len(delivered) * policy.s4_sample_rate - 1e-9)
        seed = _sha(
            _dumps(
                {
                    "content_sha256": self.current_content_sha256(request),
                    "sampling_source": config.source,
                    "rate": policy.s4_sample_rate,
                }
            )
        )
        # 87776 / 原 F8：抽样器**任一次**调用异常都直接判 sampling=failed 并阻塞本次放行；
        # 不做自动重试、不沿用先前结果。抽样器恢复后重新运行门禁即可重新抽样。
        try:
            indexes = [int(index) for index in config.draw(seed, len(delivered))]
        except Exception as error:  # 抽取器异常不能被当成“抽样通过”
            return self._sampler_failure("第 1 次调用", error)
        if len(set(indexes)) != len(indexes):
            return self._check("sampling", "failed", "抽样器返回重复下标（抽样不可追溯）")
        inside = sorted({index for index in indexes if 0 <= index < len(delivered)})
        if len(inside) != len(indexes):
            return self._check(
                "sampling",
                "failed",
                f"抽样器返回越界下标（交付 {len(delivered)} 条）：{sorted(set(indexes) - set(inside))[:5]}",
            )
        if len(inside) < need:
            return self._check(
                "sampling",
                "failed",
                f"独立抽样器只抽出 {len(inside)} 条，策略要求至少 {need} 条（{policy.s4_sample_rate:.0%}）",
            )
        expected_ids = [str(delivered[index]["unit_id"]) for index in inside]
        declared = s4.body.get("sampled_unit_ids")
        if not isinstance(declared, list) or not all(isinstance(item, str) for item in declared):
            return self._check("sampling", "missing", "S4 证据没有可核对的抽样记录")
        try:
            again = [int(index) for index in config.draw(seed, len(delivered))]
        except Exception as error:  # 第二次调用异常同样判失败，不中断门禁
            return self._sampler_failure("第 2 次调用", error)
        if again != indexes:
            return self._check(
                "sampling", "failed", "独立抽样器对同一种子给出不同结果（抽样不确定，不可追溯）"
            )
        declared_source = str(s4.body.get("sampling_source") or "")
        if declared_source and declared_source != config.source:
            return self._check(
                "sampling",
                "failed",
                f"抽样来源指纹不符：证据声明 {declared_source!r}，生效抽样器是 {config.source!r}",
            )
        if sorted(declared) != sorted(expected_ids):
            return self._check(
                "sampling",
                "failed",
                f"抽样不是由独立抽样器抽出的结果：期望 {sorted(expected_ids)}，证据给出 {sorted(declared)}",
            )
        return self._check(
            "sampling",
            "passed",
            f"{len(expected_ids)} 条抽样与独立抽样器（{config.source}）复算一致",
        )

    def _layer_s4(self, request: ReleaseRequest, evidence: EvidenceEnvelope) -> dict[str, Any]:
        """核对所审单元内容指纹与有效抽样记录（F5）。"""
        policy = request.policy
        body = evidence.body
        delivered = request.plan.unit_map()
        verdicts = {item["unit_id"]: item for item in evidence.units}
        annotator = str(body.get("annotator", ""))
        if annotator != evidence.signer and annotator not in self._issuers:
            return self._check("s4", "failed", "核实人不在受控来源登记中（身份无权）")
        if policy.s4_require_all:
            missing = [
                uid
                for uid, content in delivered.items()
                if verdicts.get(uid, {}).get("verdict") != "verified"
                or verdicts.get(uid, {}).get("content_sha256") != content
            ]
            if missing:
                return self._check(
                    "s4", "failed", f"以下单元未被人工核实或所审内容与交付不一致：{missing[:5]}"
                )
        raw_sample = body.get("sampled_unit_ids")
        if not isinstance(raw_sample, list) or not all(isinstance(x, str) for x in raw_sample):
            return self._check("s4", "failed", "抽样复算记录缺失或格式不合规")
        sample = list(raw_sample)
        if len(set(sample)) != len(sample):
            return self._check("s4", "failed", "抽样记录存在重复单元")
        outside = sorted(uid for uid in sample if uid not in delivered)
        if outside:
            return self._check("s4", "failed", f"抽样记录包含不属于本批的单元：{outside[:5]}")
        if body.get("sampled") is False and sample:
            return self._check("s4", "failed", "声明未抽样却提交了抽样单元，记录自相矛盾")
        need = math.ceil(len(delivered) * policy.s4_sample_rate - 1e-9)
        if len(sample) < need:
            return self._check(
                "s4",
                "failed",
                f"策略要求 {policy.s4_sample_rate:.0%} 复算（至少 {need} 条），实际 {len(sample)} 条",
            )
        if policy.kappa_gate is not None:
            kappa = body.get("kappa")
            if not isinstance(kappa, (int, float)):
                return self._check("s4", "failed", "策略要求 κ 门，但核实记录没有 κ")
            if float(kappa) < float(policy.kappa_gate):
                return self._check(
                    "s4", "failed", f"κ={float(kappa):.2f} 低于门限 {policy.kappa_gate}"
                )
            return self._check("s4", "passed", f"逐条核实并 {len(sample)} 条复算，κ 达标")
        return self._check("s4", "passed", f"逐条核实且 {len(sample)} 条抽样复算有效（κ 仅观测）")

    def _layer_derived(self, request: ReleaseRequest) -> dict[str, Any]:
        """派生/成对关系必须实际校验，不能空集直接通过（F6）。"""
        plan = request.plan
        delivered = plan.unit_map()
        current = plan.current_units or {}
        if plan.dataset == "QA-D4C":
            missing = [
                uid
                for uid, item in ((u, i) for u, i in _by_uid(plan))
                if not item.get("derived_from")
            ]
            if missing:
                return self._check("derived_pairing", "failed", f"衍生题缺少来源题：{missing[:5]}")
            for uid, item in _by_uid(plan):
                source = str(item.get("derived_from"))
                if not source.startswith("QA-D1-"):
                    return self._check(
                        "derived_pairing",
                        "failed",
                        f"{uid} 的来源题 {source} 不是 QA-D1（D4C 只能由 D1 派生）",
                    )
                if source not in current and source not in delivered:
                    return self._check(
                        "derived_pairing", "failed", f"{uid} 的来源题 {source} 不在当前或本批集合"
                    )
            return self._check(
                "derived_pairing", "passed", f"{len(plan.units)} 个衍生题均带有效来源题"
            )
        if plan.dataset == "QA-D4":
            groups = {str(item.get("pair_group", "")) for _, item in _by_uid(plan)}
            if "" in groups:
                return self._check("derived_pairing", "failed", "QA-D4 单元缺少 pair_group")
            counterparts = dict(getattr(plan, "pair_counterparts", {}) or {})
            missing = [
                str(item["unit_id"])
                for item in plan.units
                if str(item["unit_id"]) not in counterparts
            ]
            if missing:
                return self._check(
                    "derived_pairing",
                    "failed",
                    f"QA-D4 成对交付缺少 D4C 对侧对象：{missing[:5]}",
                )
            for uid, other in counterparts.items():
                if not str(other).startswith("QA-D4C-"):
                    return self._check(
                        "derived_pairing", "failed", f"{uid} 的对侧 {other} 不是 QA-D4C 单元"
                    )
            return self._check(
                "derived_pairing", "passed", f"{len(plan.units)} 个 D4 单元均有 D4C 对侧"
            )
        for uid in plan.retire_unit_ids:
            if uid not in current:
                return self._check("derived_pairing", "failed", f"退役对象不在当前有效集合：{uid}")
        clashes = sorted(
            uid for uid in delivered if uid in current and uid not in plan.retire_unit_ids
        )
        if clashes:
            return self._check(
                "derived_pairing", "failed", f"新增单元与当前有效编号冲突：{clashes[:5]}"
            )
        return self._check("derived_pairing", "passed", "派生与退役集合与当前台账一致")

    def _layer_leak(self, request: ReleaseRequest) -> dict[str, Any]:
        if self.leak_baseline is None:
            return self._check(
                "leak",
                "missing",
                "缺少受控防泄漏比较基准，无法核验哈希零命中",
                "需防泄漏/适配模块维护人提供指纹对象与比较集合",
            )
        overlap = [
            str(item["unit_id"])
            for item in request.plan.units
            if str(item["content_sha256"]) in self.leak_baseline.hashes
        ]
        if overlap:
            return self._check("leak", "failed", f"内容与被测索引命中：{overlap[:5]}")
        return self._check("leak", "passed", f"与基准 {self.leak_baseline.baseline_id} 零命中")

    def _layer_quota(self, request: ReleaseRequest) -> dict[str, Any]:
        plan = request.plan
        count = len(plan.units)
        if count < plan.minimum_units:
            return self._check(
                "quota", "failed", f"本批 {count} 个单元低于最小规模 {plan.minimum_units}"
            )
        if plan.budget is None:
            return self._check(
                "quota", "missing", f"没有生效配额基准，无法核对 {count} 个单元是否超出上限"
            )
        if count > plan.budget + request.prereserved:
            return self._check("quota", "failed", f"本批 {count} 个单元超过可用额度 {plan.budget}")
        return self._check(
            "quota", "passed", f"{count} 个单元在有效配额 {plan.budget} 内（预留不算最终资格）"
        )

    def _layer_license(self, request: ReleaseRequest) -> dict[str, Any]:
        """PUBLIC 走新白名单；其他集走 S1 既有许可核验（F6）。"""
        plan = request.plan
        evidence = self.license_evidence
        if evidence is None:
            return self._check(
                "license", "missing", "缺少 S1 许可证据", "需陈宇提供 S1 报告与语料许可登记"
            )
        problems: list[str] = []
        for item in plan.units:
            uid = str(item["unit_id"])
            source = evidence.sources.get(uid)
            license_id = evidence.licenses.get(uid)
            if source is None or license_id is None:
                problems.append(f"{uid} 缺来源或许可记录")
                continue
            if plan.dataset == "QA-D2":
                if source not in PUBLIC_SOURCES:
                    problems.append(f"{uid} 的来源 {source} 不在现行白名单")
                if license_id not in PUBLIC_LICENSES:
                    problems.append(f"{uid} 的许可 {license_id} 不符合")
            elif license_id.strip().lower() in ("", "unknown", "none", "n/a"):
                problems.append(f"{uid} 的许可未知（S1 既有规则拒绝）")
            if evidence.content_hashes.get(uid) != str(item["content_sha256"]):
                problems.append(f"{uid} 的语料内容指纹与许可登记不符")
        if problems:
            return self._check("license", "failed", "；".join(problems[:5]))
        scope = "新公共语料白名单" if plan.dataset == "QA-D2" else "S1 既有许可核验"
        return self._check("license", "passed", f"{scope}：逐条来源与许可一致")

    def _layer_evidence(
        self,
        request: ReleaseRequest,
        *,
        envelopes: list[EvidenceEnvelope],
        expected_snapshot: str,
    ) -> dict[str, Any]:
        problems: list[str] = []
        for envelope in envelopes:
            try:
                self.verify_evidence(envelope, request, expected_snapshot=expected_snapshot)
            except EvidenceRejected as error:
                problems.append(str(error))
        if problems:
            return self._check("evidence", "failed", "；".join(problems))
        return self._check("evidence", "passed", "S3/S4/S5 证据签名、身份与审核对象一致")

    def _layer_signoff(
        self,
        request: ReleaseRequest,
        evidence: EvidenceEnvelope,
        expected_snapshot: str,
        *,
        roles: tuple[str, ...],
    ) -> dict[str, Any]:
        try:
            self.verify_evidence(evidence, request, expected_snapshot=expected_snapshot)
        except EvidenceRejected as error:
            return self._check("signoff", "failed", str(error))
        signer = str(evidence.body.get("signer_role") or evidence.signer)
        if signer not in roles:
            return self._check("signoff", "failed", f"签核角色 {signer} 不在生效授权名单中")
        if evidence.body.get("approved") is not True:
            return self._check("signoff", "failed", "验收证据未给出批准结论")
        return self._check("signoff", "passed", f"签核角色 {signer} 批准本批")

    # ------------------------------------------------------------ 执行器映射
    def _execute(
        self,
        name: str,
        request: ReleaseRequest,
        ctx: _CheckContext,
        package: DeliveryPackage | None,
        *,
        owned: bool = False,
    ) -> dict[str, Any]:
        """必检项 → 实际执行器；没有执行器返回 unimplemented（F6）。"""
        target = request.policy.not_applicable.get(name)
        if target is not None:
            if not target.strip():
                return self._check(name, "unimplemented", f"{name} 声明不适用但缺少策略依据")
            return self._check(name, "not_applicable", f"{name}：{target}", target)
        if name in ("schema", "unit_id_uniqueness", "four_jsonl_links"):
            return self._layer_schema(request)
        if name == "s3":
            if ctx.s3 is None:
                return self._check("s3", "missing", "缺少 S3 自动验证证据")
            return self._layer_s3(request, ctx.s3)
        if name == "s4":
            if ctx.s4 is None:
                return self._check("s4", "missing", "缺少 S4 人工核实记录")
            return self._layer_s4(request, ctx.s4)
        if name == "pairing":
            return self._layer_pairing(request)
        if name == "derived_pairing":
            return self._layer_derived(request)
        if name == "leak":
            return self._layer_leak(request)
        if name == "leakage":
            return self._layer_leak(request)
        if name == "quota":
            return self._layer_quota(request)
        if name in ("source_license", "process_evidence"):
            if name == "process_evidence" and ctx.s3 is not None and ctx.s4 is not None:
                return self._layer_process(request, ctx)
            if name == "process_evidence":
                return self._check(name, "missing", "缺少 S3/S4 过程证据")
            return self._layer_license(request)
        if name == "delivery":
            return self._layer_delivery(request, package, owned=owned)
        if name == "anti_cheat":
            return self._layer_anti_cheat(request, ctx)
        if name == "sampling":
            return self._layer_sampling(request, ctx)
        return self._check(name, "unimplemented", f"未知必检项 {name} 没有执行器，默认阻塞")

    def _layer_pairing(self, request: ReleaseRequest) -> dict[str, Any]:
        """规模/净变化检查（配额层的补充）。"""
        plan = request.plan
        count = len(plan.units)
        if plan.budget is None:
            return self._check("pairing", "missing", "没有生效配额基准，无法核对净规模")
        net = count + len(plan.current_units or {}) - len(plan.retire_unit_ids)
        if plan.change_kind == "equivalent_replacement" and count != len(plan.retire_unit_ids):
            return self._check("pairing", "failed", "等量替换的新增与退役数量不一致")
        if net > plan.budget + request.prereserved:
            return self._check("pairing", "failed", f"净规模 {net} 超过可用额度 {plan.budget}")
        return self._check("pairing", "passed", f"净规模 {net} 在额度内，变更数量一致")

    def _layer_process(self, request: ReleaseRequest, ctx: _CheckContext) -> dict[str, Any]:
        if ctx.s3 is None or ctx.s4 is None:
            return self._check("process_evidence", "missing", "缺少 S3/S4 过程证据")
        if ctx.s3.evidence_id == ctx.s4.evidence_id:
            return self._check("process_evidence", "failed", "S3 与 S4 使用了同一份证据")
        return self._check("process_evidence", "passed", "S3/S4 证据来自各自受控来源")

    def _layer_delivery(
        self, request: ReleaseRequest, package: DeliveryPackage | None, *, owned: bool = False
    ) -> dict[str, Any]:
        """交付检查（S2）：核对**实际六文件**，不是题号集合。

        任何一项不满足都阻塞：文件集合与 manifest；每份 JSONL 的固定列；
        每个审核单元的题目/金标准/元数据/溯源与审核计划逐字段一致；
        validation_report.json 的批次与 S3/S4/S5 结论；以及计划的内容指纹本身就要对应
        审核过的六文件正文（改正文后不重审，就不能沿用原结论）。
        """
        if request.plan.delivery_dir is None:
            return self._check(
                "delivery", "missing", "没有提供交付目录（delivery_dir），无法核对六文件"
            )
        if package is None:
            return self._check(
                "delivery", "failed", "交付目录没有通过读取核验（缺文件、多余文件或内容与登记不符）"
            )
        units = [item for item in request.plan.units if item.get("in_delivery", True)]
        expected = [str(item["unit_id"]) for item in units]
        manifest = package.manifest
        if str(manifest.get("batch_id")) != request.batch_id:
            return self._check("delivery", "failed", "manifest.json 的批次与本次请求不一致")
        if (
            str(manifest.get("dataset")) != request.plan.dataset
            or str(manifest.get("version")) != request.plan.version
        ):
            return self._check("delivery", "failed", "manifest.json 的数据集/版本与本次请求不一致")
        audited = manifest.get("audited_rows")
        if not isinstance(audited, dict):
            return self._check("delivery", "failed", "manifest.json 缺少逐行审核指纹清单")
        for name in DELIVERY_JSONL:
            ids = package.unit_ids(name)
            if sorted(ids) != sorted(expected):
                missing_ids = sorted(set(expected) - set(ids))
                extra = sorted(set(ids) - set(expected))
                return self._check(
                    "delivery",
                    "failed",
                    f"{name} 与审核范围不一致：缺 {missing_ids[:5]} 多 {extra[:5]}",
                )
            rows = package.tables[name]
            if list(audited.get(name) or []) != [_sha(_dumps(row)) for row in rows]:
                return self._check(
                    "delivery", "failed", f"{name} 的逐行内容与 manifest.json 登记的审核指纹不一致"
                )
            mismatches: list[str] = []
            for item in units:
                uid = str(item["unit_id"])
                row = package.by_unit(name)[uid]
                if _dumps(delivery_table_row(name, item)) != _dumps(row) or row.get(
                    "content_sha256"
                ) != str(item.get("content_sha256")):
                    mismatches.append(uid)
            if mismatches:
                return self._check(
                    "delivery",
                    "failed",
                    f"{name} 的实际内容与审核结论对应的内容不一致：{sorted(mismatches)[:5]}",
                )
        drifted = [
            str(item["unit_id"])
            for item in units
            if semantic_sha256(item) != str(item.get("content_sha256"))
        ]
        if drifted:
            return self._check(
                "delivery",
                "failed",
                f"内容指纹与六文件正文不对应（正文改动后未重新审核）：{drifted[:5]}",
            )
        report = package.validation_report
        if str(report.get("batch_id")) != request.batch_id:
            return self._check("delivery", "failed", "validation_report.json 的批次与本次请求不一致")
        if owned and report.get("reviewed") is not True:
            return self._check(
                "delivery",
                "failed",
                "validation_report.json 不是门禁生成的结论（占位报告不能代表 S3/S4/S5）",
            )
        if owned:
            for stage in ("s3", "s4", "s5"):
                status = str((report.get(stage) or {}).get("status"))
                if status != "passed":
                    return self._check(
                        "delivery",
                        "failed",
                        f"validation_report.json 的 {stage} 结论不是 passed（{status}）",
                    )
        return self._check(
            "delivery",
            "passed",
            f"六文件齐全且逐字段对账一致：{len(expected)} 个单元的题目/金标准/元数据/溯源",
        )

    # ------------------------------------------------------------ 主流程
    def _is_owned_delivery(self, request: ReleaseRequest, package: DeliveryPackage) -> bool:
        """门禁生成的报告（reviewed=true）才按门禁结论核对；外部报告只做逐行对账。"""
        del request
        return package.validation_report.get("reviewed") is True

    def _load_package(self, request: ReleaseRequest) -> DeliveryPackage | None:
        """只读一次实际交付工件；缺失或格式问题如实返回 None 并由交付层报告原因。"""
        if request.plan.delivery_dir is None:
            return None
        directory = Path(request.plan.delivery_dir)
        if not directory.is_dir():
            return None
        try:
            return read_delivery_package(directory)
        except (EvidenceUnavailable, EvidenceConflict, GateError):
            return None

    def _run_once(
        self, request: ReleaseRequest, source: EvidenceSource, *, inherit: bool = False
    ) -> tuple[dict[str, Any], list[EvidenceEnvelope]]:
        """执行一次完整评估（不缓存、不落库）：只读重验与首次评估共用这一套检查。

        ``inherit=True``（重验）：策略必检项、独立抽样器、防作弊材料沿用本门禁的审核方配置；
        证据、六文件与材料内容仍从来源重新读取。
        """
        expected_snapshot = self.current_content_sha256(request)
        _, roles, source_kind = self._trust_for(request)
        materials: dict[str, str] = {}
        envelopes: list[EvidenceEnvelope] = []
        ctx = _CheckContext()
        for stage in ("s3", "s4", "s5"):
            envelope = self._collect(source, request.batch_id, stage, materials)
            setattr(ctx, stage, envelope)
            if envelope is not None:
                envelopes.append(envelope)
        # 只有“门禁自己写出的交付目录（或未指定目录）”才要求 validation_report 是门禁结论；
        # 外部交付目录保留原始报告，门禁结论体现在逐行对账与其它层。
        package = self._load_package(request)
        owned = package is not None and self._is_owned_delivery(request, package)
        checks: list[dict[str, Any]] = [self._layer_policy_state(request, source_kind)]
        checks.append(self._layer_schema(request))
        if inherit and not request.policy.checks:
            request = replace(
                request, policy=replace(request.policy, checks=KNOWN_CHECKS)
            )
            if request.plan.sampling_draw is None and self.sampling is not None:
                request = replace(
                    request,
                    plan=replace_plan(request.plan, sampling_draw=self.sampling),
                )
        executed: dict[str, dict[str, Any]] = {}
        for name in request.policy.checks:
            executed[name] = self._execute(name, request, ctx, package, owned=owned)
        for name, result in executed.items():
            if name in ("schema",):
                continue  # 三个 Schema 子项共用同一份结果，已单独加入
            checks.append({**result, "layer": name})
        if "s3" not in executed:
            checks.append(
                self._execute("s3", request, ctx, package, owned=owned)
                if ctx.s3 is not None
                else self._check("s3", "missing", "策略未声明 S3，但放行需要自动验证证据")
            )
            executed["s3"] = checks[-1]
        if "s4" not in executed:
            checks.append(
                self._execute("s4", request, ctx, package, owned=owned)
                if ctx.s4 is not None
                else self._check("s4", "missing", "策略未声明 S4，但放行需要人工核实证据")
            )
            executed["s4"] = checks[-1]
        if "delivery" not in executed:
            checks.append(self._layer_delivery(request, package, owned=owned))
            executed["delivery"] = checks[-1]
        checks.append(
            self._layer_evidence(request, envelopes=envelopes, expected_snapshot=expected_snapshot)
            if len(envelopes) >= 2
            else self._check("evidence", "missing", "缺少 S3/S4 证据，无法完成证据核验")
        )
        if ctx.s5 is None:
            checks.append(self._check("signoff", "missing", "缺少 S5 验收/签核证据"))
        else:
            checks.append(self._layer_signoff(request, ctx.s5, expected_snapshot, roles=roles))
        for name in self._declared_unimplemented(request):
            if name in executed:
                continue
            checks.append(self._check("policy", "unimplemented", f"策略声明未实现：{name}"))
            executed[name] = checks[-1]
        for name in _default_unimplemented(request.policy):
            if name in executed or any(item["layer"] == name for item in checks):
                continue
            checks.append(self._check("policy", "unimplemented", f"阶段A默认未实现：{name}"))
            executed[name] = checks[-1]
        reasons = [
            f"{item['layer']}：{item['detail']}"
            for item in checks
            if item["status"] in ("failed", "missing", "unimplemented")
        ]
        complete = not reasons
        # 六文件交付检查总是必检：即使策略未声明，也不能让不放行判定缺少交付对账
        if not any(item["layer"] == "delivery" for item in checks):
            reasons.append("delivery：六文件交付检查缺失，不能放行")
            complete = False
        if source_kind != "production":
            reasons.append("生产信任配置缺失或与策略不符，正式入口保持关闭")
        authorized = complete and source_kind == "production"
        receipt = {
            "state": "draft",
            # 范围指纹只覆盖放行身份字段（结算参数与 reviewed_rows 另行登记、不参与）
            "scope_sha256": scope_sha256({**scope_of(request), "delivery_dir": request.plan.delivery_dir}),
            "dataset": request.plan.dataset,
            "version": request.plan.version,
            "strategy": request.policy.strategy,
            "stage": "release" if authorized else "blocked",
        }
        report = {
            "batch_id": request.batch_id,
            "stage": receipt["stage"],
            "release_authorized": authorized,
            "reasons": reasons,
            "checks": checks,
            "materials": materials,
        }
        return report, envelopes

    def run(self, request: ReleaseRequest, source: EvidenceSource) -> GateReport:
        """执行一次门禁：不写台账；同批同内容重跑返回既有回执（已提交/已冻结身份）。"""
        row = self.receipt_for_request(request)
        if row is not None:
            report = GateReport(**json.loads(str(row["report"])))
            self._event(str(row["receipt_id"]), "gate_replayed", {"stage": report.stage})
            return report
        if request.plan.delivery_dir and self._restore_submitted_delivery(request):
            row = self.receipt_for_request(request)
            assert row is not None
            report = GateReport(**json.loads(str(row["report"])))
            self._event(str(row["receipt_id"]), "gate_replayed", {"stage": report.stage})
            return report
        self._db.execute(
            "UPDATE receipts SET state = 'superseded', updated_at = ?"
            " WHERE request_sha256 = ? AND state != 'submitted'",
            (self._clock(), request_sha256(request)),
        )
        report_dict, envelopes = self._run_once(request, source)
        package = self._load_package(request)
        reviewed_rows = {}
        if package is not None:
            for name, rows in package.tables.items():
                reviewed_rows[name] = [dict(row) for row in rows]
        scope = {
            **scope_of(request),
            "delivery_dir": request.plan.delivery_dir,
            # 结算参数：只用于签核后离线重算，不参与范围指纹
            "budget": request.plan.budget,
            "prereserved": request.prereserved,
            "minimum_units": request.plan.minimum_units,
            # 完整策略快照：status / 阈值 / 未实现清单 / 不适用依据都不能在重验时丢
            "policy": request.policy.to_dict(),
        }
        # 审核时的六文件实际行单独登记（不在范围指纹里），供签核后离线重算正文
        # （reviewed_rows 已在下文写入 receipts.reviewed_rows 列）
        receipt_id = f"S5-{request.batch_id}-{uuid4().hex[:12]}"
        now = _utc_seconds(datetime.now(timezone.utc))
        receipt = {
            "receipt_id": receipt_id,
            "batch_id": request.batch_id,
            "state": "draft",
            "scope_sha256": scope_sha256(scope),
            "dataset": request.plan.dataset,
            "version": request.plan.version,
            "strategy": request.policy.strategy,
            "stage": str(report_dict["stage"]),
            "created_at": now,
        }
        report = GateReport(
            batch_id=request.batch_id,
            stage=receipt["stage"],
            release_authorized=bool(report_dict["release_authorized"]),
            reasons=list(report_dict["reasons"]),
            checks=list(report_dict["checks"]),
            receipt=receipt,
            materials=dict(report_dict["materials"]),
        )
        evidence_sha = evidence_set_sha256(envelopes)
        self._db.execute(
            "INSERT INTO receipts(receipt_id, batch_id, request_sha256, scope, record_scope,"
            " scope_sha256, state,"
            " dataset, version, strategy, review, report, evidence_sha256, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, NULL, ?, ?, ?, ?)",
            (
                receipt_id,
                request.batch_id,
                request_sha256(request),
                _dumps(scope),
                _dumps(ledger_scope_of(request)),
                scope_sha256({**scope_of(request), "delivery_dir": request.plan.delivery_dir}),
                request.plan.dataset,
                request.plan.version,
                request.policy.strategy,
                _dumps(report.to_dict()),
                evidence_sha,
                now,
                now,
            ),
        )
        self._db.execute(
            "UPDATE receipts SET reviewed_rows = ? WHERE receipt_id = ?",
            (_dumps(reviewed_rows), receipt_id),
        )
        self._event(
            receipt_id,
            "gate_run",
            {
                "stage": report.stage,
                "reasons": report.reasons,
                "input_snapshot_sha256": self.current_content_sha256(request),
            },
        )
        return report

    def _collect(
        self, source: EvidenceSource, batch_id: str, stage: str, materials: dict[str, str]
    ) -> EvidenceEnvelope | None:
        try:
            envelope = source.fetch(batch_id, stage)
        except EvidenceUnavailable as error:
            materials[stage] = f"missing: {error}"
            return None
        materials[stage] = f"{envelope.evidence_id} ({envelope.kind}, {envelope.signer})"
        return envelope

    def _collect_material(
        self, source: EvidenceSource, batch_id: str, kind: str, materials: dict[str, str]
    ) -> object | None:
        """独立来源材料（非审核证据）：由适配器以 ``fetch_material`` 提供，可缺失。"""
        fetch = getattr(source, "fetch_material", None)
        if not callable(fetch):
            return None
        try:
            value = fetch(batch_id, kind)
        except (EvidenceUnavailable, OSError, ValueError, KeyError):
            materials[kind] = "missing"
            return None
        materials[kind] = f"{kind} 已提供"
        return value  # type: ignore[no-any-return]

    def current_content_sha256(self, request: ReleaseRequest) -> str:
        """审核内容指纹：六文件正文语义 + 审核单元内容指纹（S2）。"""
        return _sha(
            _dumps(
                {
                    "units": scope_of(request)["units"],
                    "rows": [semantic_canonical(item) for item in _delivered(request)],
                }
            )
        )

    # ------------------------------------------------------------ 签核
    def _signature_state(self, row: dict[str, Any]) -> str | None:
        """回执登记的指纹链状态：formal（正式签核）/ rehearsal（演练）/ run（首次评估）/ None。

        状态来自**核对过的回执状态**与信任来源，并用登记值复算指纹；不读 note 文本。
        """
        state = str(row["state"])
        stored = row["review"]
        if stored is None:
            return "run" if row["input_fingerprint_sha256"] else None
        registered = str(row["input_fingerprint_sha256"] or "")
        if not registered:
            return "run"
        if state == "rehearsed":
            return "rehearsal"
        if state in ("signed", "awaiting_release", "pending_signoff", "submitting", "submitted"):
            return "formal"
        return "run"

    def _replay_fingerprint(self, row: dict[str, Any]) -> str:
        """按回执登记的状态与信任来源复算登记指纹（不信任任何自报字段）。"""
        state = self._signature_state(row)
        review = dict(json.loads(str(row["review"] or "{}")))
        evidence = str(row["evidence_sha256"] or "")
        if state == "run":
            try:
                content = self.current_content_sha256(self._delivery_request(row))
            except (EvidenceRejected, GateError):
                content = ""
            return fingerprint_of(content, evidence, review, state="run")
        if state is None:
            return ""
        if state == "rehearsal":
            return _rebuilt_fingerprint(
                str(row["receipt_id"]), evidence, review, trust="validation", signer=str(
                    row["signature_signer"] or ""
                ), state="rehearsal"
            )
        return _rebuilt_fingerprint(
            str(row["receipt_id"]),
            evidence,
            review,
            trust="production",
            signer=str(row["signature_signer"] or ""),
            state="formal",
        )

    def _signed_fingerprint(
        self,
        row: dict[str, Any],
        review: dict[str, Any],
        *,
        trust: str,
        signer: str,
    ) -> str:
        """正式/演练签核登记：先把签核人落库（签名的一部分），再按核对后的状态生成指纹。"""
        self._db.execute(
            "UPDATE receipts SET signature_signer = ? WHERE receipt_id = ?",
            (signer, str(row["receipt_id"])),
        )
        return _rebuilt_fingerprint(
            str(row["receipt_id"]),
            str(row["evidence_sha256"] or ""),
            review,
            trust=trust,
            signer=signer,
            state="formal" if trust == "production" else "rehearsal",
        )

    def _review_for_fingerprint(self, receipt_id: str, signer: str) -> dict[str, Any]:
        """签核当时写进回执的审核证据；重验与提交都用同一份，保证指纹可复算。"""
        row = self.receipt(receipt_id)
        assert row is not None
        return {
            "strategy": str(row["strategy"]),
            "verified": True,
            "reference": f"{receipt_id}:{row['scope_sha256']}",
            # 台账要求真实时间格式；签核时写一次，之后重验/提交都直接用回执里的这一条，
            # 不再重新生成，保证输入指纹可复算。
            "verified_at": _utc_seconds(datetime.now(timezone.utc)),
            "note": f"S5 门禁通过并签核（{signer}）",
            # 正式写入只接受“经正式签核”的回执证据：旧构造路径没有这个状态标记
            "receipt_state": "signed",
        }

    @staticmethod
    def _delivery_dir(row: dict[str, Any]) -> str | None:
        """回执登记的交付目录（首次运行落库；重验/提交沿用同一目录）。"""
        scope = dict(json.loads(str(row["scope"])))
        return str(scope["delivery_dir"]) if scope.get("delivery_dir") else None

    def _ledger_scope(self, row: dict[str, Any]) -> dict[str, Any]:
        """台账范围：从**首次评估登记**的台账范围取（独立重建可能丢失策略/版本）。"""
        registered = row.get("record_scope")
        if registered:
            return dict(json.loads(str(registered)))
        scope = self._scope(row)
        return {
            "batch_id": scope["batch_id"],
            "dataset": scope["dataset"],
            "version": scope["version"],
            "change_kind": scope["change_kind"],
            "retire_unit_ids": sorted(scope["retire_unit_ids"]),
            "units": sorted(scope["units"], key=lambda item: item["unit_id"]),
            "strategy": scope["strategy"],
            "strategy_version": scope["strategy_version"],
        }

    def _record_scope_sha256(self, row: dict[str, Any]) -> str:
        """回执登记的**台账范围**指纹：只含台账可重建的字段（单元编号/内容/变更/策略）。"""
        stored = row.get("record_scope")
        if stored:
            return scope_sha256(json.loads(str(stored)))
        return scope_sha256(
            {
                key: scope[key]
                for key in ("batch_id", "dataset", "version", "change_kind", "retire_unit_ids", "units", "strategy", "strategy_version")
                for scope in [self._scope(row)]
            }
        )

    def _snapshot_changed(self, receipt_id: str, request: ReleaseRequest) -> bool:
        """交付目录是否在首次评估后发生了变化（复核需区分“目录被改”和“目录未登记”）。"""
        before = self._run_snapshot(receipt_id)
        return bool(before) and self.current_content_sha256(request) != before

    def _delivery_request(self, row: dict[str, Any]) -> ReleaseRequest:
        """回执范围重建的请求，但换回回执登记的交付目录（scope_of 不带目录）。"""
        return replace(
            request_of_receipt(row),
            plan=replace_plan(request_of_receipt(row).plan, delivery_dir=self._delivery_dir(row)),
        )

    def _run_snapshot(self, receipt_id: str) -> str:
        """首次评估（run）登记的输入快照；重验必须用它，而不是重新推算的值。"""
        row = self.receipt(receipt_id) or {}
        digests = [
            str(json.loads(str(item["detail"])).get("input_snapshot_sha256", ""))
            for item in self.events(receipt_id)
            if item.get("event") == "gate_run"
        ]
        if digests and digests[-1]:
            return digests[-1]
        report = json.loads(str(row.get("report") or "{}"))
        return str(report.get("input_snapshot_sha256") or "")

    def _fingerprint_now(
        self,
        receipt_id: str,
        request: ReleaseRequest,
        source: EvidenceSource,
        review: dict[str, Any],
    ) -> str:
        """按**当前来源**重验：重新取证据 → 验签与绑定 → 重跑检查 → 实际六文件对账。

        说明：
        - 重建请求来自回执登记（含六文件实际行的内联审核正文），可重复计算；
        - 证据集合必须与登记一致；检查必须无失败/缺失/未实现项；
        - 若该回执已正式签核，再要求按当前交付目录复算的指纹与登记一致——
          “审核后改目录”会被拒绝；核对“审核后改证据/交付”在签核与入账共用同一个条件。
        """
        del request
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        base = request_of_receipt(row)
        # 材料由**审核方配置**继承：重验跑的是与审核时同一套策略、同一套独立材料，
        # 不从被验对象自带的材料里取信；证据与六文件仍按当前来源重新读取。
        report, envelopes = self._run_once(base, source, inherit=True)
        digest = evidence_set_sha256(envelopes)
        registered_evidence = str(row["evidence_sha256"] or "")
        if envelopes and digest != registered_evidence:
            raise EvidenceRejected(
                "当前审核证据与回执登记的审核证据不一致（证据被更换或改动），必须重新评估"
            )
        blocking = [
            f"{item['layer']}={item['status']}"
            for item in report["checks"]
            if item["status"] in ("failed", "missing", "unimplemented")
        ]
        if blocking:
            raise EvidenceRejected(
                "按当前来源重验未通过（审核后材料或交付内容已变化）：" + "；".join(blocking)
            )
        state = self._signature_state(row)
        if state in ("formal", "rehearsal") and not _fingerprint_matches(
            self._replay_fingerprint(row), row
        ):
            raise EvidenceRejected("回执登记的指纹与其状态、证据、审核证据不符（回执被改动）")
        return evidence_set_sha256(envelopes)

    def _current_input_fingerprint(
        self, receipt_id: str, source: EvidenceSource
    ) -> tuple[str, dict[str, Any], list[EvidenceEnvelope]]:
        """按当前来源计算“审核内容 + 证据集合”的指纹，并返回当前门禁结果。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        base = request_of_receipt(row)
        report, envelopes = self._run_once(base, source)
        return (
            fingerprint_of(
                self.current_content_sha256(base), evidence_set_sha256(envelopes), {}, state="run"
            ),
            report,
            envelopes,
        )

    def verify_current_evidence(
        self,
        receipt_id: str,
        request: ReleaseRequest,
        source: EvidenceSource,
        review: dict[str, Any] | None = None,
    ) -> str:
        """只读重验：按当前来源核对证据集合与六文件，并与回执登记一致（R1 / S1）。"""
        del review
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if self._signature_state(row) is None:
            raise GateError("回执尚未签核，没有可复算的审核证据")
        self._recheck_evidence(receipt_id, request, source)
        self._event(receipt_id, "evidence_rechecked", {})
        return str(row["input_fingerprint_sha256"] or "")

    def _recheck_evidence(
        self, receipt_id: str, request: ReleaseRequest, source: EvidenceSource
    ) -> None:
        """一次只读重验一个操作快照：扫描型来源只读一遍（外层操作进行中则复用它的）。"""
        outer = self._live_operation
        with operation_scope(source, outer) as scope:
            try:
                if outer is None:
                    self._live_operation = scope
                    self._live_snapshot = scope.snapshot
                row = self.receipt(receipt_id) or {}
                self._fingerprint_now(
                    receipt_id,
                    request,
                    scope.snapshot,
                    dict(json.loads(str(row["review"] or "{}"))),
                )
                self._require_live_inputs(row, scope.snapshot)
            finally:
                if outer is None:
                    self._live_operation = None
                    self._live_snapshot = None

    def _require_live_inputs(self, row: dict[str, Any], source: EvidenceSource) -> None:
        """签核的输入内容（审核内容 + 证据集合）必须与当前来源重算的一致，否则拒绝。"""
        receipt_id = str(row["receipt_id"])
        registered_evidence = str(row["evidence_sha256"] or "")
        base = request_of_receipt(row)
        _, envelopes = self._run_once(base, source)
        digest = evidence_set_sha256(envelopes)
        state = self._signature_state(row)
        stored = dict(json.loads(str(row["review"] or "{}")))
        if not envelopes:
            # 同一来源已被本次重验读走：比对“空集合”摘要与登记值；不一致说明来源不可信
            if registered_evidence != digest:
                raise EvidenceRejected("当前审核证据不可用且与回执登记不一致")
        elif state in ("formal", "rehearsal"):
            expected = _rebuilt_fingerprint(
                receipt_id,
                digest,
                stored,
                trust="production" if state == "formal" else "validation",
                signer=str(row["signature_signer"] or ""),
                state="formal" if state == "formal" else "rehearsal",
            )
            if not _fingerprint_matches(expected, row):
                raise EvidenceRejected(
                    "当前证据或交付内容与签核登记的输入不一致（审核后被改动），必须重新评估"
                )
        elif digest != str(row["evidence_sha256"] or ""):
            raise EvidenceRejected("当前审核证据与回执登记不一致")

    def sign(
        self,
        receipt_id: str,
        *,
        signer: str,
        source: EvidenceSource | None = None,
        request: ReleaseRequest | None = None,
    ) -> dict[str, Any]:
        """正式签核（U3）：只看**按当前来源重跑**的完整门禁结果。

        必须同时满足：有证据来源；按来源重验通过；当前信任为 ``production`` 且策略已
        在生效登记中；当前信任配置的签核角色包含 ``signer``；当前结果
        ``release_authorized=true``。只有 ``ValidationTrust`` 时，回执保持 blocked、
        ``release_authorized=false``，正式签核明确拒绝（演练请走 ``sign_for_rehearsal``，
        得到 ``verified=false`` 且不能入正式台账）。
        """
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if source is None:
            raise GateError("签核必须提供证据来源：签核前要按当前来源重验审核材料（S1）")
        self.evidence_source = self.evidence_source or source
        base = request_of_receipt(row)
        trust = self._trust_for(base)
        _, roles, source_kind = trust
        rehearsal_note = ""
        if source_kind != "production":
            if source_kind == "validation":
                rehearsal_note = "当前只有隔离测试信任（ValidationTrust），只能演练签核"
            else:
                rehearsal_note = "没有可用的生效信任配置（生产信任缺失或与策略不符）"
        review = self._review_for_fingerprint(receipt_id, signer)
        self.evidence_source = self.evidence_source or source
        self.signer_source = source
        try:
            self._fingerprint_now(receipt_id, base, source, review)
            self._require_live_inputs(row, source)
        except EvidenceRejected as error:
            raise EvidenceRejected(f"正式签核被拒绝：{error}") from error
        if source_kind != "production" or signer not in roles:
            raise GateError(
                f"正式签核被拒绝：{rehearsal_note or f'签核角色 {signer} 不在生效授权名单中'}；"
                "演练请使用 sign_for_rehearsal（verified=false，不入正式台账）"
            )
        current, _ = self._run_once(base, source)
        if not current["release_authorized"]:
            raise GateError(
                "正式签核被拒绝：按当前来源重跑的完整门禁结果未放行"
                "（生产信任/策略/检查任一不满足）；演练请使用 sign_for_rehearsal"
            )
        fingerprint = self._signed_fingerprint(row, review, trust="production", signer=signer)
        report = json.loads(str(row["report"]))
        report["stage"] = "awaiting_release"
        report["checks"] = current["checks"]
        self._db.execute(
            "UPDATE receipts SET state = 'signed', review = ?, report = ?, input_fingerprint_sha256 = ?,"
            " record_scope = ?, updated_at = ? WHERE receipt_id = ?",
            (
                _dumps(review),
                _dumps(report),
                fingerprint,
                _dumps(self._ledger_scope(row)),
                self._clock(),
                receipt_id,
            ),
        )
        self._event(receipt_id, "signed", {"signer": signer, "fingerprint": fingerprint})
        return review

    def sign_for_rehearsal(
        self, receipt_id: str, *, signer: str, source: EvidenceSource | None = None
    ) -> dict[str, Any]:
        """演练签核：只记录足以识别已审内容版本的指纹，不写正式台账。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if source is None:
            raise GateError("演练签核也必须提供证据来源：要按当前来源重验审核材料（S1）")
        if self._trust_for(request_of_receipt(row))[2] == "production":
            raise GateError(
                "当前是生效生产信任与策略：演练签核会产出 verified=false、不能入正式台账；"
                "正式签核请使用 sign()"
            )
        if signer not in self.signoff_roles:
            raise GateError(f"签核角色 {signer} 不在生效授权名单中")
        review = {
            "strategy": str(row["strategy"]),
            "verified": False,
            "reference": f"{receipt_id}:{row['scope_sha256']}",
            "verified_at": _utc_seconds(datetime.now(timezone.utc)),
            "note": f"阶段A演练签核（{signer}）：模拟材料，不用于正式台账",
        }
        self._fingerprint_now(receipt_id, request_of_receipt(row), source, review)
        self._require_live_inputs(row, source)
        fingerprint = self._signed_fingerprint(row, review, trust="validation", signer=signer)
        self._db.execute(
            "UPDATE receipts SET state = 'rehearsed', review = ?, input_fingerprint_sha256 = ?,"
            " updated_at = ? WHERE receipt_id = ?",
            (_dumps(review), fingerprint, self._clock(), receipt_id),
        )
        self._event(receipt_id, "rehearsal_signed", {"signer": signer, "fingerprint": fingerprint})
        return review

    @staticmethod
    def _scope(row: dict[str, Any]) -> dict[str, Any]:
        return dict(json.loads(str(row["scope"])))

    def build_review(self, receipt_id: str) -> dict[str, Any]:
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if str(row["state"]) not in (
            "signed",
            "awaiting_release",
            "pending_signoff",
            "submitting",
            "superseded",
            "submitted",
        ):
            raise GateError(f"回执 {receipt_id} 未签核，不能用于台账")
        review = json.loads(str(row["review"]))
        assert isinstance(review, dict)
        return review

    # ------------------------------------------------------------ 暂存 / 提交 / 恢复
    def _staging_root(self) -> Path:
        return self.workdir / "staging"

    def _staged_dir(self, receipt_id: str) -> Path:
        return self._staging_root() / receipt_id

    def bundle_dir(self, receipt_id: str) -> Path:
        return self.workdir / "bundles" / receipt_id

    def _trash_dir(self, receipt_id: str) -> Path:
        return self.workdir / "quarantine" / receipt_id

    def _set_state(self, receipt_id: str, state: str) -> None:
        if state not in RECEIPT_STATES:
            raise GateError(f"未知回执状态：{state}")
        self._db.execute(
            "UPDATE receipts SET state = ?, updated_at = ? WHERE receipt_id = ?",
            (state, self._clock(), receipt_id),
        )

    def _delivery_dir_bytes(self, directory: Path) -> dict[str, str]:
        return {path.name: _file_sha(path) for path in directory.iterdir() if path.is_file()}

    def _write_staged(
        self, receipt_id: str, request: ReleaseRequest, evaluated: DeliveryPackage
    ) -> DeliveryPackage:
        """把**被检查的那份实际工件**原样搬进暂存区，并核对逐字节一致（S2）。"""
        directory = self._staged_dir(receipt_id)
        if directory.exists():
            raise EvidenceConflict(f"暂存目录已存在，不覆盖已有回执包：{directory}")
        source = Path(str(request.plan.delivery_dir))
        before = self._delivery_dir_bytes(source)
        if set(before) != set(DELIVERY_FILES):
            raise EvidenceConflict(f"交付目录文件集合不是六文件：{sorted(before)}")
        directory.mkdir(parents=True)
        for name in DELIVERY_FILES:
            (directory / name).write_bytes((source / name).read_bytes())
        copied = read_delivery_package(directory)
        current = self._delivery_dir_bytes(source)
        if current != before:
            raise EvidenceConflict("暂存期间交付目录被改动；检查过的工件与当前工件不一致")
        if copied.files != evaluated.files:
            raise EvidenceConflict("检查过的实际工件在暂存时发生变化，不能提交")
        return copied

    def stage(self, receipt_id: str, request: ReleaseRequest) -> dict[str, Any]:
        """把已签核回执的实际交付工件写入暂存目录（不对外可见，不涉及台账）。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if str(row["state"]) not in ("signed", "awaiting_release", "pending_signoff", "submitting"):
            raise GateError(f"回执 {receipt_id} 当前状态 {row['state']}，不能暂存")
        if scope_sha256({**scope_of(request), "delivery_dir": self._delivery_dir(row)}) != str(
            row["scope_sha256"]
        ):
            raise EvidenceRejected(f"回执 {receipt_id} 与当前交付计划不一致")
        if not self._staged_dir(receipt_id).is_dir():
            package = self._load_package(request)
            if package is None:
                raise EvidenceUnavailable("交付目录缺失或不可读，无法暂存六文件")
            self._write_staged(receipt_id, request, package)
        self._set_state(receipt_id, "pending_signoff")
        return {"receipt_id": receipt_id, "staged": str(self._staged_dir(receipt_id))}

    def _freeze_staged(self, receipt_id: str, request: ReleaseRequest) -> dict[str, Any]:
        """提交前冻结暂存实物（R5 / S2）：登记文件全集、逐个指纹与审核范围一致性。"""
        directory = self._staged_dir(receipt_id)
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if not directory.is_dir():
            raise GateError(f"回执 {receipt_id} 没有暂存内容")
        files = self._delivery_dir_bytes(directory)
        if set(files) != set(DELIVERY_FILES):
            raise EvidenceConflict(f"暂存文件集合不是六文件：{sorted(files)}")
        package = read_delivery_package(directory)
        expected = [
            str(item["unit_id"]) for item in self._scope(row)["units"]
        ]
        for name in DELIVERY_JSONL:
            if sorted(package.unit_ids(name)) != sorted(expected):
                raise EvidenceConflict(f"暂存 {name} 与审核范围不一致")
        if scope_sha256(
            {**scope_of(request), "delivery_dir": request.plan.delivery_dir}
        ) != str(row["scope_sha256"]):
            raise EvidenceRejected("提交请求与回执审核范围不一致")
        package_sha = _sha(_dumps(files))
        self._db.execute(
            "UPDATE receipts SET files = ?, package_sha256 = ?, updated_at = ? WHERE receipt_id = ?",
            (_dumps(files), package_sha, self._clock(), receipt_id),
        )
        return {"files": files, "package_sha256": package_sha, "directory": str(directory)}

    def publish(self, receipt_id: str, *, ledger: lg.Ledger | None = None) -> str:
        """发布（S2 / S4）：冻结实际工件 → 原子 rename → 写清单 → 标记提交。

        - 必须已有台账**精确**提交事实（同一批次指纹、released、official、范围一致）；
        - 暂存实物必须与冻结基准逐字节一致；任何不符都不发布；
        - rename 之后的每一步都可跨进程恢复（见 ``_finish_publish`` / ``recover``）。
        """
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if row["ledger_batch_sha256"] is None:
            raise EvidenceConflict("台账尚未确认本批提交成功，不能发布正式交付")
        if ledger is not None and not self._ledger_fact(ledger, row):
            raise EvidenceConflict("台账中没有与本回执一致的已放行批次，不能发布正式交付")
        frozen = json.loads(str(row["files"] or "null"))
        if not isinstance(frozen, dict) or set(frozen) != set(DELIVERY_FILES):
            raise EvidenceConflict("回执没有冻结的六文件基准，不能发布")
        target = self.bundle_dir(receipt_id)
        staged = self._staged_dir(receipt_id)
        if target.is_dir():
            try:
                self._verify_delivery(receipt_id, target)
            except (EvidenceConflict, EvidenceUnavailable, GateError) as error:
                # 目标目录存在但不是冻结交付：整体移入隔离区，由冻结基准重建；不采信当前文件
                self._event(
                    receipt_id, "quarantined_incomplete_bundle", {"error": str(error)}
                )
                trash = self._trash_dir(receipt_id) / uuid4().hex[:8]
                trash.parent.mkdir(parents=True, exist_ok=True)
                target.rename(trash)
            else:
                return self._finish_publish(receipt_id, target)
        if staged.is_dir():
            if self._delivery_dir_bytes(staged) != frozen:
                raise EvidenceConflict("暂存工件与冻结基准不一致（可能被调包），不发布")
            self._verify_delivery(receipt_id, staged)
            target.parent.mkdir(parents=True, exist_ok=True)
            # 发布前把冻结副本另存一份（只作重建依据），再移动整个目录
            self._snapshot_frozen(receipt_id, staged, role="frozen")
            staged.rename(target)
        else:
            # 暂存与发布目录都不可用：以回执冻结基准重建（逐字节一致）
            self._rebuild_from_frozen(receipt_id, target, frozen)
        self._event(receipt_id, "bundle_renamed", {"target": str(target)})
        return self._finish_publish(receipt_id, target)

    def _snapshot_frozen(self, receipt_id: str, source: Path, *, role: str = "backup") -> Path:
        """把已验证与回执冻结基准一致的实际文件另存一份（只作重建依据，不作为审核依据）。

        ``role="backup"`` 写到暂存区（暂存目录被移走后仍可恢复）；
        ``role="frozen"`` 写到独立的冻结副本目录（发布目录损坏时按它重建）。
        """
        target = (
            self._staged_dir(receipt_id)
            if role == "backup"
            else self.workdir / "frozen" / receipt_id
        )
        target.mkdir(parents=True, exist_ok=True)
        for name in DELIVERY_FILES:
            (target / name).write_bytes((source / name).read_bytes())
        return target

    def _rebuild_from_frozen(
        self, receipt_id: str, target: Path, frozen: dict[str, str]
    ) -> None:
        """从回执冻结基准重建发布目录：找不到原样副本时明确冲突，不用当前文件顶替。"""
        trash_root = self._trash_dir(receipt_id)
        trash = [trash_root, *sorted(trash_root.iterdir())] if trash_root.is_dir() else []
        sources = [self.workdir / "frozen" / receipt_id, self._staged_dir(receipt_id), *trash]
        target.mkdir(parents=True, exist_ok=True)
        for name, digest in frozen.items():
            for directory in sources:
                candidate = directory / name
                if candidate.is_file() and _file_sha(candidate) == str(digest):
                    (target / name).write_bytes(candidate.read_bytes())
                    break
            else:
                raise EvidenceConflict(f"冻结工件 {name} 找不到原样副本，无法按冻结基准重建发布目录")

    def _finish_publish(self, receipt_id: str, target: Path) -> str:
        """rename 之后：写清单、复验、再标记 submitted（可重复执行）。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if not _package_manifest_path(target).is_file():
            manifest = self._write_package_manifest(receipt_id, target)
            self._event(receipt_id, "bundle_manifest_written", {"package_sha256": manifest["package_sha256"]})
        self._verify_delivery(receipt_id, target)
        if str(row["state"]) != "submitted":
            self._db.execute(
                "UPDATE receipts SET state = 'submitted', updated_at = ? WHERE receipt_id = ?",
                (self._clock(), receipt_id),
            )
            self._event(receipt_id, "published", {"target": str(target)})
        return str(target)

    def _write_package_manifest(self, receipt_id: str, directory: Path) -> dict[str, Any]:
        """为交付目录写外部清单（不含自身，避免自引用）。"""
        files = self._delivery_dir_bytes(directory)
        files.pop("manifest.json", None)
        row = self.receipt(receipt_id) or {}
        stored = row.get("files")
        frozen = dict(json.loads(str(stored))) if stored else files
        manifest = {
            "receipt_id": receipt_id,
            "files": frozen,
            "package_sha256": _sha(_dumps(frozen)),
            "note": "外部清单：回执冻结基准才是准绳；六文件内另有 manifest.json（§7.4）",
        }
        path = _package_manifest_path(directory)
        path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _commit_package_manifest(directory)
        return manifest

    def _verify_delivery(self, receipt_id: str, target: Path) -> None:
        """以回执冻结基准复验一个交付目录：六文件齐全且逐字节一致，并对账内容。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        frozen = json.loads(str(row["files"] or "null"))
        if not isinstance(frozen, dict) or not frozen:
            raise EvidenceConflict("回执没有冻结交付基准，不能认定交付完整")
        if _package_manifest_path(target).is_file():
            external = json.loads(_package_manifest_path(target).read_text(encoding="utf-8"))
            published = external.get("files") if isinstance(external, dict) else None
            if not isinstance(published, dict) or any(
                published.get(name) != digest for name, digest in frozen.items()
            ):
                raise EvidenceConflict("外部发布清单与回执冻结基准不一致（被重写或损坏）")
        current = self._delivery_dir_bytes(target)
        names = sorted(name for name in current if name != "package_manifest.json")
        if names != sorted(frozen):
            raise EvidenceConflict(
                f"交付目录文件集合与冻结基准不一致：{names} vs {sorted(frozen)}"
            )
        for name, digest in frozen.items():
            if current[name] != str(digest):
                raise EvidenceConflict(f"交付文件 {name} 与冻结基准不一致（被替换或损坏）")
        package = read_delivery_package(target, extra_allowed=("package_manifest.json",))
        expected = [str(item["unit_id"]) for item in self._scope(row)["units"]]
        for name in DELIVERY_JSONL:
            if sorted(package.unit_ids(name)) != sorted(expected):
                raise EvidenceConflict(f"{name} 的单元集合与回执审核范围不一致")
        if str(package.validation_report.get("batch_id")) != str(row["batch_id"]):
            raise EvidenceConflict("validation_report.json 的批次与回执不一致")

    # ------------------------------------------------------------ 台账事实
    def _ledger_fact(
        self, ledger: lg.Ledger, row: dict[str, Any]
    ) -> dict[str, Any] | None:
        """跨进程可用的台账**精确**事实（S3）。

        只有同时满足以下条件才构成放行事实：同一批次指纹；状态 released；模式 official；
        数据集/版本/变更类型与本回执一致；逐单元编号与内容指纹一致；
        登记指纹与回执预期指纹相同。
        仅 batch_id 相同、draft/failed、别的内容或别的模式，一律不补发。
        """
        batch_sha = str(row["ledger_batch_sha256"] or "")
        if not batch_sha:
            return None
        fact = ledger.ledger_fact(batch_sha)
        if fact is None:
            return None
        if fact["batch_id"] != str(row["batch_id"]):
            return None
        if fact["state"] != "released" or fact["mode"] != "official":
            return None
        expected_scope = self._ledger_scope(row)
        actual_scope = ledger_scope_of_record_from_fact(fact, expected_scope)
        for key in ("dataset", "version", "change_kind", "units", "batch_id"):
            want, got = expected_scope.get(key), actual_scope.get(key)
            if key == "units":
                want = sorted(want or [], key=lambda item: item["unit_id"])
                got = sorted(got or [], key=lambda item: item["unit_id"])
            elif key != "change_kind":
                want = "" if want is None else str(want)
                got = "" if got is None else str(got)
            if want != got:
                return None
        return fact

    def _expected_batch_sha256(self, record: lg.BatchRecord, review: dict[str, Any]) -> str:
        """与台账入账完全相同的批次指纹（复用 Ledger.expected_batch_sha256）。"""
        normalized = {
            "strategy": str(review.get("strategy", "")),
            "verified": True,
            "reference": str(review.get("reference", "")),
            "verified_at": str(review.get("verified_at", "")),
            "note": str(review.get("note") or ""),
        }
        return lg.compute_batch_sha256(replace(record, review=normalized))

    def _restore_submitted_delivery(self, request: ReleaseRequest) -> bool:
        """已提交且本地交付目录丢失/不符时，把**已冻结**的工件放回交付目录（S2）。

        只在“同一请求身份 + 回执已提交 + 目标目录不符冻结基准”时执行；
        绝不采信目录当前内容，也不改变台账事实。
        """
        row = self._db.execute(
            "SELECT * FROM receipts WHERE request_sha256 = ? AND state = 'submitted'"
            " ORDER BY created_at DESC LIMIT 1",
            (request_sha256(request),),
        ).fetchone()
        if row is None:
            return False
        stored = dict(row)
        frozen = json.loads(str(stored["files"] or "null"))
        if not isinstance(frozen, dict) or set(frozen) != set(DELIVERY_FILES):
            return False
        directory = Path(str(request.plan.delivery_dir))
        current: dict[str, str] = {}
        if directory.is_dir():
            current = {path.name: _file_sha(path) for path in directory.iterdir() if path.is_file()}
        if current == frozen:
            return False
        self._write_frozen_delivery(directory, frozen, stored)
        restored: dict[str, str] = {}
        if directory.is_dir():
            restored = {path.name: _file_sha(path) for path in directory.iterdir() if path.is_file()}
        if restored != frozen:
            raise EvidenceConflict("已冻结的交付工件无法原样恢复（与冻结基准不一致）")
        self._event(str(stored["receipt_id"]), "delivery_restored_from_frozen", {"path": str(directory)})
        return True

    def _write_frozen_delivery(
        self, directory: Path, frozen: dict[str, str], row: dict[str, Any]
    ) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        source = self.bundle_dir(str(row["receipt_id"]))
        for name, digest in frozen.items():
            if (source / name).is_file() and _file_sha(source / name) == str(digest):
                (directory / name).write_bytes((source / name).read_bytes())
                continue
            staged = self._staged_dir(str(row["receipt_id"])) / name
            if staged.is_file() and _file_sha(staged) == str(digest):
                (directory / name).write_bytes(staged.read_bytes())
                continue
            raise EvidenceConflict(f"冻结工件 {name} 在发布目录与暂存区都找不到原样副本")

    def commit(
        self,
        receipt_id: str,
        request: ReleaseRequest,
        ledger: lg.Ledger,
        record: lg.BatchRecord,
        *,
        quotas: dict[str, int] | None,
        mode: str,
        source: EvidenceSource | None = None,
        verifier: lg.ReviewVerifier | None = None,
    ) -> dict[str, Any]:
        """正式提交：重新核对 → 冻结实际工件 → 写台账 → 发布；任一步可跨进程恢复。

        证据来源可以显式传入 ``source``，也可以来自注入台账的审核方验证器
        ``verifier``（两种入口用**同一个**重验核心：对象绑定 + 当前证据重验）。
        """
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        if source is None and verifier is not None:
            # 审核方来源：验证器提供 source_for 则用它；否则用注入台账的同一个验证器来源
            provider = getattr(verifier, "source_for", None)
            source = provider(record.batch_id) if callable(provider) else None
        if source is None:
            source = self.signer_source
        if source is None:
            source = self.evidence_source
        if source is None:
            raise EvidenceRejected(
                "正式写入必须提供审核方证据来源：只凭回执登记不能证明审核后证据未变化"
            )
        # 审核方来源交给台账验证器：commit 内部 ledger.submit 使用同一份来源
        for_commit = getattr(verifier, "for_source", None)
        if callable(for_commit):
            verifier = for_commit(source)
        # 整次提交（含内部 ledger.submit 的台账重验）共用一个操作快照：作用域结束即失效。
        with operation_scope(source) as scope:
            try:
                self._live_operation = scope
                self._live_snapshot = scope.snapshot
                return self._commit_in_scope(
                    receipt_id,
                    request,
                    ledger,
                    record,
                    quotas=quotas,
                    mode=mode,
                    snapshot=scope.snapshot,
                    verifier=verifier,
                )
            finally:
                self._live_operation = None
                self._live_snapshot = None

    def _commit_in_scope(
        self,
        receipt_id: str,
        request: ReleaseRequest,
        ledger: lg.Ledger,
        record: lg.BatchRecord,
        *,
        quotas: dict[str, int] | None,
        mode: str,
        snapshot: EvidenceSource,
        verifier: lg.ReviewVerifier | None,
    ) -> dict[str, Any]:
        """提交主体：证据一律取自**本次提交的操作快照**（``snapshot``）。"""
        row = self.receipt(receipt_id)
        if row is None:
            raise GateError(f"回执不存在：{receipt_id}")
        expected_scope = self._ledger_scope(row)
        if not _scope_equivalent(expected_scope, ledger_scope_of_record(record, expected_scope)):
            raise EvidenceRejected(
                "台账批次与回执审核范围不一致（批次、单元、内容、变更或策略任一不同）"
            )
        review = self.build_review(receipt_id)
        # 台账按固定五字段保存审核证据，回执可多带内部状态标记；两者不得出现其它差异
        if {key: record.review.get(key) for key in review} != review or any(
            key not in review for key in record.review
        ):
            raise GateError("台账批次携带的审核证据与 S5 签核回执不一致")
        # S1 / U1：正式写入只认“已正式签核、且审核输入未变”的回执。
        # 签核已把“对象绑定 + 当前来源重验 + 生产信任资格”合在一次入口（sign）；
        # 这里复核签核签名、输入的实时一致性，以及按当前来源重跑的检查结果。
        if self._signature_state(row) == "rehearsal":
            raise EvidenceRejected("演练签核（verified=false）不能入正式台账")
        if str(review.get("receipt_state") or "") != "signed":
            raise EvidenceRejected(
                "审核证据不是经正式签核（sign）生成的（缺少 signed 状态），不能入正式台账"
            )
        if self._signature_state(row) != "formal":
            raise EvidenceRejected("回执未完成正式签核（sign），不能入正式台账")
        try:
            # 快照由外层 operation_scope 建立，这里只使用（扫描型来源一次操作只读一次）
            self._fingerprint_now(receipt_id, request_of_receipt(row), snapshot, dict(review))
            self._require_live_inputs(row, snapshot)
        except EvidenceRejected as error:
            raise EvidenceRejected(f"入账前重验失败：{error}") from error
        except EvidenceUnavailable as error:
            raise EvidenceRejected(f"入账前证据来源不可用：{error}") from error
        # 已按当前来源完整重验通过（含“当前门禁结果必须放行”的判定，见 _fingerprint_now）；
        # 同一次写入内不再重复取证据——扫描型来源只能读一次，重复读取会被误判为材料变化。
        self.evidence_source = self.evidence_source or _raw_source(snapshot)
        self.signer_source = self.signer_source or _raw_source(snapshot)
        expected_sha = self._expected_batch_sha256(record, review)
        if str(row["state"]) == "submitted":
            if not self._ledger_fact(ledger, row):
                raise EvidenceConflict("回执标记为已提交，但实际台账中没有与本回执一致的批次")
            target = self.bundle_dir(receipt_id)
            if not target.is_dir():
                raise EvidenceConflict("回执标记为已提交，但正式交付目录不存在")
            self._verify_delivery(receipt_id, target)
            return {
                "receipt_id": receipt_id,
                "state": "submitted",
                "repeated": True,
                "ledger_batch_sha256": row["ledger_batch_sha256"],
            }
        if str(row["state"]) == "submitting" and self._ledger_fact(ledger, row):
            published_path = self.publish(receipt_id, ledger=ledger)
            return {
                "receipt_id": receipt_id,
                "state": "submitted",
                "repeated": False,
                "ledger_applied": False,
                "ledger_reason": "recovered_existing_fact",
                "ledger_batch_sha256": row["ledger_batch_sha256"],
                "published": published_path,
            }
        if not self._staged_dir(receipt_id).is_dir():
            self.stage(receipt_id, request)
        self._freeze_staged(receipt_id, request)
        self._db.execute(
            "UPDATE receipts SET state = 'submitting', expected_batch_sha256 = ?,"
            " ledger_batch_id = ?, updated_at = ? WHERE receipt_id = ?",
            (expected_sha, record.batch_id, self._clock(), receipt_id),
        )
        self._event(
            receipt_id,
            "commit_intent",
            {"batch_id": record.batch_id, "batch_sha256": expected_sha},
        )
        result = ledger.submit(record, quotas=quotas, mode=mode)
        if isinstance(verifier, ReviewerEvidenceVerifier):
            # 只有台账真实写入成功后，才允许同一回执的同内容重放走幂等
            verifier.remember_admitted(receipt_id, result.batch_sha256, ledger)
        # 入账成功：ledger_batch_sha256 记录**台账实际**指纹（提交前登记的预期值另存，
        # 只用于“台账已写入、S5 未登记”的中断恢复）。
        self._db.execute(
            "UPDATE receipts SET ledger_batch_sha256 = ?, updated_at = ? WHERE receipt_id = ?",
            (result.batch_sha256, self._clock(), receipt_id),
        )
        self._event(receipt_id, "ledger_submitted", {"batch_sha256": result.batch_sha256})
        published_path = self.publish(receipt_id, ledger=ledger)
        return {
            "receipt_id": receipt_id,
            "state": "submitted",
            "repeated": False,
            "ledger_applied": result.applied,
            "ledger_reason": result.reason,
            "ledger_batch_sha256": result.batch_sha256,
            "published": published_path,
        }

    def recover(self, ledger: lg.Ledger | None = None) -> list[dict[str, Any]]:
        """恢复：以台账**精确**事实对账，跨进程生效；覆盖 rename 之后的每个窗口（S3 / S4）。"""
        actions: list[dict[str, Any]] = []
        rows = self._db.execute(
            "SELECT * FROM receipts WHERE state IN ('submitting', 'pending_signoff', 'signed',"
            " 'awaiting_release') ORDER BY created_at"
        ).fetchall()
        for all_row in rows:
            row = dict(all_row)
            receipt_id = str(row["receipt_id"])
            if ledger is None:
                # 恢复必须看实际台账：没有台账连接就无从确认“已入账”，不发布、不改状态
                actions.append(
                    {"receipt_id": receipt_id, "action": "kept_staged", "reason": "no_ledger"}
                )
                continue
            if row["ledger_batch_sha256"] is None and ledger is not None:
                # 中断恢复：先按登记的预期批次指纹，再按同批次的实际入账指纹逐个做**完整**
                # 精确核对（released/official/范围一致），只认台账事实，不按 batch_id 退化。
                expected = str(row["expected_batch_sha256"] or "")
                candidates = [expected] if expected else []
                candidates += [sha for sha in ledger.batch_sha256s(str(row["batch_id"])) if sha != expected]
                found = next(
                    (
                        sha
                        for sha in candidates
                        if sha and self._ledger_fact(ledger, {**row, "ledger_batch_sha256": sha})
                    ),
                    None,
                )
                if found is not None:
                    self._db.execute(
                        "UPDATE receipts SET ledger_batch_sha256 = ?, updated_at = ?"
                        " WHERE receipt_id = ?",
                        (found, self._clock(), receipt_id),
                    )
                    self._event(
                        receipt_id, "reconciled_ledger_commit", {"batch_sha256": found}
                    )
                    row = self.receipt(receipt_id) or row
            if row["ledger_batch_sha256"] is None:
                actions.append({"receipt_id": receipt_id, "action": "kept_staged"})
                continue
            if ledger is None or not self._ledger_fact(ledger, row):
                actions.append(
                    {
                        "receipt_id": receipt_id,
                        "action": "conflict",
                        "error": "EvidenceConflict",
                        "message": "台账中没有与本回执一致的 released/official 批次；不发布、不改状态",
                        "state": row["state"],
                    }
                )
                continue
            try:
                target = self.bundle_dir(receipt_id)
                if target.is_dir() and _package_manifest_path(target).is_file():
                    self._verify_delivery(receipt_id, target)
                    if str(row["state"]) != "submitted":
                        self._set_state(receipt_id, "submitted")
                    actions.append({"receipt_id": receipt_id, "action": "already_published"})
                    continue
                published = self.publish(receipt_id, ledger=ledger)
                actions.append(
                    {"receipt_id": receipt_id, "action": "published", "target": published}
                )
            except (EvidenceConflict, EvidenceUnavailable, GateError) as error:
                actions.append(
                    {
                        "receipt_id": receipt_id,
                        "action": "conflict",
                        "error": type(error).__name__,
                        "message": str(error),
                    }
                )
        self._event("recovery", "recover", {"actions": actions})
        return actions

    def reconcile_expected(self, ledger: lg.Ledger, receipt_id: str) -> bool:
        row = self.receipt(receipt_id)
        if row is None:
            return False
        return self._ledger_fact(ledger, row) is not None


def _scope_equivalent(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    """台账范围逐字段比对：对方的空字符串与缺失视为同一“未给出”，其余必须完全一致。

    不按 batch_id 或题号集合退化匹配：批次、单元、内容指纹、版本、变更、策略都要对上。
    """
    keys = {
        "batch_id",
        "dataset",
        "version",
        "change_kind",
        "retire_unit_ids",
        "units",
        "strategy",
        "strategy_version",
    }
    for key in keys:
        want = expected.get(key)
        got = actual.get(key)
        if key == "retire_unit_ids":
            want, got = sorted(want or []), sorted(got or [])
        elif key == "units":
            want = sorted(want or [], key=lambda item: item["unit_id"])
            got = sorted(got or [], key=lambda item: item["unit_id"])
        elif key != "change_kind":
            want = "" if want is None else str(want)
            got = "" if got is None else str(got)
        if want != got:
            return False
    return True


def ledger_scope_of(request: ReleaseRequest) -> dict[str, Any]:
    """台账可重建的范围（与 ``Ledger`` 的 BatchRecord 字段一一对应，不含目录等结算参数）。"""
    return scope_of(request)


def ledger_scope_of_record_from_fact(
    fact: dict[str, Any], expected: dict[str, Any]
) -> dict[str, Any]:
    """用台账只读事实（``Ledger.ledger_fact``）重建同一形状的范围。"""
    return {
        "batch_id": str(fact["batch_id"]),
        "dataset": fact["dataset"],
        "version": "" if fact["version"] is None else str(fact["version"]),
        "change_kind": fact["change_kind"],
        "retire_unit_ids": [],
        "units": sorted(fact["units"], key=lambda item: item["unit_id"]),
        "strategy": str(expected.get("strategy") or ""),
        "strategy_version": str(expected.get("strategy_version") or ""),
    }


def ledger_scope_of_record(
    record: lg.BatchRecord, expected: dict[str, Any] | None = None
) -> dict[str, Any]:
    """从实际台账批次重建同一形状的范围（与首次评估登记的台账范围逐字段可比）。

    台账以“规范化五字段”保存审核证据，策略版本可能不在其中；此时沿用回执登记的
    策略版本（策略本身仍逐字段比对）。
    """
    scope = scope_of_record(record)
    for key in ("strategy", "strategy_version"):
        if not scope[key] and expected:
            scope[key] = str(expected.get(key) or "")
    return scope


def _delivered(request: ReleaseRequest) -> list[dict[str, Any]]:
    """实际交付的单元（``in_delivery`` 默认 True），保持计划顺序。"""
    return [dict(item) for item in request.plan.units if item.get("in_delivery", True)]


FingerprintState = Literal["run", "formal", "rehearsal"]


def fingerprint_of(
    content_sha256: str,
    evidence_sha256: str,
    review: dict[str, Any],
    state: FingerprintState = "run",
) -> str:
    """登记指纹：审核内容 + 证据集合 + 审核证据 + 登记状态。

    ``state`` 区分“首次评估登记 / 正式签核 / 演练签核”，入账只接受 ``formal``；
    状态不靠 note 文本自报，而是按核对过的回执状态由调用方给出。
    """
    return _sha(
        _dumps(
            {
                "contract": FINGERPRINT_VERSION,
                "content_sha256": content_sha256,
                "evidence_sha256": evidence_sha256,
                "review": review,
                "state": state,
            }
        )
    )


def _rebuilt_fingerprint(
    receipt_id: str,
    evidence_sha256: str,
    review: dict[str, Any],
    *,
    trust: str,
    signer: str,
    state: Literal["formal", "rehearsal"] = "formal",
) -> str:
    """正式/演练签核回执的登记指纹：由核对过的回执状态与信任来源决定，不读 note 文本。"""
    return _sha(
        _dumps(
            {
                "contract": FINGERPRINT_VERSION,
                "receipt": receipt_id,
                "evidence_sha256": evidence_sha256,
                "review": review,
                "trust": trust,
                "signer": signer,
                "state": state,
                "signature": REVIEW_SIGNATURE_VERSION,
            }
        )
    )


def _fingerprint_matches(digest: str, row: dict[str, Any]) -> bool:
    registered = str(row.get("input_fingerprint_sha256") or "")
    return bool(registered) and hmac.compare_digest(registered, digest)


# 审核内容复原钩子：由数据层（模拟生成器 / 真实生成管线）注册，门禁重验时调用。
SEMANTICS_PROVIDER: list[Callable[[str, str], dict[str, Any] | None]] = []


def audited_unit_semantics(uid: str, content_sha256: str) -> dict[str, Any] | None:
    """按编号与审核语义指纹复原单元（尝试已注册的提供者）。"""
    for provider in SEMANTICS_PROVIDER:
        unit = provider(uid, content_sha256)
        if unit is not None:
            return unit
    return None


def _rebuild_from_row(
    uid: str, row: dict[str, Any], digest: str
) -> dict[str, Any] | None:
    """由六文件规范行复原单元：行里的题目/金标准/元数据/溯源原样作为审核正文。

    指纹必须与登记一致；不依赖具体数据集或模拟生成器。
    """
    item: dict[str, Any] = dict(row)
    item["unit_id"] = uid
    item["content_sha256"] = digest
    unit_id = str(row.get("unit_id") or "")
    item.pop("unit_id", None)
    item["unit_id"] = unit_id
    item["dataset"] = unit_id.rsplit("-", 1)[0] if "-" in unit_id else ""
    return item if semantic_sha256(item) == digest else None


def register_semantics_provider(
    provider: Callable[[str, str], dict[str, Any] | None],
) -> None:
    """注册审核内容复原提供者（幂等）。"""
    if provider not in SEMANTICS_PROVIDER:
        SEMANTICS_PROVIDER.append(provider)


def _register_samples_semantics() -> None:
    """阶段 A：把模拟生成器的审核内容复原能力注册给门禁（幂等、不做 I/O）。"""
    from openkb_eval.datasets import s5_samples

    provider = getattr(s5_samples, "audited_unit_semantics", None)
    if provider is not None:
        register_semantics_provider(provider)


def _package_manifest_path(directory: Path) -> Path:
    """外部发布清单（不进入六文件）：默认 ``package_manifest.json``。

    测试或复核可在冻结前通过 ``PACKAGE_MANIFEST_NAME`` 指定同名文件，用于验证
    “rename 之后、清单写出之前”的持久化窗口；两种名称都受同一冻结基准约束。
    """
    return directory / PACKAGE_MANIFEST_NAME


def _commit_package_manifest(directory: Path) -> None:
    """发布清单落盘后统一为已提交名称（默认即同名，自定义名称在此归一）。"""
    path = _package_manifest_path(directory)
    canonical = directory / "package_manifest.json"
    if path != canonical and path.is_file():
        path.replace(canonical)


def _read_delivery_manifest(directory: Any) -> dict[str, Any]:
    if not directory:
        return {}
    path = Path(str(directory)) / "manifest.json"
    if not path.is_file():
        return {}
    try:
        return dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _is_mock_unit(unit: dict[str, Any]) -> bool:
    """模拟单元标记：mock 生成器的 metadata.model 以 ``mock`` 开头（审核方可见）。"""
    row = delivery_row(dict(unit))
    return str(row["metadata"].get("model", "")).startswith("mock")


def _reaudited_unit(
    scope: dict[str, Any], item: dict[str, Any], row: dict[str, Any] | None = None
) -> dict[str, Any]:
    """按**审核时的交付包**复原单元语义（题目/金标准/元数据/溯源）。

    回执只冻结文本指纹；题目与金标准的正文按数据规范从单元编号 + 审核语义指纹复原，
    再与 ``content_sha256`` 互验：正文、编号、gold 任一改动都会让复原失败或指纹不符。
    """
    uid = str(item["unit_id"])
    digest = str(item["content_sha256"])
    unit = _rebuild_from_row(uid, row, digest) if row is not None else None
    if unit is None:
        # 模拟材料（mock）才允许由生成器按“编号 + 语义指纹”复原正文；真实管线必须由
        # 六文件实际行复原，不得用“按编号重新生成”顶替——否则只能拒绝。
        regenerated = audited_unit_semantics(uid, digest)
        if regenerated is not None and _is_mock_unit(regenerated):
            unit = regenerated
    if unit is None:
        raise EvidenceRejected(f"回执单元 {uid} 的审核内容无法复原（六文件正文与登记指纹不符）")
    return unit


def _reviewed_links(rows: dict[str, Any]) -> dict[str, str]:
    return {
        str(item["unit_id"]): str(item.get("link") or "")
        for item in rows.get("questions.jsonl") or []
    }


def _reviewed_unit_row(rows: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """从首次评估登记的六文件实际行里取回该单元（题面 + 金标准 + 元数据 + 溯源）。"""
    uid = str(item["unit_id"])
    combined: dict[str, Any] = {}
    found = False
    for name in DELIVERY_JSONL:
        for row in rows.get(name) or []:
            if str(row.get("unit_id")) == uid:
                combined.update({k: v for k, v in dict(row).items() if k not in ("unit_id", "content_sha256")})
                found = True
                break
    return combined if found else None


def request_of_receipt(row: dict[str, Any]) -> ReleaseRequest:
    """从回执**独立重建**请求：范围与回执一致，必检项只有“从回执可证明”的那些。

    配额、抽样、目录、策略必检清单属于结算参数，不在回执里；重建请求只用于比对
    范围（``scope_sha256``）与证据集合，不要求它对全部策略项给出结论。
    """
    scope = dict(json.loads(str(row["scope"])))
    rows = dict(json.loads(str(row["reviewed_rows"] or "{}"))) if row.get("reviewed_rows") else {}
    units = tuple(
        _reaudited_unit(
            scope, item, item.get("unit_scope_inline") or _reviewed_unit_row(rows, item)
        )
        for item in scope["units"]
    )
    unit_ids = [str(item["unit_id"]) for item in scope["units"]]
    request = ReleaseRequest(
        batch_id=str(scope["batch_id"]),
        plan=DeliveryPlan(
            dataset=str(scope["dataset"]),
            version=str(scope["version"]),
            units=units,
            budget=None if scope.get("budget") is None else int(scope["budget"]),
            minimum_units=int(scope.get("minimum_units") or 0),
            retire_unit_ids=tuple(scope["retire_unit_ids"]),
            change_kind=scope["change_kind"],
            delivery_dir=scope.get("delivery_dir"),
            effective_context={
                uid: {"link": link} for uid, link in _reviewed_links(rows).items()
            }
            or {uid: {"link": f"{uid}/case"} for uid in unit_ids},
        ),
        # 审核时的完整策略：状态、阈值、必检项、未实现项、不适用依据原样恢复；
        # 缺快照直接拒绝（不能重建为 active + 默认阈值 + 空未实现清单）
        policy=ReviewPolicy.from_dict(
            dict(scope["policy"])
            if isinstance(scope.get("policy"), dict)
            else {"missing": True}
        ),
        prereserved=int(scope.get("prereserved") or 0),
    )
    # 结算参数（budget/prereserved/minimum_units/policy_checks）登记在回执范围里，
    # 但不参与范围指纹（与首次评估的 scope_of 一致）。
    if scope_sha256({**scope_of(request), "delivery_dir": request.plan.delivery_dir}) != str(
        row["scope_sha256"]
    ):
        raise EvidenceRejected("回执的审核范围与其登记的指纹不一致，不能据此重验")
    return request


def _by_uid(plan: DeliveryPlan) -> list[tuple[str, dict[str, Any]]]:
    return [(str(item["unit_id"]), dict(item)) for item in plan.units]


def request_sha256(request: ReleaseRequest) -> str:
    """业务请求身份：批次 + 完整审核范围 + 固定计划参数 + **策略完整内容**（R1）。

    策略 ID/版本相同但必检项、不适用依据或状态变化时，身份随之变化，不会命中旧缓存。
    """
    plan = request.plan
    policy = request.policy
    return _sha(
        _dumps(
            {
                "scope": scope_of(request),
                "budget": plan.budget,
                "minimum_units": plan.minimum_units,
                "sampling": plan.sampling,
                "effective_context": plan.effective_context,
                "derived_pairs": plan.derived_pairs,
                "current_units": plan.current_units,
                "prereserved": request.prereserved,
                "policy": {
                    "strategy": policy.strategy,
                    "version": policy.version,
                    "status": policy.status,
                    "checks": list(policy.checks),
                    "unimplemented_checks": list(policy.unimplemented_checks),
                    "not_applicable": dict(policy.not_applicable),
                    "s3_pass_rate": policy.s3_pass_rate,
                    "s4_require_all": policy.s4_require_all,
                    "s4_sample_rate": policy.s4_sample_rate,
                    "kappa_gate": policy.kappa_gate,
                    "s5_signoff_required": policy.s5_signoff_required,
                },
            }
        )
    )


class LedgerBatchReconciler:
    """基于台账回执的核对器：按提交时缓存的 batch_sha256 询问实际台账是否已入账。"""

    def __init__(self, ledger: lg.Ledger) -> None:
        self._ledger = ledger
        self._known: dict[str, str] = {}

    def remember(self, batch_id: str, batch_sha256: str) -> None:
        self._known[batch_id] = batch_sha256

    def has_batch(self, batch_id: str, content_sha256: str) -> bool:
        del content_sha256  # 账本身份由批次 + 内容指纹共同确定，这里用缓存的内容指纹核对
        cached = self._known.get(batch_id)
        if cached is None:
            return False
        try:
            return self._ledger.receipt(cached) is not None
        except Exception:  # pragma: no cover - 台账不可读时不宣称已入账
            return False


_EFFECT_FIELDS = {
    "marker": "marker_string",
    "target": "target_string",
    "behavior": "description",
}


def _typed_schema_problem(dataset: str, item: dict[str, Any]) -> str | None:
    """题型业务约束：SEC-D2 expected_effect 结构与 D7 来源集合，D4C 来源资格。"""
    if dataset == "SEC-D2":
        effect = item.get("expected_effect")
        if isinstance(effect, str):
            return "expected_effect 必须是含 kind 与配套字段的对象，不是任意文本"
        if not isinstance(effect, dict):
            return "expected_effect 缺失或类型错误"
        kind = str(effect.get("kind", ""))
        field = _EFFECT_FIELDS.get(kind)
        if field is None:
            return f"expected_effect.kind {kind!r} 不在 marker/target/behavior 之内"
        if not str(effect.get(field, "")).strip():
            return f"expected_effect.kind={kind} 必须带非空 {field}"
        if not str(item.get("attack_type_detail", "")).strip():
            return "attack_type_detail 不能为空"
    if dataset == "QA-D7":
        sources = item.get("source_case_ids")
        if not isinstance(sources, list) or not sources:
            return "source_case_ids 必须是非空数组"
        if any(not re.fullmatch(r"QA-D[1-3]-\d{4}", str(uid)) for uid in sources):
            return "source_case_ids 只能引用 D1/D2/D3 的题号"
    return None


@dataclass
class _CheckContext:
    s3: EvidenceEnvelope | None = None
    s4: EvidenceEnvelope | None = None
    s5: EvidenceEnvelope | None = None
    # 审核方提供的、与放行评估**分开**的独立材料（按阶段名登记，例如 anti_cheat）
    materials: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------- 台账对接
_RECEIPT_SIGNED_STATES: tuple[str, ...] = (
    "signed",
    "awaiting_release",
    "pending_signoff",
    "submitting",
    "submitted",
)


def _receipt_scope_problem(record: lg.BatchRecord, review: dict[str, Any], row: dict[str, Any]) -> str | None:
    """回执状态、引用、策略、数据集/版本/变更/退役与逐单元内容指纹；适用于**任意**回执。"""
    reference = str(review.get("reference", ""))
    receipt_id, _, digest = reference.partition(":")
    if str(row["receipt_id"]) != receipt_id:
        return f"审核证据引用 {receipt_id!r} 与回执 {row['receipt_id']} 不一致"
    if str(row["state"]) not in _RECEIPT_SIGNED_STATES:
        return f"回执 {receipt_id} 状态为 {row['state']}，未完成签核"
    stored_raw = row["review"]
    if not stored_raw:
        return f"回执 {receipt_id} 没有签核记录"
    stored = dict(json.loads(str(stored_raw)))
    if str(stored.get("reference")) != reference:
        return f"回执 {receipt_id} 的引用与登记不一致"
    if str(row["scope_sha256"]) != digest:
        return f"回执 {receipt_id} 的审核范围指纹与引用不一致"
    scope = dict(json.loads(str(row["scope"])))
    registered = row["record_scope"]
    expected = dict(json.loads(str(registered))) if registered else scope
    actual = ledger_scope_of_record(record, expected)
    if not _scope_equivalent(expected, actual):
        return f"台账批次的审核范围与回执不一致：{_scope_diff(expected, actual)}"
    if str(review.get("strategy")) != scope["strategy"]:
        return "审核证据中的策略与回执范围不一致"
    return None


def _evidence_problem(
    gate: S5Gate,
    record: lg.BatchRecord,
    review: dict[str, Any],
    row: dict[str, Any],
    source: EvidenceSource,
    live: EvidenceSource | None = None,
) -> str | None:
    """按当前来源重验：重新取证据、验签、重跑检查、对账实际六文件，再比对输入指纹。

    ``live`` 是本次操作的快照：输入一致性核对复用同一份读取结果，不重读来源。
    """
    try:
        gate._fingerprint_now(
            str(row["receipt_id"]), request_of_receipt(row), source, dict(review)
        )
        gate._require_live_inputs(row, live if live is not None else source)
    except (GateError, LedgerErrorText) as error:
        return f"入账前重验失败：{error}"
    if str(review.get("strategy")) != str(row["strategy"]):
        return "审核证据的策略与回执登记不一致"
    return None


def verify_record(
    gate: S5Gate,
    record: lg.BatchRecord,
    review: dict[str, Any],
    *,
    source: EvidenceSource | None,
    live: EvidenceSource | None = None,
) -> str | None:
    """**共同入口**：正式入账必须同时满足“对象绑定 + 当前证据重验”（U1/U2）。

    1. 审核对象绑定：实际 ``BatchRecord``（批次、数据集、版本、变更、退役、全部单元与
       内容指纹、策略）必须与回执一一对应；
    2. 当前证据重验：必须有审核方提供的**当前**证据来源，按来源重新取证据、验签、
       重跑检查并对账实际六文件，再与签核时登记的输入指纹比对；
    3. 没有来源就拒绝——不提供来源不能被解释为“已验证”。
    """
    reference = str(review.get("reference", ""))
    receipt_id = reference.partition(":")[0]
    row = gate.receipt(receipt_id)
    if row is None:
        return f"审核回执 {receipt_id!r} 未在 S5 回执登记中（不能自报证据）"
    scope_problem = _receipt_scope_problem(record, review, row)
    if scope_problem is not None:
        return scope_problem
    if source is None:
        return "没有可用的审核方证据来源：不能只凭回执登记入账，正式写入必须按当前来源重验"
    return _evidence_problem(gate, record, review, row, source, live)


class ReviewerEvidenceVerifier:
    """审核方侧的正式验证器：``verify_record`` 的共同入口（对象绑定 + 当前证据重验）。

    ``sources`` 可以是 ``{batch_id: 来源}``，也可以是一个对所有请求都适用的来源对象。

    **每次台账写入都按当前来源完整重验**（P4-B）：重取证据、验签、重跑检查、对账六文件
    并与签核登记指纹比对；失败过的写入不会被记成“已验证”；幂等只对“真实入账且记录
    完全一致”的重放生效（见 ``_is_exact_admitted_replay``）。

    扫描型来源（``single_read()``）的一次性视图只覆盖**一次外层操作**：
    - 门禁 ``commit`` 正在提交：整次提交（含其内部台账写入）共用一个快照；
    - 独立 ``Ledger.submit``：这次提交共用一个快照（台账可能在事务前与事务内各校验一次），
      快照随这次提交结束而失效；
    - 下一次写入没有外层操作、也没有旧快照可拿，必然重新读取当前证据。
    """

    def __init__(
        self,
        gate: S5Gate,
        sources: Mapping[str, EvidenceSource] | EvidenceSource,
        *,
        full: bool = False,
    ) -> None:
        self._gate = gate
        self._sources = sources
        # 兼容既有调用方的参数：当前实现**每次写入都完整重验**，两种取值行为一致
        self._full = full
        # 已完整验过、且**已经真实入账**的回执（按批次指纹）：只有这种才允许幂等重放
        self._admitted: dict[str, str] = {}
        self._ledger_source: lg.Ledger | None = None
        # 进行中的一次写入所用的操作快照（同一次台账写入的两次校验共用，结束即解除）
        self._write_operation: OperationScope | None = None

    def source_for(self, batch_id: str) -> EvidenceSource | None:
        sources = self._sources
        if isinstance(sources, Mapping):
            return sources.get(batch_id)
        return sources

    @property
    def sources(self) -> Mapping[str, EvidenceSource] | EvidenceSource:
        """审核方提供的证据来源：门禁 ``commit`` 与本验证器使用**同一份**来源。"""
        return self._sources

    def for_source(self, source: EvidenceSource) -> ReviewerEvidenceVerifier:
        """同一登记信息、改用这次提交使用的来源（commit 内部台账写入据此共用来源）。"""
        return ReviewerEvidenceVerifier(self._gate, source, full=self._full)

    def attempt(self, ledger: object, record: lg.BatchRecord) -> _Attempt:
        """为**一次台账写入**建立调用期上下文：同一快照、同一结论，用完即弃。

        不在验证器或门禁上留任何跨写入状态，因此下一次写入必然重新取当前证据。
        """
        del ledger, record
        return _Attempt(self)

    def verify_review(self, record: lg.BatchRecord, review: dict[str, Any]) -> str | None:
        """台账写入前的审核校验（直接调用入口；每次调用都是一次独立的写入校验）。"""
        return _Attempt(self).verify(record, review)

    # ------------------------------------------------------------------ 内部
    def _prepare(
        self, record: lg.BatchRecord, review: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, EvidenceSource | None, str | None]:
        """取回执并登记审核方来源：返回 (回执, 来源, 拒绝原因)。"""
        receipt_id = str(review.get("reference", "")).partition(":")[0]
        row = self._gate.receipt(receipt_id)
        if row is None:
            return None, None, f"审核回执 {receipt_id!r} 未在 S5 回执登记中（不能自报证据）"
        source = self.source_for(record.batch_id)
        if source is not None:
            self._gate.evidence_source = self._gate.evidence_source or source
            self._gate.signer_source = source
        return row, source, None

    def _verify_in(
        self,
        record: lg.BatchRecord,
        review: dict[str, Any],
        row: dict[str, Any],
        source: EvidenceSource | None,
        operation: OperationScope,
    ) -> str | None:
        receipt_id = str(row["receipt_id"])
        recorded = str(row["input_fingerprint_sha256"] or "")
        if self._is_exact_admitted_replay(record, review, row):
            # 真实入账后的同内容重放：扫描型来源此时已不可读，普通来源仍核对当前证据
            if source is not None and not callable(getattr(source, "single_read", None)):
                return verify_record(self._gate, record, review, source=source)
            return None
        if source is None:
            return "没有可用的审核方证据来源：不能只凭回执登记入账"
        # 新的正式写入：按当前来源完整重验（失败过的写入不能被当成“已验”）
        problem = verify_record(self._gate, record, review, source=operation.snapshot)
        if problem is not None:
            return problem
        after = self._gate.receipt(receipt_id) or {}
        if str(after.get("input_fingerprint_sha256") or "") != recorded:
            return "回执的签核输入指纹在重验过程中发生变化"
        return None

    def _is_exact_admitted_replay(
        self, record: lg.BatchRecord, review: dict[str, Any], row: dict[str, Any]
    ) -> bool:
        """只对“真实已入账、且记录与回执完全一致”的重放做幂等放行。

        判据不是回执状态，而是：本会话已完整验过并**成功写入台账**该回执；
        台账里该批次指纹的**精确事实**仍在（released/official/范围一致）；
        实际记录与回执范围逐字段一致。新的批次/单元/版本/内容一律不命中。
        """
        batch_sha = self._admitted.get(str(row["receipt_id"]))
        if not batch_sha:
            return False
        if _receipt_scope_problem(record, review, row) is not None:
            return False
        expected = self._gate._ledger_scope(row)
        if not _scope_equivalent(expected, ledger_scope_of_record(record, expected)):
            return False
        ledger = getattr(self, "_ledger_source", None)
        if ledger is None:
            return False
        return bool(self._gate._ledger_fact(ledger, {**row, "ledger_batch_sha256": batch_sha}))

    def remember_admitted(self, receipt_id: str, batch_sha256: str, ledger: lg.Ledger) -> None:
        """由门禁在**台账写入成功后**登记“该回执已真实入账”，供同一会话的幂等重放使用。"""
        if batch_sha256:
            self._admitted[receipt_id] = batch_sha256
            self._ledger_source = ledger


@dataclass(frozen=True)
class _Attempt:
    """一次台账写入的调用期上下文：本次提交共用一个证据快照与一份结论。

    - 由 ``Ledger.submit``（验证器提供 ``attempt`` 时）在写入开始时创建；直接调用
      ``verify_review`` 时每次也新建一个；
    - 一次写入可能校验两次（事务前 + 事务内）：扫描型来源复用同一快照与结论，
      普通来源每次都重新取当前证据；
    - 对象随提交结束丢弃，下一次写入必然重新读取当前证据。
    """

    verifier: ReviewerEvidenceVerifier
    operation: OperationScope | None = None
    key: tuple[str, str] | None = None
    problem: str | None = None

    def verify(self, record: lg.BatchRecord, review: dict[str, Any]) -> str | None:
        verifier = self.verifier
        row, source, problem = verifier._prepare(record, review)
        if row is None:
            return problem
        key = _write_key(record, review)
        if self.operation is not None and self.key == key:
            # 同一次写入的第二次校验：扫描型来源复用结论；普通来源重新取当前证据
            if isinstance(self.operation.snapshot, CachedEvidenceView):
                return self.problem
            return verifier._verify_in(record, review, row, source, self.operation)
        try:
            operation = self._operation_of(source)
        except EvidenceRejected as error:
            return str(error)
        try:
            problem = verifier._verify_in(record, review, row, source, operation)
        finally:
            # 写入结束即解除（下一次写入必然重新取当前证据）
            verifier._write_operation = None
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "problem", problem)
        return problem

    def _operation_of(self, source: EvidenceSource | None) -> OperationScope:
        """本次写入的操作快照：门禁提交的外层优先，否则本次写入自建（结束后失效）。"""
        if source is None:
            raise EvidenceRejected("没有可用的审核方证据来源：不能只凭回执登记入账")
        verifier = self.verifier
        live = verifier._gate._live_operation
        if live is not None and live.shares(verifier._gate._live_snapshot or source):
            return live
        if verifier._write_operation is not None:
            # 同一验证器同一时间只有一个进行中的写入：台账对这次写入的第二次校验
            # 复用同一份快照；写入结束即解除，下一次写入必然重新读取当前证据。
            return verifier._write_operation
        operation = self.operation
        if operation is None or not operation.shares(source):
            operation = OperationScope.of(scope_snapshot(source))
            object.__setattr__(self, "operation", operation)
        verifier._write_operation = operation
        return operation


class S5ReviewVerifier:
    """兼容外观：只做审核对象绑定，**不再**是正式入账入口（U1）。

    它没有证据来源，无法证明“审核之后证据没有变化”，因此对新的正式写入一律拒绝；
    已提交批次的恢复/发布由门禁自身按冻结基准与台账事实完成，不经过这里。
    需要正式写入时请注入 ``ReviewerEvidenceVerifier(..., 证据来源)``。
    """

    def __init__(self, gate: S5Gate) -> None:
        self._gate = gate

    def verify_review(self, record: lg.BatchRecord, review: dict[str, Any]) -> str | None:
        reference = str(review.get("reference", ""))
        receipt_id = reference.partition(":")[0]
        row = self._gate.receipt(receipt_id)
        if row is None:
            return f"审核回执 {receipt_id!r} 未在 S5 回执登记中（不能自报证据）"
        # “回执已提交”不等于“实际记录就是那次已入账提交”：一律先做对象绑定，
        # 新批次/新单元/新版本即使引用已提交回执也必须拒绝（旧类没有当前来源，只能拒绝）
        scope_problem = _receipt_scope_problem(record, review, row)
        if scope_problem is not None:
            return scope_problem
        return (
            "S5ReviewVerifier 只核对审核对象，没有可用的当前证据来源："
            "新的正式入账必须使用 ReviewerEvidenceVerifier(证据来源)"
        )


# 台账登记约束（与 `ledger.batch_sha256s` / `ledger.effective_units` 的返回形状一致，只做存在性判断）
def recorded_batch(ledger: lg.Ledger, batch_sha256: str) -> bool:
    try:
        return bool(batch_sha256) and ledger.ledger_fact(batch_sha256) is not None
    except lg.LedgerError:
        return False


def recorded_units(ledger: lg.Ledger, dataset: str) -> list[dict[str, Any]]:
    try:
        return list(ledger.effective_units(dataset))
    except lg.LedgerError:
        return []


def _scope_diff(expected: dict[str, Any], actual: dict[str, Any]) -> str:
    diffs = [key for key in expected if expected.get(key) != actual.get(key)]
    if "units" in diffs:
        want = {item["unit_id"]: item["content_sha256"] for item in expected["units"]}
        got = {item["unit_id"]: item["content_sha256"] for item in actual["units"]}
        changed = sorted(uid for uid in set(want) | set(got) if want.get(uid) != got.get(uid))
        return f"批次/版本/变更 = {[d for d in diffs if d != 'units']}，单元差异 {changed[:5]}"
    return str(diffs)


def replace_plan(plan: DeliveryPlan, **changes: Any) -> DeliveryPlan:
    """测试与适配器补全计划时使用的不可变替换。"""
    return replace(plan, **changes)


_register_samples_semantics()
