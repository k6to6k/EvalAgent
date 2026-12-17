"""manifest 业务对账（W3 周三）：实物文件 / 唯一题数 / 各集数量 / 配额 / 审核引用。

与 ``tools/manifest_tool.py`` 的分工：那个工具只做**文件完整性**（路径、大小、SHA256、签名），
不判定题目业务事实；本模块在它之上做业务对账，并复用 S5 ``read_delivery_package`` 的
六文件读取规则（文件集合、manifest SHA256、固定列、unit_id 唯一）。

对账项（每项都给出 passed / failed / missing / not_applicable 与依据）：
1. 实物文件：六文件齐全、无多余文件、每个文件的实际 SHA256 与 manifest 登记一致；
2. 唯一题数：manifest.unit_count 与每份 JSONL 的不同 unit_id 数一致，且四份集合相同；
3. 各集数量：交付目录内按数据集前缀计数，与配额文件（``datasets[].units``）及计划逐条对上；
4. 审核引用：manifest/validation_report 引用的批次、数据集、版本、策略与调用方给出的一致，
   台账存在时核对台账精确事实（released + official + 同一批次 + 单元与内容指纹一致）。
本模块只读，不写台账、不改交付文件。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from openkb_eval.datasets import s5_gate as gate
from openkb_eval.datasets import schema_recheck as sr

# 严重度递增：passed < not_applicable < missing < unimplemented < failed
STATUSES = ("passed", "not_applicable", "missing", "unimplemented", "failed")
# 与台账/门禁同一口径：<证据ID>:<64 位 SHA256>
REFERENCE_RE = re.compile(r"[^:]+:[0-9a-f]{64}\Z")
# 回执 ID 与 S5 门禁同形：S5-<批次>-<12 位十六进制>；格式合法但形状不对，属于“错误回执”
RECEIPT_PREFIX = "S5-"
RECEIPT_ID_RE = re.compile(r"S5-B-\d{4}-\d{2}-\d{2}-[0-9a-f]{12}:[0-9a-f]{64}\Z")
# 归档指纹：四份 JSONL + 报告（manifest 是清单本身，不参与）
CONTENT_NAMES = (
    "questions.jsonl",
    "gold.jsonl",
    "metadata.jsonl",
    "provenance.jsonl",
    "validation_report.json",
)
DIGEST_FIELDS = ("content_digest", "content_digest_sha256", "archive_sha256")
# 外部发布清单（gate._package_manifest_path 写出，不进入六文件）
PACKAGE_MANIFEST_NAME = "package_manifest.json"
# 回执登记的摘要字段（87792/87806 曾漏掉真实的 package_sha256，87815 补齐）
# 口径分开：名字里带 package 的是“交付包摘要”（六文件→字节），其余是“内容指纹”（四份 JSONL+报告）
CONTENT_DIGEST_FIELDS = ("content_sha256", "content_digest", "archive_sha256")
PACKAGE_DIGEST_FIELDS = ("package_sha256", "package_digest_sha256")
RECEIPT_CONTENT_FIELDS = (*PACKAGE_DIGEST_FIELDS, *CONTENT_DIGEST_FIELDS)


class LedgerFacts(Protocol):
    """只读台账视图：按批次指纹取事实；可选 ``batch_row`` 提供包摘要/冻结文件指纹列。"""

    def ledger_fact(self, batch_sha256: str) -> dict[str, Any] | None: ...

    def batch_row(self, batch_sha256: str) -> dict[str, Any] | None: ...


@dataclass
class Reference:
    """调用方给出的审核引用（来自生效登记，不接受交付包自报）。"""

    batch_id: str | None = None
    dataset: str | None = None
    version: str | None = None
    strategy: str | None = None
    strategy_version: str | None = None
    review_reference: str | None = None
    # 回执登记的内容指纹（四份 JSONL + 报告）；给出时必须与当前交付一致
    content_sha256: str | None = None
    content_digest: str | None = None
    archive_sha256: str | None = None
    # 门禁口径的包摘要（= 回执 package_sha256 = sha256(json(六文件→字节 SHA256))）
    package_sha256: str | None = None
    ledger_sha256: str | None = None
    # 调用方登记的回执清单（回执 ID → 批次），用于核对“回执是否属于本批”
    receipts: list[dict[str, Any]] | None = None
    # 只读台账回执行（可选）：回执 ID → 批次 / package_sha256 / files
    receipt_rows: Callable[[], list[dict[str, Any]]] | None = None


@dataclass
class Reconciliation:
    directory: str
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)

    def add(self, name: str, status: str, detail: str, *, basis: str) -> None:
        previous = self.checks.get(name)
        if previous is None or STATUSES.index(status) > STATUSES.index(previous["status"]):
            self.checks[name] = {"status": status, "detail": detail, "basis": basis}
        if status == "failed":
            self.findings.append(f"{name}：{detail}")

    @property
    def status(self) -> str:
        """严格排序：failed > unimplemented > missing > not_applicable > passed。

        有未对账项（如未给配额/引用）时不能被“不适用”盖过，必须如实降级。
        """
        worst = "passed"
        for item in self.checks.values():
            if STATUSES.index(item["status"]) > STATUSES.index(worst):
                worst = item["status"]
        return worst

    def as_dict(self) -> dict[str, Any]:
        return {
            "directory": self.directory,
            "status": self.status,
            "checks": self.checks,
            "findings": self.findings,
            "facts": self.facts,
        }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_quota(path: str | Path) -> dict[str, int]:
    """读取配额文件：支持 ``datasets`` 为 dict 或 list 两种既有写法。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    raw = data.get("datasets") if isinstance(data, dict) else None
    quotas: dict[str, int] = {}
    if isinstance(raw, dict):
        for name, entry in raw.items():
            if isinstance(entry, dict) and isinstance(entry.get("units"), int):
                quotas[str(name)] = int(entry["units"])
            elif isinstance(entry, int):
                quotas[str(name)] = entry
    elif isinstance(raw, list):
        for entry in raw:
            if (
                isinstance(entry, dict)
                and entry.get("dataset")
                and isinstance(entry.get("units"), int)
            ):
                quotas[str(entry["dataset"])] = int(entry["units"])
    return quotas


def _dataset_of(unit_id: str) -> str | None:
    prefix = unit_id.rsplit("-", 1)[0]
    return prefix if prefix in gate.UNIT_SCHEMA else None


def reconcile(
    directory: str | Path,
    *,
    reference: Reference | None = None,
    quotas: dict[str, int] | None = None,
    plan: dict[str, int] | None = None,
    ledger: LedgerFacts | None = None,
) -> Reconciliation:
    """对交付目录做业务对账；``quotas`` 为单集上限，``plan`` 为各集计划数。"""
    target = Path(directory)
    result = Reconciliation(str(target))
    package = _read(result, target)
    if package is None:
        return result
    _check_manifest(result, package)
    _check_files(result, target, package)
    _check_unique(result, package)
    _check_datasets(result, package.unit_ids("questions.jsonl"), quotas=quotas, plan=plan)
    _check_reference(result, package, reference, ledger)
    return result


def _check_manifest(result: Reconciliation, package: gate.DeliveryPackage) -> None:
    """manifest 自身：批次号格式、数据集已支持、单元数非零（空包不能靠“不适用”过关）。"""
    manifest = package.manifest
    problems = []
    batch = str(manifest.get("batch_id") or "")
    if sr.BATCH_ID_RE.match(batch) is None:
        problems.append(f"manifest.batch_id={batch!r} 不是 B-YYYY-MM-DD")
    dataset = str(manifest.get("dataset") or "")
    illegal = sr.illegal_dataset_problem(dataset, None, "manifest.json")
    if illegal:
        problems.append(illegal)
    count = manifest.get("unit_count")
    if not isinstance(count, int) or count <= 0:
        problems.append(f"manifest.unit_count={count!r}：空题包不能作为交付")
    for digest_key in DIGEST_FIELDS:
        declared_digest = manifest.get(digest_key)
        if isinstance(declared_digest, str) and declared_digest:
            actual_digest = _content_digest_raw(package, Path(result.directory))
            if declared_digest != actual_digest:
                problems.append(
                    f"manifest.{digest_key} 与四份 JSONL+报告的实际内容不符"
                    f"（正文可能被改后重算）：登记 {declared_digest[:16]}… / 实际 {actual_digest[:16]}…"
                )
    partial = _partial_content_problem(package)
    if partial:
        problems.append(partial)
    result.add(
        "manifest 自身",
        "failed" if problems else "passed",
        "；".join(problems) or f"{batch} / {dataset} / {count} 题",
        basis="v1.3 §7.4",
    )


def package_digest_sha256(directory: str | Path) -> str:
    """门禁口径的交付包摘要：``sha256(json(六文件 → 文件字节 SHA256))``。

    与 ``S5Gate._freeze_staged`` 写进回执 ``package_sha256`` 的算法完全一致，
    台账里真实回执的摘要才能直接拿来对账（87806 F4）。
    """
    target = Path(directory)
    files = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in target.iterdir()
        if path.is_file()
    }
    return package_digest_from_frozen(files)


def package_digest_from_frozen(files: dict[str, str]) -> str:
    """由冻结的文件指纹表复算包摘要（不依赖本地目录）。"""
    return hashlib.sha256(
        json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _content_digest_raw(package: gate.DeliveryPackage, directory: Path) -> str:
    """内容指纹：四份 JSONL + 报告的实际字节，按固定顺序拼接后取 SHA256（不含 manifest）。"""
    digest = hashlib.sha256()
    for name in CONTENT_NAMES:
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update((directory / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _receipt_candidates(reference: Reference) -> list[dict[str, Any]]:
    raw = getattr(reference, "receipts", None)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def receipt_digests(receipt: dict[str, Any], origin: str) -> list[tuple[str, str, str]]:
    """一条回执登记里的**全部**摘要：(来源, 口径, 摘要)。口径 package / content。

    每个字段单独成项：正确的直接摘要不能掩盖同一条档案里错误的包摘要（87815 F4）。
    """
    found: list[tuple[str, str, str]] = []
    for key in PACKAGE_DIGEST_FIELDS:
        value = str(receipt.get(key) or "")
        if value:
            found.append((f"{origin}.{key}", "package", value))
    for key in CONTENT_DIGEST_FIELDS:
        value = str(receipt.get(key) or "")
        if value:
            found.append((f"{origin}.{key}", "content", value))
    return found


def _receipt_content_digest(
    receipt_id: str, reference: Reference, directory: Path
) -> list[tuple[str, str, str]]:
    """从回执档案（调用方登记清单 / 台账回执 / 交付目录 receipts.json）取该回执登记的全部摘要。"""
    for receipt in _receipt_candidates(reference):
        if str(receipt.get("receipt_id") or "") == receipt_id:
            return receipt_digests(receipt, "调用方登记的回执清单")
    reader = getattr(reference, "receipt_rows", None)
    if callable(reader):
        rows = reader()
        if isinstance(rows, list):
            for item in rows:
                if isinstance(item, dict) and str(item.get("receipt_id") or "") == receipt_id:
                    return receipt_digests(item, "台账回执")
    for name in ("receipts.json", "receipt.json"):
        path = directory / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and str(item.get("receipt_id") or "") == receipt_id:
                return receipt_digests(item, path.name)
    return []


def _resolve_receipt_batch(
    receipt_id: str,
    package: gate.DeliveryPackage,
    reference: Reference,
    directory: Path,
) -> tuple[str | None, str] | None:
    """判断回执 ID 里的批次：回执档案 > 交付目录内回执 > 调用方登记的回执清单。

    找不到任何证据时返回 None（不凭空判定，由“缺少回执内容指纹”那条兜底）。
    """
    for receipt in _receipt_candidates(reference):
        if str(receipt.get("receipt_id") or "") == receipt_id:
            return str(receipt.get("batch_id") or "") or None, "调用方登记的回执清单"
    for name in ("receipts.json", "receipt.json"):
        path = directory / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        records = data if isinstance(data, list) else [data]
        for item in records:
            if isinstance(item, dict) and str(item.get("receipt_id") or "") == receipt_id:
                return str(item.get("batch_id") or "") or None, str(path.name)
    if (
        package.manifest.get("batch_id") is not None
        and str(package.manifest.get("batch_id")) == receipt_id
    ):
        return receipt_id, "manifest.batch_id"
    return None


def _partial_content_problem(package: gate.DeliveryPackage) -> str | None:
    """行级内容指纹：同一题在四份 JSONL 里的 content_sha256 必须一致。

    只看文件级 SHA256 不够：改了正文再重算文件哈希，文件级能对上。
    平台发布包 ``audited_rows`` 登记的是逐行字节 SHA256（不是 semantic_sha256），门禁自己已有
    semantic_sha256 复算与 ``content_images_sha256`` 绑定；这里不按错口径重复复算，
    只核对四份 JSONL 的行内指纹一致，避免制造误报（87788）。
    """
    per_file = {
        name: {
            str(row.get("unit_id")): str(row.get("content_sha256") or "")
            for row in package.tables.get(name, [])
        }
        for name in CONTENT_NAMES
        if name.endswith(".jsonl")
    }
    base = per_file.get("questions.jsonl", {})
    bad = [
        uid
        for uid, digest in base.items()
        if any(rows.get(uid, digest) != digest for rows in per_file.values() if uid in rows)
    ]
    if bad:
        return f"同一题在四份 JSONL 的内容指纹不一致：{sorted(set(bad))[:5]}"
    return None


def _read(result: Reconciliation, target: Path) -> gate.DeliveryPackage | None:
    if not target.is_dir():
        result.add("实物文件", "missing", f"{target} 不存在", basis="v1.3 §7.4")
        return None
    try:
        package = gate.read_delivery_package(target)
    except (gate.EvidenceUnavailable, gate.EvidenceConflict, ValueError) as error:
        result.add("实物文件", "failed", str(error), basis="v1.3 §7.4")
        return None
    return package


def _check_files(result: Reconciliation, target: Path, package: gate.DeliveryPackage) -> None:
    problems = []
    actual = {path.name for path in target.iterdir() if path.is_file()}
    registered = set(package.manifest.get("files") or {})
    registered.add("manifest.json")
    extra = sorted(actual - registered - {gate.PACKAGE_MANIFEST_NAME})
    missing = sorted(registered - actual)
    if extra:
        problems.append(f"多余文件 {extra}")
    if missing:
        problems.append(f"缺少文件 {missing}")
    mismatched = [name for name in package.files if _sha(target / name) != package.files[name]]
    if mismatched:
        problems.append(f"SHA256 与 manifest 不符 {mismatched}")
    if problems:
        result.add(
            "实物文件", "failed", "；".join(problems), basis="tools/manifest_tool.py + v1.3 §7.4"
        )
        return
    result.add(
        "实物文件",
        "passed",
        f"{len(package.files)} 个文件的实际 SHA256 与 manifest 登记一致",
        basis="tools/manifest_tool.py + v1.3 §7.4",
    )


def _check_unique(result: Reconciliation, package: gate.DeliveryPackage) -> None:
    per_file = {name: len(set(package.unit_ids(name))) for name in gate.DELIVERY_JSONL}
    rows = {name: len(package.unit_ids(name)) for name in gate.DELIVERY_JSONL}
    manifest_count = package.manifest.get("unit_count")
    sets = {name: set(package.unit_ids(name)) for name in gate.DELIVERY_JSONL}
    same_sets = all(value == sets["questions.jsonl"] for value in sets.values())
    distinct = set(per_file.values())
    unique = next(iter(distinct)) if len(distinct) == 1 and same_sets else None
    result.facts["unique_units"] = unique
    result.facts["rows_per_file"] = rows
    if unique == 0:
        result.add(
            "唯一题数", "failed", "交付包 0 题：空题集不能判通过", basis="按唯一 unit_id 计数"
        )
    elif unique is None:
        result.add(
            "唯一题数",
            "failed",
            f"各文件不同 unit_id 数不一致：{per_file}",
            basis="按唯一 unit_id 计数",
        )
    elif manifest_count is not None and int(manifest_count) != unique:
        result.add(
            "唯一题数",
            "failed",
            f"manifest.unit_count={manifest_count} 与实际 {unique} 不符",
            basis="按唯一 unit_id 计数",
        )
    elif any(count != rows[name] for name, count in per_file.items()):
        result.add(
            "唯一题数",
            "failed",
            f"文件内 unit_id 重复：行数 {rows} / 不同 {per_file}",
            basis="按唯一 unit_id 计数",
        )
    else:
        result.add(
            "唯一题数",
            "passed",
            f"{unique} 个唯一 unit_id，四份 JSONL 集合相同（行数不相加）",
            basis="按唯一 unit_id 计数",
        )


def _check_datasets(
    result: Reconciliation,
    ids: list[str],
    *,
    quotas: dict[str, int] | None,
    plan: dict[str, int] | None,
) -> None:
    """各集数量：配额是**上限**（覆盖本批交付的数据集即可，不要求别的集也有配额），
    计划是**逐集数量**。配额或计划一个都没给（含空表）→ 未对账，不能判通过（87792 F5）。"""
    by_dataset: dict[str, int] = {}
    for uid in ids:
        name = _dataset_of(uid)
        by_dataset[name or "未识别"] = by_dataset.get(name or "未识别", 0) + 1
    result.facts["by_dataset"] = by_dataset
    unknown = [uid for uid in ids if _dataset_of(uid) is None]
    if unknown:
        result.add(
            "各集数量", "failed", f"无法识别数据集的编号 {unknown[:5]}", basis="v1.3 §4.2 编号前缀"
        )
        return
    problems = []
    if plan is not None:
        mismatched = {
            name: (by_dataset.get(name, 0), want)
            for name, want in plan.items()
            if by_dataset.get(name, 0) != want
        }
        extra = sorted(set(by_dataset) - set(plan))
        if mismatched:
            problems.append(f"与计划不符（实际, 计划）：{mismatched}")
        if extra:
            problems.append(f"计划外数据集 {extra}")
    # 87815：quotas=None（根本没给）与 quotas={{}}（显式空表）必须区分
    quotas_given = quotas is not None
    if quotas:
        # 配额表是上限：本批交付的每个数据集都要有配额（别的集有没有配额不影响本批）
        uncovered = sorted(name for name in by_dataset if name not in quotas or quotas[name] <= 0)
        if uncovered:
            problems.append(
                f"配额未覆盖本批交付的数据集：交付 {sorted(by_dataset)}，缺 {uncovered} 的配额"
            )
        over = {
            name: (count, quotas[name])
            for name, count in by_dataset.items()
            if name in quotas and count > quotas[name]
        }
        if over:
            problems.append(f"超出配额（实际, 上限）：{over}")
    if problems:
        result.add("各集数量", "failed", "；".join(problems), basis="配额文件 datasets[].units")
        return
    scope = []
    if plan is not None:
        scope.append("与计划逐集一致")
    if quotas:
        scope.append("本批数据集均有配额且未超上限")
    if scope:
        result.add("各集数量", "passed", "、".join(scope), basis="配额文件 datasets[].units")
    if not quotas_given:
        # 完全没给配额：不设“配额覆盖”项，按计划对账的结果单独成立（87815 F5）
        if not scope:
            result.add(
                "各集数量",
                "not_applicable",
                "未提供配额或计划，无法对账",
                basis="配额文件 datasets[].units",
            )
        return
    # 显式传了配额表（含空表）：配额覆盖必须对账（空表 → missing，整体不能 passed）
    result.add(
        "配额覆盖",
        "passed" if quotas else "missing",
        "本批数据集均有配额且未超上限" if quotas else "显式传入的配额为空表，配额覆盖未对账",
        basis="配额文件 datasets[].units",
    )


def _check_reference(
    result: Reconciliation,
    package: gate.DeliveryPackage,
    reference: Reference | None,
    ledger: LedgerFacts | None,
) -> None:
    """审核引用：必须是完整的生效登记；给了台账就必须核到同一批次同一内容的正式事实。"""
    if reference is None:
        result.add(
            "审核引用", "missing", "未提供审核引用（生效登记/回执），不能核对", basis="S5 回执登记"
        )
        return
    manifest = package.manifest
    report = package.validation_report
    problems = []
    pairs = (
        ("batch_id", reference.batch_id, manifest.get("batch_id")),
        ("dataset", reference.dataset, manifest.get("dataset")),
        ("version", reference.version, manifest.get("version")),
        ("strategy", reference.strategy, manifest.get("strategy")),
        ("strategy_version", reference.strategy_version, manifest.get("strategy_version")),
    )
    for name, expected, actual in pairs:
        if expected is not None and str(expected) != str(actual):
            problems.append(f"{name}：交付 {actual!r} / 引用 {expected!r}")
    if reference.batch_id is not None and str(report.get("batch_id")) != reference.batch_id:
        problems.append(f"validation_report.batch_id={report.get('batch_id')!r} 与引用不符")
    # 空证据不算引用：批次与回执引用必须同时给出，回执必须是 <证据ID>:<64 位 SHA256>
    missing = [name for name in ("batch_id", "review_reference") if not getattr(reference, name)]
    if missing:
        problems.append(f"审核引用不完整，缺 {missing}")
    elif REFERENCE_RE.match(str(reference.review_reference)) is None:
        problems.append(f"回执引用 {reference.review_reference!r} 不是 <证据ID>:<64 位SHA256> 形式")
    elif RECEIPT_ID_RE.match(str(reference.review_reference)) is None:
        problems.append(
            f"回执引用 {reference.review_reference!r} 格式合法但不是 S5 回执形式"
            "（S5-<批次>-<12 位十六进制>:<64 位SHA256>）"
        )
    actual_digest = _content_digest_raw(package, Path(result.directory))
    actual_package = package_digest_sha256(Path(result.directory))
    # 调用方直接给的摘要与回执档案里的摘要都要参与比对（87792 F4：档案摘要比对漏了）
    # 口径分开：package_sha256 用门禁包摘要（六文件→字节），其余用四份 JSONL+报告字节指纹
    digests: list[tuple[str, str, str]] = [
        ("调用方引用", "content", str(value))
        for value in (reference.content_sha256, reference.content_digest, reference.archive_sha256)
        if value
    ]
    if reference.package_sha256:
        digests.append(("调用方引用.package_sha256", "package", str(reference.package_sha256)))
    receipt_head = str(reference.review_reference or "").split(":", 1)[0]
    if ":" in str(reference.review_reference or ""):
        found = _receipt_content_digest(receipt_head, reference, Path(result.directory))
        for origin, kind, value in found:
            digests.append((f"回执档案（{origin}）", kind, value))
        if found:
            result.facts["receipt_content_digest_source"] = [item[0] for item in found]
    if not digests:
        # 没有外部摘要就没有“审核对象绑定”，不能判通过（87788 F4）
        unknown = (
            "回执内容指纹未知：未提供 content_sha256，也没有回执档案可读取 package_sha256"
            if RECEIPT_ID_RE.match(str(reference.review_reference)) is not None
            else "缺少回执内容指纹（content_sha256）：无法确认当前交付就是审核过的那一份，"
            f"当前交付指纹为 {actual_digest}，请按回执登记值提供后重跑"
        )
        problems.append(unknown)
    for source, kind, expected_digest in digests:
        actual = actual_package if kind == "package" else actual_digest
        if expected_digest != actual:
            label = "交付包摘要" if kind == "package" else "内容指纹"
            problems.append(
                f"审核对象不一致（{source}）：回执登记的{label} "
                f"{expected_digest[:16]}… ≠ 当前交付 {actual[:16]}…"
                "（正文改动后重算文件哈希也算不一致）"
            )
    # 回执 ID 本身必须属于本批次（防“批次字段对、回执是别批的”，87788 F4）
    if reference.batch_id is not None and ":" in str(reference.review_reference or ""):
        # 先按回执档案找真实批次；找不到再退回“回执 ID 形状”：S5-<批次>-<12 位>
        receipt_head = str(reference.review_reference).split(":", 1)[0]
        resolved = _resolve_receipt_batch(receipt_head, package, reference, Path(result.directory))
        if resolved is None:
            shaped = receipt_head[len(RECEIPT_PREFIX) :]
            if len(shaped) > 13 and shaped[-13] == "-":
                shaped = shaped[:-13]
            if sr.BATCH_ID_RE.match(shaped):
                resolved = (shaped, "回执 ID 形状")
        archive_batch = None
        for receipt in _receipt_candidates(reference):
            if str(receipt.get("receipt_id") or "") == receipt_head:
                archive_batch = str(receipt.get("batch_id") or "") or None
        if archive_batch is not None and archive_batch != reference.batch_id:
            resolved = (archive_batch, "回执档案")
        if resolved is not None and resolved[0] is not None and resolved[0] != reference.batch_id:
            problems.append(
                f"回执指向另一批 {resolved[0]!r}（引用批次 {reference.batch_id!r}，依据：{resolved[1]}）"
            )
    if problems:
        result.add("审核引用", "failed", "；".join(problems), basis="S5 回执登记")
        return
    if ledger is not None:
        if not reference.ledger_sha256:
            result.add(
                "审核引用",
                "missing",
                "给了台账但未提供该批次的台账指纹，未核对台账事实",
                basis="台账 ledger_fact",
            )
            return
        problem = _ledger_problem(package, reference, ledger, Path(result.directory))
        if problem is not None:
            result.add("审核引用", "failed", problem, basis="台账 ledger_fact")
            return
    result.add(
        "审核引用",
        "passed",
        "批次/数据集/版本/策略与引用一致，回执格式有效"
        + ("，台账为同批次同内容的正式放行事实" if ledger else ""),
        basis="S5 回执登记",
    )


def _ledger_batch_row(ledger: LedgerFacts, batch_sha256: str) -> dict[str, Any]:
    """台账行内可选字段（package_sha256 / files）：读取接口没带时再单独按列读。"""
    reader = getattr(ledger, "batch_row", None)
    if callable(reader):
        row = reader(batch_sha256)
        if isinstance(row, dict):
            return row
    return {}


def _ledger_problem(
    package: gate.DeliveryPackage,
    reference: Reference,
    ledger: LedgerFacts,
    directory: Path | None = None,
) -> str | None:
    """台账事实必须：存在、released、official、同一 batch_id、单元编号与内容指纹与交付一致。

    台账若登记了 ``package_sha256`` / 冻结文件指纹，也按门禁口径与当前交付逐一比对（87806 F4）。
    """
    fact = ledger.ledger_fact(str(reference.ledger_sha256))
    if fact is None:
        return "台账中没有该指纹的批次事实"
    extra = _ledger_batch_row(ledger, str(reference.ledger_sha256))
    frozen = extra.get("files")
    if extra.get("package_sha256"):
        expected_package = str(extra["package_sha256"])
        actual_package = (
            package_digest_sha256(directory)
            if directory is not None
            else package_digest_from_frozen(
                {str(name): str(v) for name, v in (frozen or {}).items()}
            )
        )
        if expected_package != actual_package:
            return f"台账登记的交付包摘要 {expected_package[:16]}… 与当前交付 {actual_package[:16]}… 不一致"
    if isinstance(frozen, dict) and frozen and directory is not None:
        actual_files = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in Path(directory).iterdir()
            if path.is_file()
        }
        changed = sorted(
            str(name)
            for name, digest in frozen.items()
            if actual_files.get(str(name)) != str(digest)
        )
        if changed:
            return f"台账冻结的文件指纹与当前交付不一致：{changed[:5]}"
    if fact.get("state") != "released" or fact.get("mode") != "official":
        return f"台账事实为 state={fact.get('state')} mode={fact.get('mode')}，不是正式放行"
    if reference.batch_id is not None and str(fact.get("batch_id")) != reference.batch_id:
        return f"台账事实属于另一批次 {fact.get('batch_id')!r}（引用为 {reference.batch_id!r}）"
    # 87788：台账的取数接口只保证 批次/状态/模式/数据集/版本/单元，不保证策略字段；
    # 策略与策略版本以门禁回执（reference）为准，台账确有这两个字段时才比对，缺失不算不一致。
    pairs = (
        ("数据集", reference.dataset, fact.get("dataset"), True),
        ("版本", reference.version, fact.get("version"), True),
        ("策略", reference.strategy, fact.get("strategy"), False),
        ("策略版本", reference.strategy_version, fact.get("strategy_version"), False),
    )
    for label, expected_value, actual_value, required in pairs:
        if expected_value is None:
            continue
        if actual_value in (None, ""):
            if required:
                return f"台账事实缺少{label}（引用为 {expected_value!r}）"
            continue
        if str(actual_value) != str(expected_value):
            return f"台账事实的{label} {actual_value!r} 与引用 {expected_value!r} 不一致"
    actual = {
        (str(item.get("unit_id")), str(item.get("content_sha256")))
        for item in fact.get("units") or []
    }
    expected = {
        (str(row.get("unit_id")), str(row.get("content_sha256")))
        for row in package.tables["questions.jsonl"]
    }
    if actual != expected:
        only_fact = sorted(actual - expected)[:3]
        only_delivery = sorted(expected - actual)[:3]
        return (
            "台账单元与交付内容不一致"
            f"（台账多出 {only_fact or '无'}，交付多出 {only_delivery or '无'}）"
        )
    return None


def to_json(result: Reconciliation) -> str:
    return json.dumps(result.as_dict(), ensure_ascii=False, indent=2)
