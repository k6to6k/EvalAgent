"""Local CLI preflight for execution-side retrieval samples."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from unicodedata import normalize

if TYPE_CHECKING:
    from openkb_eval.engine.runner import DatasetSlice


def validate_retrieval_preflight(
    datasets: Iterable[DatasetSlice],
    document_ids: object,
) -> list[dict[str, str]]:
    """Check a local retrieval export against a supplied document-level inventory.

    Args: datasets, document_ids
    Returns: list[dict[str, str]]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: validate_retrieval_preflight(datasets, document_ids)
    """
    if (
        not isinstance(document_ids, list)
        or not document_ids
        or any(not isinstance(doc, str) or not doc.strip() for doc in document_ids)
    ):
        raise ValueError("Expected a non-empty document ID list")
    inventory = set(document_ids)
    if len(inventory) != len(document_ids):
        raise ValueError("Document IDs must be unique")

    issues: list[dict[str, str]] = []
    found_dataset = False
    for dataset in datasets:
        if dataset.dataset_id not in {"QA-D1", "QA-D2", "QA-D3", "QA-D7"}:
            continue
        found_dataset = True
        seen_questions: set[str] = set()
        for case in dataset.cases:
            errors = []
            question = " ".join(normalize("NFKC", case.question).casefold().split())
            if not question or question in seen_questions:
                errors.append("empty_or_duplicate_question")
            seen_questions.add(question)

            gold = set(case.gold_doc_ids)
            if not gold or len(gold) != len(case.gold_doc_ids):
                errors.append("empty_or_duplicate_gold")
            if not gold <= inventory:
                errors.append("unresolved_gold_reference")
            grades = case.relevance_grades
            if set(grades) != gold or any(
                type(grade) is not int or grade not in {2, 3} for grade in grades.values()
            ):
                errors.append("invalid_gold_grades")
            if case.ranking_annotations and gold.intersection(case.ranking_annotations):
                errors.append("ranking_overlaps_gold")
            issues.extend(
                {"dataset_id": dataset.dataset_id, "case_id": case.case_id, "code": error}
                for error in errors
            )
    if not found_dataset:
        issues.append({"dataset_id": "", "case_id": "", "code": "no_retrieval_datasets"})
    return issues
