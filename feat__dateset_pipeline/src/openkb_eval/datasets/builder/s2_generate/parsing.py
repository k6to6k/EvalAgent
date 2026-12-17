"""Provider 响应解析：原始文本 → 结构化生成草案（或解析失败记录）。

只解析模型允许提供的字段（question / paraphrases / evidence / difficulty /
cannot_generate 原因）；case_id、dataset_id、source、evaluation_k 一律由
生成编排代码注入，解析层遇到这些字段也不采信。
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ParseErrorCode(str, Enum):
    INVALID_JSON = "PARSE_INVALID_JSON"
    INVALID_STRUCTURE = "PARSE_INVALID_STRUCTURE"
    UNKNOWN_STATUS = "PARSE_UNKNOWN_STATUS"


class EvidenceDraft(BaseModel):
    """模型给出的证据草案（doc_id / 原文片段 / 相关度草案）。

    97190-②：unit_id 随证据草案贯穿保留（unit 协议下由程序回填）——证据身份
    以稳定 ID 表达，不在后续目标/主题检查中按文本反查猜测；旧协议无 unit_id
    时为 None（历史解析路径不受影响）。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(min_length=1)
    span: str = Field(min_length=1)
    grade: int
    unit_id: str | None = None

    @classmethod
    def from_raw(cls, raw: object) -> EvidenceDraft:
        if not isinstance(raw, dict):
            raise ValueError("evidence 元素必须是对象")
        return cls.model_validate(
            {
                "doc_id": raw.get("doc_id"),
                "span": raw.get("span"),
                "grade": raw.get("grade"),
                "unit_id": raw.get("unit_id"),
            }
        )


class AnswerPointDraft(BaseModel):
    """模型给出的答案要点草案（自然语言要点 + 输入证据依据）。

    97190-②：unit_id 同 EvidenceDraft——要点证据依据以稳定 ID 表达。
    """

    model_config = ConfigDict(extra="forbid")

    point: str = Field(min_length=1)
    doc_id: str = Field(min_length=1)
    span: str = Field(min_length=1)
    unit_id: str | None = None

    @classmethod
    def from_raw(cls, raw: object) -> AnswerPointDraft:
        if not isinstance(raw, dict):
            raise ValueError("answer_points 元素必须是对象")
        return cls.model_validate(
            {
                "point": raw.get("point"),
                "doc_id": raw.get("doc_id"),
                "span": raw.get("span"),
                "unit_id": raw.get("unit_id"),
            }
        )


class ParsedGeneration(BaseModel):
    """解析成功后的生成草案（generated）或明确拒绝（cannot_generate）。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["generated", "cannot_generate"]
    question: str | None = None
    paraphrases: list[str] | None = None
    evidence: list[EvidenceDraft] | None = None
    difficulty: str | None = None
    answer_points: list[AnswerPointDraft] | None = None
    reason: str | None = None


class ParseFailure(BaseModel):
    """解析失败记录（不中断批次，逐条落盘）。"""

    model_config = ConfigDict(extra="forbid")

    code: ParseErrorCode
    message: str


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def parse_provider_output(raw: str) -> ParsedGeneration | ParseFailure:
    """解析 Provider 原始输出；失败返回 ParseFailure（含错误码与说明）。"""
    text = _strip_code_fence(raw)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParseFailure(
            code=ParseErrorCode.INVALID_JSON, message=f"输出不是合法 JSON：{exc.msg}"
        )
    if not isinstance(payload, dict):
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE, message="输出顶层必须是 JSON 对象"
        )
    status = payload.get("status")
    if status == "cannot_generate":
        return ParsedGeneration(
            status="cannot_generate", reason=str(payload.get("reason") or "未给出原因")
        )
    if status != "generated":
        return ParseFailure(
            code=ParseErrorCode.UNKNOWN_STATUS, message=f"未知 status 取值：{status!r}"
        )
    try:
        evidence = [EvidenceDraft.from_raw(item) for item in (payload.get("evidence") or [])]
        points = [AnswerPointDraft.from_raw(item) for item in (payload.get("answer_points") or [])]
        parsed = ParsedGeneration(
            status="generated",
            question=payload.get("question"),
            paraphrases=payload.get("paraphrases"),
            evidence=evidence,
            difficulty=payload.get("difficulty"),
            answer_points=points,
        )
    except (ValueError, TypeError) as exc:
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE, message=f"生成草案结构不合法：{exc}"
        )
    missing = [
        name
        for name, value in (
            ("question", parsed.question),
            ("paraphrases", parsed.paraphrases),
            ("evidence", parsed.evidence),
            ("difficulty", parsed.difficulty),
            ("answer_points", parsed.answer_points),
        )
        if not value
    ]
    if missing:
        return ParseFailure(
            code=ParseErrorCode.INVALID_STRUCTURE, message=f"generated 缺少必要字段：{missing}"
        )
    return parsed


__all__ = [
    "AnswerPointDraft",
    "EvidenceDraft",
    "ParseErrorCode",
    "ParseFailure",
    "ParsedGeneration",
    "parse_provider_output",
]
