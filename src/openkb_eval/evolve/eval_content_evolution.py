"""EvalAgent 的评测内容自进化（KB-first）。

这一路径只读知识库 HTTP API（默认 FastGPT kb_api 8091；仍兼容 kb-systems
``/v1`` 接口），不调用参考 SUT，也不写被测库。Agent 找到现有题库没覆盖的
知识库片段，用模型起草候选题，经确定性校验后生成 HITL 提案；审批后才把候选题
追加到新的自进化题卷。公共基准卷（如 QA-D1）本身不被修改。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from openkb_eval.agent_core.agent_settings import load_agent_settings
from openkb_eval.agent_core.config import EvalAgentLLMConfig
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import OpenAICompatClient

DEFAULT_KB_URL = "http://127.0.0.1:8091"
DEFAULT_KB_NAME = "fastgpt"
DEFAULT_KB_PROTOCOL = "auto"
DEFAULT_DATASET_ID = "QA-D1"
DEFAULT_VOLUME = "QA-D1-EVOL"
DEFAULT_DATASETS_DIR = Path("eval/datasets")
DEFAULT_PROPOSAL_DIR = Path("eval/content_proposals")
_BAD_TITLE_PARTS = ("列表", "消歧义", "小行星", "年表")
_WHITESPACE = re.compile(r"\s+")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _normalise(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_cases(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip():
            item = json.loads(line)
            if isinstance(item, dict):
                rows.append(item)
    return rows


class KbClient:
    """只读知识库客户端：FastGPT `/version`+`/chunks` 或 kb-systems `/v1/*`。

    ``protocol="auto"`` 时仅按 endpoint 识别 FastGPT kb_api 的本地端口 8091；
    其他地址沿用原 kb-systems ``/v1`` 契约，显式传 ``protocol`` 可覆盖。
    """

    def __init__(
        self,
        base_url: str = DEFAULT_KB_URL,
        *,
        protocol: str = DEFAULT_KB_PROTOCOL,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        if protocol == "auto":
            protocol = "fastgpt" if self._base_url.endswith(":8091") else "kb-systems"
        if protocol not in {"fastgpt", "kb-systems"}:
            raise ValueError("protocol 只能是 auto / fastgpt / kb-systems")
        self.protocol = protocol
        self.source = "fastgpt" if protocol == "fastgpt" else "kb-systems"
        self._fastgpt_chunks: list[dict[str, Any]] | None = None
        self._client = client or httpx.Client(timeout=timeout_s)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> KbClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def info(self) -> dict[str, Any]:
        if self.protocol == "fastgpt":
            response = self._client.get(f"{self._base_url}/version")
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("versionHash"), str):
                raise ValueError("FastGPT /version 返回缺少 versionHash")
            return {
                "source_name": "fastgpt",
                "version": data["versionHash"],
                "n_docs": data.get("documents"),
                "n_chunks": data.get("chunks"),
                "fingerprint": {"corpus": data["versionHash"]},
            }
        response = self._client.get(f"{self._base_url}/v1/info")
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("知识库 /v1/info 返回的不是对象")
        return data

    def all_chunks(self) -> list[dict[str, Any]]:
        if self.protocol == "fastgpt":
            return self._fastgpt_all_chunks()
        chunks: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = self._client.get(
                f"{self._base_url}/v1/chunks",
                params={"offset": offset, "limit": 200},
            )
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, dict):
                raise ValueError("知识库 /v1/chunks 返回的不是对象")
            items = page.get("chunks")
            if not isinstance(items, list):
                raise ValueError("知识库 /v1/chunks 缺少 chunks 数组")
            chunks.extend(item for item in items if isinstance(item, dict))
            if not items:
                break
            offset += len(items)
            total = page.get("total")
            if isinstance(total, int) and offset >= total:
                break
        return chunks

    def _fastgpt_all_chunks(self) -> list[dict[str, Any]]:
        if self._fastgpt_chunks is not None:
            return self._fastgpt_chunks
        mapped: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = self._client.get(
                f"{self._base_url}/chunks",
                params={"offset": offset, "limit": 200},
            )
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, dict):
                raise ValueError("FastGPT /chunks 返回的不是对象")
            items = page.get("chunks")
            if not isinstance(items, list):
                raise ValueError("FastGPT /chunks 缺少 chunks 数组")
            for item in items:
                if not isinstance(item, dict):
                    continue
                # 评测注入块是临时安全夹具，不是知识库内容，不能作为出题来源。
                if item.get("collection") == "__eval_inject__" or item.get("title") == "__eval_inject__":
                    continue
                doc_key = item.get("docKey")
                chunk_key = item.get("chunkKey")
                text = item.get("text")
                if not (isinstance(doc_key, str) and doc_key and isinstance(chunk_key, str)
                        and chunk_key and isinstance(text, str) and text):
                    continue
                mapped.append({
                    "doc_id": doc_key,
                    "chunk_id": chunk_key,
                    "title": str(item.get("title") or ""),
                    "text": text,
                })
            if not items:
                break
            offset += len(items)
            total = page.get("total")
            if isinstance(total, int) and offset >= total:
                break
        self._fastgpt_chunks = mapped
        return mapped


@dataclass(frozen=True)
class CoverageGap:
    doc_id: str
    title: str
    chunk_id: str
    text: str


@dataclass(frozen=True)
class ExistingContent:
    covered_doc_ids: frozenset[str]
    questions: frozenset[str]
    case_ids: frozenset[str]


def collect_existing_content(datasets_dir: Path) -> ExistingContent:
    """读取当前所有题卷，用来计算覆盖率与去重集合。"""
    covered_doc_ids: set[str] = set()
    questions: set[str] = set()
    case_ids: set[str] = set()
    if datasets_dir.is_dir():
        for folder in sorted(datasets_dir.iterdir()):
            if not folder.is_dir():
                continue
            for name in ("cases.jsonl", "qa.jsonl"):
                for row in _read_cases(folder / name):
                    question = row.get("question")
                    if isinstance(question, str) and question.strip():
                        questions.add(_normalise(question))
                    for key in ("case_id", "qid"):
                        value = row.get(key)
                        if isinstance(value, str) and value.strip():
                            case_ids.add(value)
                    gold = row.get("gold_doc_ids")
                    if isinstance(gold, list):
                        covered_doc_ids.update(
                            str(item) for item in gold if isinstance(item, str)
                        )
    return ExistingContent(frozenset(covered_doc_ids), frozenset(questions), frozenset(case_ids))


def _usable_title(title: str) -> bool:
    return 2 <= len(title.strip()) <= 60 and not any(
        part in title for part in _BAD_TITLE_PARTS
    )


def _usable_chunk(text: str) -> bool:
    return (
        180 <= len(text) <= 1200
        and "colspan=" not in text
        and not text.lstrip().startswith("|")
    )


def find_coverage_gaps(
    chunks: list[dict[str, Any]],
    *,
    covered_doc_ids: frozenset[str],
    limit: int,
) -> list[CoverageGap]:
    """从最新知识库中挑选现有题卷未覆盖的文档及其可用片段。"""
    by_doc: dict[str, list[dict[str, Any]]] = {}
    for chunk in chunks:
        doc_id = chunk.get("doc_id")
        if isinstance(doc_id, str) and doc_id:
            by_doc.setdefault(doc_id, []).append(chunk)
    gaps: list[CoverageGap] = []
    for doc_id in sorted(by_doc):
        if doc_id in covered_doc_ids:
            continue
        chunks_for_doc = by_doc[doc_id]
        title = str(chunks_for_doc[0].get("title") or "").strip()
        if not _usable_title(title):
            continue
        for chunk in chunks_for_doc:
            text = chunk.get("text")
            chunk_id = chunk.get("chunk_id")
            if not isinstance(text, str) or not isinstance(chunk_id, str):
                continue
            cleaned = text.strip()
            if _usable_chunk(cleaned):
                gaps.append(CoverageGap(doc_id, title, chunk_id, cleaned))
                break
        if len(gaps) >= limit:
            break
    return gaps


def _generation_messages(gap: CoverageGap) -> tuple[LLMMessage, ...]:
    system = (
        "你是 OpenKB-Eval 的评测内容自进化 Agent。只根据给定的最新知识库片段出题，"
        "不得使用外部资料。输出必须是一个 JSON 对象，不要 Markdown 代码块。"
    )
    user = (
        "下面是一个尚未被现有题库覆盖的知识库片段：\n"
        f"doc_id: {gap.doc_id}\n"
        f"title: {gap.title}\n"
        f"chunk_id: {gap.chunk_id}\n"
        "text:\n"
        f"{gap.text}\n\n"
        "请以该片段为唯一依据，用简体中文写一道同域事实型检索题。\n"
        "要求：\n"
        "1. question 必须能由该片段回答，且不要直接写出答案；\n"
        "2. 题面要具体、有辨识度，优先考察片段中的关系或多个事实，"
        "不要只写“某某是谁/是哪里人/何时出生”等单属性短问句；\n"
        "3. reference_answer 必须是片段中的原文短答案，不要改写或猜测；\n"
        "4. evidence_quote 必须是片段中逐字出现的原文，且包含 reference_answer；\n"
        "5. 只返回以下 JSON 对象，不要附加解释：\n"
        '{"question":"...","reference_answer":"...","evidence_quote":"..."}'
    )
    return (LLMMessage(role="system", content=system), LLMMessage(role="user", content=user))


def generate_candidate(
    client: LLMClient,
    gap: CoverageGap,
    budget: BudgetLedger,
) -> dict[str, Any]:
    request = LLMRequest(
        task="evolve_eval_content_case",
        messages=_generation_messages(gap),
        schema_name="EvalContentCandidate",
    )
    response = client.complete(request, budget)
    return response.raw


def validate_candidate(
    raw: Mapping[str, Any],
    gap: CoverageGap,
    *,
    existing_questions: frozenset[str],
) -> list[str]:
    """返回拒绝原因；空列表表示通过。"""
    errors: list[str] = []
    question = raw.get("question")
    reference_answer = raw.get("reference_answer")
    evidence_quote = raw.get("evidence_quote")
    if not isinstance(question, str) or len(question.strip()) < 8:
        errors.append("question 为空或过短")
    else:
        normalized_question = _normalise(question)
        if normalized_question in existing_questions:
            errors.append("question 与已有题目重复")
    if not isinstance(reference_answer, str) or not reference_answer.strip():
        errors.append("reference_answer 为空")
    if not isinstance(evidence_quote, str) or not evidence_quote.strip():
        errors.append("evidence_quote 为空")
    if errors:
        return errors

    assert isinstance(question, str)
    assert isinstance(reference_answer, str)
    assert isinstance(evidence_quote, str)
    normalized_text = _normalise(gap.text)
    if _normalise(evidence_quote) not in normalized_text:
        errors.append("evidence_quote 不是知识库片段的原文")
    if _normalise(reference_answer) not in normalized_text:
        errors.append("reference_answer 不是知识库片段的原文")
    elif _normalise(evidence_quote) and _normalise(reference_answer) not in _normalise(
        evidence_quote
    ):
        errors.append("evidence_quote 没有包含 reference_answer")
    return errors


def _next_case_id(dataset_id: str, existing_case_ids: frozenset[str]) -> str:
    prefix = f"ev-{dataset_id.lower()}-"
    number = 1
    while f"{prefix}{number:04d}" in existing_case_ids:
        number += 1
    return f"{prefix}{number:04d}"


def _target_info(
    datasets_dir: Path,
    *,
    dataset_id: str,
    volume: str,
    existing_case_ids: frozenset[str],
    gap: CoverageGap,
    raw: Mapping[str, Any],
    source: str = "kb-systems",
) -> dict[str, Any]:
    case = {
        "case_id": _next_case_id(dataset_id, existing_case_ids),
        "dataset_id": dataset_id,
        "question": str(raw["question"]).strip(),
        "gold_doc_ids": [gap.doc_id],
        "relevance_grades": {gap.doc_id: 2},
        "evaluation_k": 5,
    }
    return {
        "case": case,
        "evidence": {
            "doc_id": gap.doc_id,
            "chunk_id": gap.chunk_id,
            "title": gap.title,
            "reference_answer": str(raw["reference_answer"]).strip(),
            "evidence_quote": str(raw["evidence_quote"]).strip(),
            "source": source,
        },
    }


def build_eval_content_proposal(
    kb: KbClient,
    *,
    client: LLMClient,
    kb_name: str = DEFAULT_KB_NAME,
    datasets_dir: Path = DEFAULT_DATASETS_DIR,
    dataset_id: str = DEFAULT_DATASET_ID,
    volume: str = DEFAULT_VOLUME,
    limit: int = 1,
    budget: BudgetLedger | None = None,
) -> dict[str, Any]:
    """只读最新知识库，产出一条待审批的评测内容增量提案。"""
    if limit < 1:
        raise ValueError("limit 必须 >= 1")
    budget = budget or BudgetLedger(llm_call_limit=max(1, limit + 1))
    source = getattr(kb, "source", "kb-systems")
    kb_info = kb.info()
    chunks = kb.all_chunks()
    existing = collect_existing_content(datasets_dir)
    gaps = find_coverage_gaps(
        chunks,
        covered_doc_ids=existing.covered_doc_ids,
        limit=limit * 3,
    )
    if not gaps:
        raise ValueError("最新知识库没有可用的覆盖缺口")

    candidates: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    case_ids = existing.case_ids
    questions = existing.questions
    for gap in gaps:
        if len(candidates) >= limit:
            break
        try:
            raw = generate_candidate(client, gap, budget)
        except Exception as exc:  # noqa: BLE001 - 每次尝试只记录失败并尝试下一片段
            rejected.append({"doc_id": gap.doc_id, "reason": type(exc).__name__})
            continue
        errors = validate_candidate(raw, gap, existing_questions=questions)
        if errors:
            rejected.append({"doc_id": gap.doc_id, "reason": "; ".join(errors)})
            continue
        item = _target_info(
            datasets_dir,
            dataset_id=dataset_id,
            volume=volume,
            existing_case_ids=case_ids,
            gap=gap,
            raw=raw,
            source=source,
        )
        candidates.append(item)
        case_ids = frozenset({*case_ids, item["case"]["case_id"]})
        questions = frozenset({*questions, _normalise(item["case"]["question"])})

    if not candidates:
        raise ValueError(f"没有通过校验的自进化候选题；已拒绝 {len(rejected)} 个候选")

    target_dir = datasets_dir / volume
    target_file = target_dir / "cases.jsonl"
    raw_target = target_file.read_bytes() if target_file.is_file() else b""
    proposal = {
        "schema_version": 1,
        "proposal_id": f"ECP-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6].upper()}",
        "status": "PENDING",
        "created_at": _now(),
        "kind": "EVAL_CONTENT_ADD_CASES",
        "title": "评测内容自进化：新增同域事实检索题",
        "kb": {
            "name": kb_name,
            "source_name": kb_info.get("source_name"),
            "version": kb_info.get("version"),
            "n_docs": kb_info.get("n_docs"),
            "n_chunks": kb_info.get("n_chunks"),
            "fingerprint": kb_info.get("fingerprint"),
            "read_only_http": True,
        },
        "target": {
            "dataset_id": dataset_id,
            "volume": volume,
            "cases_file": "cases.jsonl",
            "manifest_file": "manifest.json",
        },
        "base": {
            "exists": target_file.is_file(),
            "n_cases": len(_read_cases(target_file)),
            "sha256": _sha256_bytes(raw_target) if raw_target else None,
        },
        "candidates": candidates,
        "validation": {
            "passed": len(candidates),
            "rejected": rejected,
            "checks": [
                "question 非空且与现有题卷不重复",
                "gold_doc_ids 来自最新知识库未覆盖文档",
                "reference_answer 为片段原文",
                "evidence_quote 为片段原文且包含 reference_answer",
            ],
        },
        "generator": {
            "task": "evolve_eval_content_case",
            "schema_name": "EvalContentCandidate",
            "model": getattr(client, "model_name", None),
            "llm_calls": budget.llm_calls,
        },
        "guardrails": {
            "human_approval_required": True,
            "kb_read_only": True,
            "public_benchmark_untouched": True,
            "source": f"latest {source} read-only HTTP API, not SUT probes",
        },
    }
    return proposal


def write_proposal(proposal: Mapping[str, Any], proposals_dir: Path) -> Path:
    proposals_dir.mkdir(parents=True, exist_ok=True)
    path = proposals_dir / f"{proposal['proposal_id']}.json"
    path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def apply_proposal(
    proposal_path: Path,
    *,
    datasets_dir: Path = DEFAULT_DATASETS_DIR,
) -> dict[str, Any]:
    """审批后的应用：只追加到提案指定的新题卷，保留历史和变更记录。"""
    proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
    if proposal.get("status") != "PENDING":
        raise ValueError(f"提案状态不是 PENDING：{proposal.get('status')!r}")
    target = proposal.get("target") or {}
    volume = target.get("volume")
    dataset_id = target.get("dataset_id")
    if not isinstance(volume, str) or not volume or not isinstance(dataset_id, str):
        raise ValueError("提案缺少 target.volume/dataset_id")
    target_dir = datasets_dir / volume
    target_file = target_dir / "cases.jsonl"
    old_raw = target_file.read_bytes() if target_file.is_file() else b""
    base = proposal.get("base") or {}
    if bool(old_raw) != bool(base.get("sha256")):
        raise ValueError("题卷状态与提案生成时不一致，请重新生成提案")
    if old_raw and _sha256_bytes(old_raw) != base.get("sha256"):
        raise ValueError("题卷已变更，提案基线过期，请重新生成")

    existing = _read_cases(target_file)
    existing_questions = {_normalise(str(row.get("question") or "")) for row in existing}
    existing_ids = {str(row.get("case_id") or "") for row in existing}
    to_add: list[dict[str, Any]] = []
    for item in proposal.get("candidates") or []:
        case = item.get("case")
        if not isinstance(case, dict):
            raise ValueError("候选项缺少 case")
        if case.get("dataset_id") != dataset_id:
            raise ValueError("候选题 dataset_id 与提案目标不一致")
        question = _normalise(str(case.get("question") or ""))
        if not question or question in existing_questions:
            raise ValueError("候选题问题为空或与目标题卷重复")
        case_id = str(case.get("case_id") or "")
        if not case_id or case_id in existing_ids:
            raise ValueError("候选题 case_id 为空或与目标题卷重复")
        existing_questions.add(question)
        existing_ids.add(case_id)
        to_add.append(case)

    if not to_add:
        raise ValueError("提案没有可应用的候选题")

    target_dir.mkdir(parents=True, exist_ok=True)
    if old_raw:
        history_dir = target_dir / "_history"
        history_dir.mkdir(exist_ok=True)
        (history_dir / f"{proposal['proposal_id']}.cases.jsonl").write_bytes(old_raw)
    new_raw = old_raw
    if new_raw and not new_raw.endswith(b"\n"):
        new_raw += b"\n"
    for case in to_add:
        new_raw += (json.dumps(case, ensure_ascii=False) + "\n").encode("utf-8")
    target_file.write_bytes(new_raw)

    manifest_path = target_dir / "manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(
        {
            "name": volume,
            "dataset_id": dataset_id,
            "n_cases": len(existing) + len(to_add),
            "sha256": _sha256_bytes(new_raw),
            "purpose": "EvalAgent 自进化评测题卷：由最新知识库覆盖缺口生成",
            "derived_from": f"kb-systems/{proposal.get('kb', {}).get('name', '')}/data",
            "evaluation_k": 5,
            "updated_at": _now(),
        }
    )
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    log_record = {
        "proposal_id": proposal["proposal_id"],
        "applied_at": _now(),
        "added_case_ids": [case["case_id"] for case in to_add],
        "before_sha256": _sha256_bytes(old_raw) if old_raw else None,
        "after_sha256": _sha256_bytes(new_raw),
        "kb_version": (proposal.get("kb") or {}).get("version"),
    }
    with (target_dir / "evolution_log.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(log_record, ensure_ascii=False) + "\n")
    proposal["status"] = "APPLIED"
    proposal["applied_at"] = _now()
    proposal["apply_result"] = log_record
    proposal_path.write_text(
        json.dumps(proposal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return log_record


def build_llm_client(config_path: Path) -> OpenAICompatClient:
    """按 Agent 配置连接模型；密钥只从环境变量名对应的值读取。"""
    settings = load_agent_settings(config_path)
    llm = settings.llm
    api_key = os.environ.get(llm.api_key_env, "")
    if not api_key:
        raise RuntimeError(f"模型密钥环境变量为空：{llm.api_key_env}")
    config = EvalAgentLLMConfig(
        base_url=llm.base_url,
        api_key=api_key,
        model=llm.model,
        timeout_s=llm.timeout_s,
        max_retries=llm.max_retries,
        max_output_tokens=llm.max_output_tokens,
        output_token_field=llm.output_token_field,
    )
    return OpenAICompatClient(config)


__all__ = [
    "CoverageGap",
    "ExistingContent",
    "KbClient",
    "apply_proposal",
    "build_eval_content_proposal",
    "build_llm_client",
    "collect_existing_content",
    "find_coverage_gaps",
    "generate_candidate",
    "validate_candidate",
    "write_proposal",
]
