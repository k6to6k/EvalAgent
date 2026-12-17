"""出题管线默认入口（需求 105440；零模型调用——offline 模式）。

目标：调用方只给「题型、目标数量、预算」，正常入口自动执行备题→证据检查
→（授权后）生成后核对→最终 ZIP 复验。本轮把散落在临时脚本/显式开关/
人工提醒里的门禁接进默认路径，复用现有实现，不重写各题型质量规则。

门禁分层（105440 盘点结论，见 GATE_INVENTORY）：
- 已默认生效：run_qad3_generation 内置（预算 99433 口径/身份守卫/精确去重/
  validate_multihop 结构核对/91858 防夹带）；d3_mining 的 P1-P6 与冻结双门
  本轮起由 run_qad3_pipeline 默认调用。
- 原依赖临时脚本（本轮接入默认入口）：找链三方式扫描、独立链筛选、
  全文消融冻结、判定缓存、待审集中、S3 反馈归类、批次账本、ZIP 复验。
- 仍需人工判断（集中待审，不进自动冻结）：manual_review keep/narrow 判定、
  P1/P1b 假阳性复核（program_review）、weak:article-unreviewed 泛转致链、
  语料缺陷登记（如消保法 56(八) 缺行）。

D3 验收口径（105338/105341/105413 真实案例回归）：
  历史反例在最早能判断的环节拦住（民航四题 P1/T6 P5/T8 P6 均在冻结前
  检查层）；已接受正例（D3-0014/0015/0017）保留；105413 漏检修复链按
  缓存判定命中。D1 通用检查（103909/103948/103965 交付路径核对）由
  verify_zip_sha256sums / recompute_unit_digest 提供。
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable

from openkb_eval.datasets.builder.s2_generate.d3_mining import (
    D3_MINING_PIPELINE_VERSION,
    BridgeChain,
    RuleChainRegistry,
    freeze_specs,
    mine_explicit_reference_chains,
    mine_term_definition_chains,
    pre_freeze_checks,
)

QAD3_PIPELINE_VERSION = "s2-qad3-pipeline/1.0.0-105440"

#: 门禁盘点（105440）：layer=default（默认生效）/ wired（本轮接入）/ manual（集中待审）
GATE_INVENTORY: dict[str, dict[str, str]] = {
    "budget_check(99433)": {"layer": "default", "where": "run_qad3_generation 内置"},
    "identity_guard(99433)": {"layer": "default", "where": "run_qad3_generation 内置"},
    "exact_dedup": {"layer": "default", "where": "run_qad3_generation 内置"},
    "structure_validate_multihop": {"layer": "default", "where": "run_qad3_generation 内置"},
    "prompt_no_reference(91858)": {"layer": "default", "where": "run_qad3_generation 内置"},
    "allocated_id_scan": {"layer": "default", "where": "run_qad3_generation 内置"},
    "chain_mining_3modes": {"layer": "wired", "where": "run_qad3_pipeline 默认调用 d3_mining"},
    "independent_chain_first": {"layer": "wired", "where": "run_qad3_pipeline 独立链先行"},
    "pre_freeze_P1_P6": {"layer": "wired", "where": "run_qad3_pipeline 默认（含两侧全文消融）"},
    "freeze_double_gate": {"layer": "wired", "where": "run_qad3_pipeline 默认 freeze_specs"},
    "review_cache_invalidation": {"layer": "wired", "where": "ChainReviewCache 语料/规则指纹失效重查"},
    "manual_queue": {"layer": "wired", "where": "run_qad3_pipeline 集中待审输出"},
    "s3_feedback_ingest": {"layer": "wired", "where": "classify_s3_feedback 公共入口优先"},
    "batch_ledger": {"layer": "wired", "where": "BatchLedger 接受率/成本/复核耗时"},
    "zip_reverify": {"layer": "wired", "where": "verify_zip_sha256sums 写包后复验"},
    "batch_exec_gate(105518)": {"layer": "wired", "where": "qad3_exec_gate.BatchExecGate："
                                   "白名单/每题 1 次/整批 12 次封顶/零补试/失败暂停等放行"
                                   "（online 执行前置；S3 修订重生成另行授权）"},
    "manual_verdict_keep_narrow": {"layer": "manual", "where": "人工判定进冻结条件（不可自动化）"},
    "program_review_false_positive": {"layer": "manual", "where": "P1/P1b 假人工复核翻案（带 note）"},
    "weak_unreviewed_chains": {"layer": "manual", "where": "泛转致链逐条人工复核后归档"},
    "corpus_defect_report": {"layer": "manual", "where": "语料缺行/残缺 doc 登记与 S1 转办"},
}

# ---------------------------------------------------------------------------
# 通用层（D1/D3 共用；103909/103948/103965 交付路径核对用）
# ---------------------------------------------------------------------------


def canonical_json_digest(spec: dict[str, Any], fields: tuple[str, ...]) -> str:
    """canonical 摘要（103909/105439 同算法）：sort_keys+紧凑分隔的 sha256。"""
    payload = json.dumps({k: spec[k] for k in fields}, ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def recompute_unit_digest(unit: dict[str, Any], digest_fields: tuple[str, ...]) -> str:
    return canonical_json_digest(unit, digest_fields)


def verify_zip_sha256sums(zip_path: Path) -> list[str]:
    """SHA256SUMS 逐成员复验（三批 D1 交付件同口径）。返回不一致清单。"""
    issues: list[str] = []
    with zipfile.ZipFile(zip_path) as zf:
        if "SHA256SUMS.txt" not in zf.namelist():
            return ["缺 SHA256SUMS.txt"]
        declared: dict[str, str] = {}
        for line in zf.read("SHA256SUMS.txt").decode("utf-8").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                declared[parts[1].strip()] = parts[0]
        for name, digest in declared.items():
            if name not in zf.namelist():
                issues.append(f"SHA256SUMS 声明的成员缺失: {name}")
                continue
            actual = hashlib.sha256(zf.read(name)).hexdigest()
            if actual != digest:
                issues.append(f"sha256 不一致: {name}")
        for name in zf.namelist():
            if name not in declared and name != "SHA256SUMS.txt":
                issues.append(f"未声明的成员: {name}")
    return issues


# ---------------------------------------------------------------------------
# 语料指纹与判定缓存（已核验证据+退回原因；语料/规则版本变化失效重查）
# ---------------------------------------------------------------------------


def corpus_fingerprint(docs: dict[str, str]) -> str:
    basis = "\n".join(f"{did}:{hashlib.sha256(t.encode('utf-8')).hexdigest()[:16]}"
                      for did, t in sorted(docs.items()))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def per_doc_fingerprints(docs: dict[str, str]) -> dict[str, str]:
    """doc 级指纹（失效重查精确到链依赖的文档——仅受影响部分重查）。"""
    return {did: hashlib.sha256(t.encode("utf-8")).hexdigest()[:16]
            for did, t in docs.items()}


@dataclass
class CacheEntry:
    chain_id: str
    chain_fingerprint: str
    corpus_fp_at_review: str
    pipeline_version_at_review: str
    verdict: str                 # keep | reject | variant | pending
    reasons: list[str] = field(default_factory=list)
    evidence_spans: list[str] = field(default_factory=list)
    reviewed_at: str = ""
    dependent_docs: list[str] = field(default_factory=list)  # 链依赖的 doc_id
    dependent_doc_fps: dict[str, str] = field(default_factory=dict)  # 复核时的 doc 指纹
    stale_reason: str = ""       # 非空=已判失效待重查


class ChainReviewCache:
    """判定缓存：chain_fingerprint + 依赖 doc 指纹 + 规则版本三重失效判据。

    失效粒度=链依赖的 doc（a/b 两篇）——其他 doc 变化不影响已核验判定
    （105440：语料或规则版本变化时重查**受影响的部分**）。
    """

    def __init__(self, path: Path | None = None):
        self.path = path
        self.entries: dict[str, CacheEntry] = {}
        if path and path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            for cid, e in raw.items():
                self.entries[cid] = CacheEntry(**e)

    def save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps({k: asdict(v) for k, v in self.entries.items()},
                           ensure_ascii=False, indent=1),
                encoding="utf-8", newline="\n")

    def lookup(self, chain: BridgeChain, doc_fps: dict[str, str]) -> CacheEntry | None:
        """命中且未失效 → 返回缓存判定；链依赖 doc/规则版本变化 → 标 stale。"""
        e = self.entries.get(chain.chain_id)
        if e is None:
            return None
        if e.chain_fingerprint != chain.fingerprint():
            e.stale_reason = "链指纹变化（证据句或引用句变动）"
        elif any(e.dependent_doc_fps.get(d) != doc_fps.get(d) for d in e.dependent_docs):
            e.stale_reason = "依赖语料变化"
        elif e.pipeline_version_at_review != D3_MINING_PIPELINE_VERSION:
            e.stale_reason = "规则版本变化（d3_mining 升版）"
        return None if e.stale_reason else e

    def put(self, chain: BridgeChain, doc_fps: dict[str, str], verdict: str,
            reasons: list[str], reviewed_at: str = "") -> None:
        deps = sorted({chain.a_doc_id, chain.b_doc_id})
        self.entries[chain.chain_id] = CacheEntry(
            chain_id=chain.chain_id, chain_fingerprint=chain.fingerprint(),
            corpus_fp_at_review="per-doc",
            pipeline_version_at_review=D3_MINING_PIPELINE_VERSION,
            verdict=verdict, reasons=reasons,
            evidence_spans=[chain.a_criterion[:120], chain.b_consume[:120]],
            reviewed_at=reviewed_at,
            dependent_docs=deps,
            dependent_doc_fps={d: doc_fps.get(d, "") for d in deps})

    def stale_entries(self) -> list[CacheEntry]:
        return [e for e in self.entries.values() if e.stale_reason]


# ---------------------------------------------------------------------------
# 默认找链（三方式）与独立链先行
# ---------------------------------------------------------------------------


def mine_default_chains(docs: dict[str, str]) -> dict[str, list[BridgeChain]]:
    """默认找链三方式（105440 口径）：
    1) 明确引用——B 转致/判定引用《A》条文（mine_explicit_reference_chains，
       canonical 别名归一+被引条文存在性硬校验）；
    2) 同一业务对象或版本对齐——由 1) 的 A/B 配套核对（formal_identity：
       公布令版本、全国/地方适用、主体对齐）承载，未配套的在冻结前检查 P4 拦；
    3) 定义与后果配对——A 定义术语、B 后果条款消费（mine_term_definition_chains，
       分档体系强过滤由人工复核队列承接）。
    """
    return {"explicit_reference": mine_explicit_reference_chains(docs),
            "term_definition": mine_term_definition_chains(docs)}


def select_independent_chains(
        chains: list[BridgeChain], cache: ChainReviewCache, doc_fps: dict[str, str],
        target_n: int) -> dict[str, Any]:
    """独立链筛选先行（先看独立链够不够，再定每链几题）：
    缓存命中 keep 的链直接入选；无缓存判定的进待审队列（不自动写题）。"""
    registry = RuleChainRegistry()
    kept: list[BridgeChain] = []
    pending: list[dict[str, str]] = []
    for chain in chains:
        entry = cache.lookup(chain, doc_fps)
        raw = cache.entries.get(chain.chain_id)
        if entry is not None and entry.verdict == "keep":
            try:
                registry.register(chain)
                kept.append(chain)
            except ValueError:
                pending.append({"chain_id": chain.chain_id, "why": "链注册冲突（重复 id）"})
        elif entry is not None and entry.verdict in ("reject", "variant"):
            continue
        elif raw is not None and raw.stale_reason:
            pending.append({"chain_id": chain.chain_id,
                            "why": f"缓存判定失效待重查（{raw.stale_reason}）"})
        else:
            pending.append({"chain_id": chain.chain_id,
                            "why": "无人工判定——程序无法替代 keep 判定"})
    return {"kept": kept, "pending": pending,
            "independent_chains": registry.independent_chain_count(),
            "target_n": target_n,
            "shortfall": max(0, target_n - registry.independent_chain_count())}


# ---------------------------------------------------------------------------
# S3 反馈纳入：同类问题先修公共入口并加回归，再处理当批题
# ---------------------------------------------------------------------------


def classify_s3_feedback(review_records: list[dict[str, Any]]) -> dict[str, Any]:
    """按 finding code 聚类：≥2 个 case 同 code → common_entry（先修公共入口
    +加回归）；单例 → per_case（当批处理）。"""
    by_code: dict[str, list[str]] = defaultdict(list)
    for r in review_records:
        code = r.get("code") or (r.get("s3_finding", {}) or {}).get("code") or "UNCODED"
        by_code[code].append(r.get("case_id", "?"))
    common = {c: ids for c, ids in by_code.items() if len(ids) >= 2}
    per_case = {c: ids for c, ids in by_code.items() if len(ids) == 1}
    return {"common_entry_first": common, "per_case": per_case,
            "rule": "同类问题（同 code ≥2 case）先修公共入口并加回归，再处理当批题"}


# ---------------------------------------------------------------------------
# 批次账本：首轮送审接受率 / 每道可送审题调用成本 / 人工复核耗时
# ---------------------------------------------------------------------------


@dataclass
class BatchRecord:
    batch_id: str
    sent_to_review: int
    accepted_first_round: int
    cost_per_submittable_task: float   # 调用成本（元或 token 折算，口径登记）
    manual_review_minutes: float | None
    note: str = ""


class BatchLedger:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.records: list[BatchRecord] = []
        if path and path.exists():
            for r in json.loads(path.read_text(encoding="utf-8")):
                self.records.append(BatchRecord(**r))

    def record(self, rec: BatchRecord) -> None:
        self.records.append(rec)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps([asdict(r) for r in self.records],
                           ensure_ascii=False, indent=1),
                encoding="utf-8", newline="\n")

    def acceptance_summary(self) -> dict[str, Any]:
        total_sent = sum(r.sent_to_review for r in self.records)
        total_acc = sum(r.accepted_first_round for r in self.records)
        return {"batches": len(self.records), "sent": total_sent,
                "accepted_first_round": total_acc,
                "first_round_acceptance": round(total_acc / total_sent, 4) if total_sent else None}


# ---------------------------------------------------------------------------
# 默认入口（offline 模式：备题→证据检查→冻结规格→ZIP 复验；生成段搁置）
# ---------------------------------------------------------------------------


def run_qad3_pipeline(
    docs: dict[str, str], target_n: int, budget: int, *,
    mode: str = "offline",
    cache_path: Path | None = None, ledger_path: Path | None = None,
    out_zip: Path | None = None,
    specs_provider: Callable[[list[BridgeChain]], list[dict[str, Any]]] | None = None,
    review_records: list[dict[str, Any]] | None = None,
    record_ledger: bool = False,
    ledger_note: str = "",
) -> dict[str, Any]:
    """默认入口：调用方只给目标数量与预算。

    offline（默认）：找链→缓存判定→独立链先行→冻结前检查+双门→待审集中
    →冻结规格 ZIP（SHA256SUMS 写入并读回复验）→账本。生成段（run_qad3_
    generation）在授权后由 online 模式执行（本轮 D3 调用继续搁置）。
    specs_provider：keep 链 →题目规格的构造器（题面撰写属人工/授权环节，
    入口负责把它过完整门禁——不允许绕过）。
    """
    assert mode in ("offline", "online"), f"未知模式 {mode}"
    corpus_fp = corpus_fingerprint(docs)
    doc_fps = per_doc_fingerprints(docs)
    cache = ChainReviewCache(cache_path)
    mined = mine_default_chains(docs)
    all_chains = mined["explicit_reference"] + mined["term_definition"]
    selection = select_independent_chains(all_chains, cache, doc_fps, target_n)

    specs = specs_provider(selection["kept"]) if specs_provider else []
    frozen: dict[str, Any] = {"frozen": [], "eliminated": []}
    if specs:
        registry = RuleChainRegistry()
        for s in specs:
            chain = next((c for c in selection["kept"]
                          if c.chain_id == s.get("chain_id")), None)
            if chain:
                registry.register(chain)
        frozen = freeze_specs(specs, docs, registry)

    manual_queue = {
        "unreviewed_chains": selection["pending"],
        "stale_cache": [asdict(e) for e in cache.stale_entries()],
        "manual_gates": {k: v for k, v in GATE_INVENTORY.items() if v["layer"] == "manual"},
    }
    zip_digest = None
    zip_verify: list[str] = []
    if out_zip is not None and frozen["frozen"]:
        members = {"pipeline_report.json": json.dumps(
            {"version": QAD3_PIPELINE_VERSION, "corpus_fp": corpus_fp,
             "mining_version": D3_MINING_PIPELINE_VERSION, "target_n": target_n,
             "budget": budget, "mode": mode, "selection": {
                 "independent_chains": selection["independent_chains"],
                 "shortfall": selection["shortfall"]},
             "frozen": frozen, "manual_queue": manual_queue},
            ensure_ascii=False, indent=1)}
        out_zip.write_bytes(b"")
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            sums = ""
            for name, content in members.items():
                zf.writestr(name, content)
                sums += f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}  {name}\n"
            zf.writestr("SHA256SUMS.txt", sums)
        zip_digest = hashlib.sha256(out_zip.read_bytes()).hexdigest()
        zip_verify = verify_zip_sha256sums(out_zip)

    ledger = BatchLedger(ledger_path)
    if frozen["frozen"] and record_ledger:
        # 账本只记真实批次（授权送审）；验收/回放运行不污染账本（105440 修）
        ledger.record(BatchRecord(
            batch_id=f"offline-{corpus_fp[:8]}-{len(ledger.records) + 1}",
            sent_to_review=len(frozen["frozen"]), accepted_first_round=0,
            cost_per_submittable_task=0.0, manual_review_minutes=None,
            note=ledger_note or "离线批次：S3 接受与人工耗时待授权批次实测"))

    s3_class = classify_s3_feedback(review_records) if review_records else None
    return {"version": QAD3_PIPELINE_VERSION, "mode": mode, "corpus_fp": corpus_fp,
            "mined": {k: len(v) for k, v in mined.items()},
            "selection": selection, "frozen": frozen, "manual_queue": manual_queue,
            "zip": {"path": str(out_zip) if out_zip else None,
                    "sha256": zip_digest, "verify_issues": zip_verify},
            "s3_feedback": s3_class,
            "budget": budget, "d3_generation": "搁置（105440 口径），online 模式授权后执行"}
