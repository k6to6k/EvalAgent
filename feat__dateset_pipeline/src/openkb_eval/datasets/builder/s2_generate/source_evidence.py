"""QA-D1: keep full source blocks for audit, short verbatim quotes for review."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SOURCE_FILE = "source_chunks.jsonl"
# S2 review guard only. Never truncate a clause or change the S3 evidence window.
QUOTE_REVIEW_CHARS = 240
SourceIndex = dict[tuple[str, str], tuple[str, str]]


def _key(item: Mapping[str, Any]) -> tuple[str, str]:
    doc, chunk = item.get("doc_id"), item.get("chunk_id")
    if not (isinstance(doc, str) and doc.strip() and isinstance(chunk, str) and chunk.strip()):
        raise ValueError("SOURCE_CHUNK_ID_INVALID")
    return doc, chunk


def index_sources(rows: Iterable[Mapping[str, Any]]) -> SourceIndex:
    index: SourceIndex = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("SOURCE_CHUNK_INVALID")
        key = _key(row)
        if key in index:
            raise ValueError("SOURCE_CHUNK_DUPLICATE")
        text = row.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("SOURCE_CHUNK_TEXT_MISSING")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if row.get("text_sha256") != digest:
            raise ValueError("SOURCE_CHUNK_SHA_MISMATCH")
        index[key] = text, digest
    if not index:
        raise ValueError("SOURCE_CHUNKS_EMPTY")
    return index


def read_sources(stage: Path) -> SourceIndex:
    path = stage / SOURCE_FILE
    if not path.is_file() or path.is_symlink():
        raise ValueError("SOURCE_CHUNKS_MISSING: source_chunks.jsonl")
    try:
        with path.open(encoding="utf-8") as stream:
            return index_sources(json.loads(line) for line in stream if line.strip())
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("SOURCE_CHUNKS_UNREADABLE") from exc


def verified_ranges(
    traces: list[dict[str, Any]],
    sources: SourceIndex,
) -> list[tuple[tuple[str, str], int, int]]:
    ranges = []
    for i, trace in enumerate(traces, 1):
        if not isinstance(trace, Mapping):
            raise ValueError(f"SOURCE_TRACE_INVALID:trace={i}")
        key = _key(trace)
        if key not in sources:
            raise ValueError(f"SOURCE_BLOCK_NOT_FOUND:trace={i}")
        text, digest = sources[key]
        if trace.get("chunk_text_sha256") != digest:
            raise ValueError(f"SOURCE_TRACE_SHA_MISMATCH:trace={i}")
        loc = trace.get("char_range")
        if not (
            isinstance(loc, list)
            and len(loc) == 2
            and all(type(v) is int for v in loc)
            and 0 <= loc[0] < loc[1] <= len(text)
        ):
            raise ValueError(f"SOURCE_TRACE_RANGE_INVALID:trace={i}")
        start, end = loc
        if text[start:end] != trace.get("text"):
            raise ValueError(f"SOURCE_TRACE_TEXT_MISMATCH:trace={i}")
        ranges.append((key, start, end))
    return ranges


def quote_windows(traces: list[dict[str, Any]], sources: SourceIndex) -> list[tuple[str, str]]:
    """Return contiguous slices, in selection order. Never bridge omitted words or articles."""
    windows: list[tuple[tuple[str, str], int, int]] = []
    for key, start, end in verified_ranges(traces, sources):
        text, _ = sources[key]
        if windows and windows[-1][0] == key:
            _, first, last = windows[-1]
            gap = text[last:start]
            if (
                last <= start
                and end - first <= QUOTE_REVIEW_CHARS
                and not gap.strip(" \t\r\n；;，,。")
            ):
                windows[-1] = key, first, end
                continue
        windows.append((key, start, end))
    return [(key[0], sources[key][0][start:end]) for key, start, end in windows]


# Detect explicit labels only, not arbitrary prose ending in a colon. A label may
# follow a flattened Markdown bullet even when the source has no line breaks.
_LABEL = re.compile(
    r"(?:\*\*[^*\n：:。；]{1,48}\*\*|(?:^|[\n；;。]|\s[-•]\s)\s*"
    r"[\w（）()、/·-]{1,16})[：:]\s*$"
)


def validate_quote_scope(
    spans: list[dict[str, Any]],
    traces: list[dict[str, Any]],
    sources: SourceIndex,
) -> None:
    """Check the start of each quoted slice against its verified source, not answer order."""
    ranges = verified_ranges(traces, sources)
    seen: set[tuple[str, str]] = set()
    for i, span in enumerate(spans, 1):
        doc, text = span["doc_id"], span["span"]
        if (doc, text) in seen:
            raise ValueError(f"GOLD_QUOTE_DUPLICATE:span={i}")
        seen.add((doc, text))
        for key, start, end in ranges:
            if key[0] != doc:
                continue
            source = sources[key][0]
            # A merged citation can extend past the first selected range. Its
            # first character must still fall within that selected range.
            pos = source.find(text, start)
            while start <= pos < end:
                if _LABEL.search(source[:pos]):
                    raise ValueError(f"GOLD_QUOTE_SUBJECT_MISSING:span={i}")
                pos = source.find(text, pos + 1)


def compact_quotes(
    spans: list[dict[str, Any]],
    traces: list[dict[str, Any]],
    sources: SourceIndex,
) -> list[dict[str, Any]]:
    """Only merge existing 1:1 quote selections. Preserve precise locators and extra traces."""
    windows = quote_windows(traces, sources)
    if spans != [{"doc_id": t["doc_id"], "span": t["text"]} for t in traces]:
        return spans
    return [{"doc_id": doc, "span": text} for doc, text in windows]
