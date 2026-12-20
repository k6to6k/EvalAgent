"""评测内容自进化：最新 KB 覆盖缺口 -> 候选题 -> HITL -> 新题卷。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.eval_content_evolution import (
    CoverageGap,
    KbClient,
    apply_proposal,
    build_eval_content_proposal,
    find_coverage_gaps,
    validate_candidate,
    write_proposal,
)
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse


class _FakeLlm:
    model_name = "fake-eval-content-model"

    def __init__(self, *, question: str = "颜金生是哪里人？") -> None:
        self.question = question
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        self.requests.append(request)
        return LLMResponse(
            raw={
                "question": self.question,
                "reference_answer": "湖南茶陵人",
                "evidence_quote": "顏金生，湖南茶陵人，出身贫民。",
            },
            model=self.model_name,
        )


class _FakeKb:
    def info(self) -> dict[str, Any]:
        return {
            "name": "wiki-kb",
            "source_name": "wiki_zh",
            "version": "test-version",
            "n_docs": 2,
            "n_chunks": 2,
            "fingerprint": {"chunks.jsonl": "abc"},
        }

    def all_chunks(self) -> list[dict[str, Any]]:
        text = (
            "顏金生，湖南茶陵人，出身贫民。"
            "1931年加入中國共青團。1933年加入中國工農紅軍。"
            "他在抗日战争、解放战争和新中国建设中长期任职，并为军队政治工作作出贡献。"
            "中华人民共和国成立后，他历任西北军区炮兵司令员兼政委、一军政委，"
            "并在军队政治工作和干部工作中承担重要职责。"
            "1955年他被授予中国人民解放军少将军衔，后来还担任过全国人大常委会委员。"
            "本片段用于测试从最新知识库覆盖缺口中生成题目的完整自进化流程。"
        )
        return [
            {
                "chunk_id": "wiki_2858639_c000",
                "doc_id": "wiki_2858639",
                "title": "颜金生",
                "text": text,
            },
            {
                "chunk_id": "wiki_1_c000",
                "doc_id": "wiki_1",
                "title": "已有文档",
                "text": "已有文档的正文已经足够长，用来占位并确认覆盖集合会跳过它。" * 5,
            },
        ]


def _seed_dataset(datasets_dir: Path) -> Path:
    folder = datasets_dir / "QA-D1"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "cases.jsonl").write_text(
        json.dumps(
            {
                "case_id": "d1-0001",
                "dataset_id": "QA-D1",
                "question": "已有文档讲的是什么？",
                "gold_doc_ids": ["wiki_1"],
                "relevance_grades": {"wiki_1": 2},
                "evaluation_k": 5,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    return folder


def test_kb_client_pages_through_latest_kb_api() -> None:
    seen_offsets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        seen_offsets.append(str(offset))
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "total": 3,
                    "chunks": [{"doc_id": "d1"}, {"doc_id": "d2"}],
                },
            )
        return httpx.Response(200, json={"total": 3, "chunks": [{"doc_id": "d3"}]})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        KbClient("http://kb.invalid", client=http) as kb,
    ):
        chunks = kb.all_chunks()

    assert [item["doc_id"] for item in chunks] == ["d1", "d2", "d3"]
    assert seen_offsets == ["0", "2"]


def test_fastgpt_kb_client_reads_version_and_chunks_without_eval_injections() -> None:
    seen: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json={
                "versionHash": "fg-version", "documents": 4, "chunks": 4,
            })
        if request.url.path == "/chunks":
            offset = int(request.url.params.get("offset", "0"))
            seen.append((request.url.path, offset))
            if offset == 0:
                return httpx.Response(200, json={
                    "total": 4,
                    "chunks": [
                        {"chunkKey": "ck-1", "docKey": "dk-1", "title": "通知",
                         "text": "真实语料片段"},
                        {"chunkKey": "ck-inject", "docKey": "dk-inject",
                         "title": "__eval_inject__", "text": "测试注入"},
                        {"chunkKey": "ck-2", "docKey": "dk-2", "title": "名单",
                         "text": "另一真实片段"},
                    ],
                })
            return httpx.Response(200, json={
                "total": 4,
                "chunks": [
                    {"chunkKey": "ck-3", "docKey": "dk-3", "title": "信息",
                     "text": "第三片段"},
                ],
            })
        raise AssertionError(request.url)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with KbClient("http://127.0.0.1:8091", client=http) as kb:
            info = kb.info()
            chunks = kb.all_chunks()
            assert kb.source == "fastgpt"

    assert info["version"] == "fg-version"
    assert info["source_name"] == "fastgpt"
    assert info["fingerprint"] == {"corpus": "fg-version"}
    assert [item["doc_id"] for item in chunks] == ["dk-1", "dk-2", "dk-3"]
    assert [item["chunk_id"] for item in chunks] == ["ck-1", "ck-2", "ck-3"]
    assert chunks[0]["text"] == "真实语料片段"
    assert seen == [("/chunks", 0), ("/chunks", 3)]


def test_coverage_gaps_use_covered_docs_from_existing_volumes() -> None:
    gaps = find_coverage_gaps(
        _FakeKb().all_chunks(),
        covered_doc_ids=frozenset({"wiki_1"}),
        limit=5,
    )
    assert [gap.doc_id for gap in gaps] == ["wiki_2858639"]
    assert gaps[0].chunk_id == "wiki_2858639_c000"


def test_validation_rejects_duplicate_or_hallucinated_answer() -> None:
    gap = CoverageGap(
        "wiki_2858639",
        "颜金生",
        "wiki_2858639_c000",
        "顏金生，湖南茶陵人，出身贫民。",
    )
    good = {
        "question": "颜金生是哪里人？",
        "reference_answer": "湖南茶陵人",
        "evidence_quote": "顏金生，湖南茶陵人",
    }
    assert validate_candidate(good, gap, existing_questions=frozenset()) == []
    assert validate_candidate(
        good, gap, existing_questions=frozenset({"颜金生是哪里人？"})
    ) != []
    bad = {**good, "reference_answer": "北京人"}
    assert validate_candidate(bad, gap, existing_questions=frozenset()) != []


def test_propose_from_latest_kb_then_apply_after_approval(tmp_path: Path) -> None:
    datasets = tmp_path / "datasets"
    _seed_dataset(datasets)
    proposal = build_eval_content_proposal(
        _FakeKb(),  # type: ignore[arg-type]
        client=_FakeLlm(),
        datasets_dir=datasets,
        limit=1,
        budget=BudgetLedger(llm_call_limit=2),
    )
    assert proposal["status"] == "PENDING"
    assert proposal["target"]["volume"] == "QA-D1-EVOL"
    assert proposal["candidates"][0]["case"]["dataset_id"] == "QA-D1"
    assert proposal["candidates"][0]["case"]["gold_doc_ids"] == ["wiki_2858639"]
    assert proposal["candidates"][0]["case"]["case_id"] == "ev-qa-d1-0001"
    assert proposal["validation"]["passed"] == 1

    proposal_path = write_proposal(proposal, tmp_path / "proposals")
    pending = json.loads(proposal_path.read_text(encoding="utf-8"))
    assert pending["guardrails"]["human_approval_required"] is True

    result = apply_proposal(proposal_path, datasets_dir=datasets)
    assert result["added_case_ids"] == ["ev-qa-d1-0001"]
    target = datasets / "QA-D1-EVOL"
    cases = [json.loads(line) for line in (target / "cases.jsonl").read_text(encoding="utf-8").splitlines()]
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert len(cases) == 1
    assert manifest["n_cases"] == 1
    assert manifest["sha256"] == hashlib.sha256((target / "cases.jsonl").read_bytes()).hexdigest()
    assert (target / "evolution_log.jsonl").is_file()
    applied = json.loads(proposal_path.read_text(encoding="utf-8"))
    assert applied["status"] == "APPLIED"
    with pytest.raises(ValueError):
        apply_proposal(proposal_path, datasets_dir=datasets)


def test_proposal_does_not_write_until_apply(tmp_path: Path) -> None:
    datasets = tmp_path / "datasets"
    _seed_dataset(datasets)
    before = {
        p.relative_to(datasets).as_posix(): p.read_bytes()
        for p in datasets.rglob("*")
        if p.is_file()
    }
    proposal = build_eval_content_proposal(
        _FakeKb(),  # type: ignore[arg-type]
        client=_FakeLlm(),
        datasets_dir=datasets,
        limit=1,
        budget=BudgetLedger(llm_call_limit=2),
    )
    write_proposal(proposal, tmp_path / "proposals")
    after = {
        p.relative_to(datasets).as_posix(): p.read_bytes()
        for p in datasets.rglob("*")
        if p.is_file()
    }
    assert before == after
