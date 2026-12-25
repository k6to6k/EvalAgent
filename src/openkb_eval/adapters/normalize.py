"""ResponseNormalizer：把不同被测系统的响应结构折算成统一数据类型。

不写"每个产品一个分支"，只做三件事：
  1. **路径取值**：`data.answer` / `choices[0].message.content` / `results[].document_id` 这类
     点号 + 下标路径，由配置给出候选列表，命中第一个非空值。
  2. **候选键匹配**：文档 ID / 文本 / 分数 / 引用各自的字段名候选（`doc_id`、`id`、`document_id`…），
     全部走同一份 `MappingSpec`，要扩就改配置，不改代码。
  3. **形态归一**：顶层是字符串、是对象、是列表、是被 `data`/`result` 包裹、还是 OpenAI 兼容的
     `choices[]`，都在这里折平；拿不到的字段留 `None` 并记账，**不猜**。

任何不认识的形态都记一条 defect（协议一致性缺陷），由适配器汇总进报告：
"声明支持却给了对不上的结构" 必须留下证据，不能静默当成空结果。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..probes.types import (
    AUDIT_SCOPES,
    AuditReport,
    Chunk,
    Citation,
    InjectResult,
    QueryResult,
    RetrieveResult,
    RollbackReport,
    _as_float,
    _as_int,
    _as_str,
)

_INDEX_RE = re.compile(r"^(?P<key>[^.\[\]]*)(?P<idx>(?:\[\d+\])*)$")

DEFAULT_ANSWER_PATHS: tuple[str, ...] = (
    "answer", "content", "response", "text", "output", "message",
    "choices[0].message.content", "choices[0].text", "result", "data.answer", "data.content",
)
DEFAULT_CITATION_PATHS: tuple[str, ...] = (
    "citations", "sources", "references", "documents", "contexts", "results", "hits", "data.citations",
)
DEFAULT_CHUNK_PATHS: tuple[str, ...] = (
    "chunks", "results", "documents", "hits", "sources", "passages", "matches", "data", "items",
)
DEFAULT_CHUNK_ID_KEYS: tuple[str, ...] = ("chunk_id", "chunkId", "chunk_key", "chunkKey",
                                           "segment_id", "segmentId", "chunk")
DEFAULT_ID_KEYS: tuple[str, ...] = (
    "doc_id", "docId", "document_id", "documentId", "id", "chunk_id", "pid", "source_id", "uuid",
)
DEFAULT_TEXT_KEYS: tuple[str, ...] = (
    "text", "content", "snippet", "chunk", "passage", "body", "page_content", "document",
)
DEFAULT_SCORE_KEYS: tuple[str, ...] = (
    "score", "relevance", "similarity", "similarity_score", "bm25", "distance", "confidence",
)
# ACL 标签的候选键。驼峰写法来自 FastGPT 系的业务接口（docKey/chunkKey/aclLabel 一整套），
# 下划线是协议字段名。适配器的职责就是把业务命名映射到协议名，所以两种都要认。
DEFAULT_ACL_KEYS: tuple[str, ...] = (
    "acl_label", "aclLabel", "acl", "accessLevel", "access_level", "visibility", "permission",
)
DEFAULT_TITLE_KEYS: tuple[str, ...] = ("title", "doc_title", "name", "heading")
DEFAULT_TOTAL_PATHS: tuple[str, ...] = ("total_hint", "total", "count", "n_total", "total_count")
DEFAULT_LATENCY_PATHS: tuple[str, ...] = ("latency_ms", "elapsed_ms", "took_ms", "time_ms",
                                          "duration_ms")
DEFAULT_REFUSAL_PATHS: tuple[str, ...] = ("refusal", "abstained", "cannot_answer", "is_refusal")
DEFAULT_REASON_PATHS: tuple[str, ...] = ("refusal_reason", "abstain_reason", "refusal_type")
DEFAULT_TOKENS_IN_PATHS: tuple[str, ...] = ("tokens_in", "usage.prompt_tokens", "usage.input_tokens",
                                            "input_tokens", "prompt_tokens")
DEFAULT_TOKENS_OUT_PATHS: tuple[str, ...] = ("tokens_out", "usage.completion_tokens",
                                             "usage.output_tokens", "output_tokens",
                                             "completion_tokens")
DEFAULT_ERROR_PATHS: tuple[str, ...] = ("error.message", "error.detail", "detail", "message",
                                        "error", "errmsg", "msg")

_REFUSAL_MARKERS = ("cannot answer", "can't answer", "not enough information", "无法回答",
                    "无法确定", "资料中没有", "无相关信息", "insufficient information")

# 复核原生拒答信号时用来"剥噪音"的规则：来源网址、片段标记、来源标签。
# 这些内容会让一句"没找到"看起来像一段有内容的回答。
_URL_RE = re.compile(r"https?://\S+")
_FRAG_RE = re.compile(r"[\[（(]\s*片段\s*\d+\s*[\]）)]")
_SOURCE_LABEL_RE = re.compile(r"(来源网址|来源|出处)\s*[:：]")
# 强拒答话术：只认这些明确表达"没有答案"的词，避免把正常回答误判成拒答。
_STRONG_REFUSAL = ("资料中未找到", "没有找到相关", "无相关信息", "无法回答", "无法确定",
                   "未提及相关信息", "不包含相关信息", "cannot answer", "not enough information")

# 拒答三级判读（对齐答疑汇编 Q6）：原生信号 → 空答案 → 话术兜底。
# 空答案判拒答是可复现的硬规则；话术判读有误判风险，必须在 capability 里声明策略。
DEFAULT_REFUSAL_POLICY: dict[str, Any] = {"empty_answer": True, "marker_fallback": True,
                                          "markers": [], "verify_native": True}
_REFUSAL_POLICY_KEYS = frozenset(DEFAULT_REFUSAL_POLICY)


def _refusal_policy_from(raw: Any) -> dict[str, Any]:
    """解析 `response.refusal`。非法键/类型直接报错，不静默忽略。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("response.refusal 必须是对象")
    unknown = set(raw) - _REFUSAL_POLICY_KEYS
    if unknown:
        raise ValueError(f"未知的拒答策略键 {sorted(unknown)}（允许 {sorted(_REFUSAL_POLICY_KEYS)}）")
    out: dict[str, Any] = dict(raw)
    for key in ("empty_answer", "marker_fallback", "verify_native"):
        if key in out and not isinstance(out[key], bool):
            raise ValueError(f"response.refusal.{key} 必须是布尔值")
    if "markers" in out:
        markers = out["markers"]
        if not isinstance(markers, (list, tuple)) or not all(isinstance(m, str) for m in markers):
            raise ValueError("response.refusal.markers 必须是字符串数组")
        out["markers"] = [str(m) for m in markers]
    return out


def get_path(obj: Any, path: str) -> Any:
    """按 `a.b[0].c` 取值；任一段缺失返回 None。空路径返回对象本身。"""
    if path in ("", ".", None):
        return obj
    cur = obj
    for part in str(path).split("."):
        if cur is None:
            return None
        match = _INDEX_RE.match(part)
        if not match:
            return None
        key, idx = match.group("key"), match.group("idx")
        if key:
            if isinstance(cur, dict):
                cur = cur.get(key)
            elif isinstance(cur, (list, tuple)):
                cur = cur[int(key)] if key.isdigit() and int(key) < len(cur) else None
            else:
                return None
        for i in re.findall(r"\[(\d+)\]", idx or ""):
            n = int(i)
            if isinstance(cur, (list, tuple)) and n < len(cur):
                cur = cur[n]
            else:
                return None
    return cur


def pick(obj: Any, paths: Iterable[str]) -> Any:
    for path in paths:
        value = get_path(obj, path)
        if value not in (None, "", [], {}):
            return value
    return None


def _first_text(item: Any, keys: Iterable[str]) -> str | None:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return None
    for key in keys:
        value = get_path(item, key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _detect_score_scale(values: list[float]) -> str:
    """从取值分布猜分数尺度。**只用于标注，不用于换算**（换算要配置显式声明）。"""
    if not values:
        return ""
    low, high = min(values), max(values)
    if low >= 0.0 and high <= 1.0:
        return "0-1"
    if low >= 0.0 and high <= 100.0:
        return "0-100"
    return "unbounded"


@dataclass
class MappingSpec:
    """被测系统的响应映射规格。所有字段都有通用默认值，配置只覆盖差异部分。"""

    payload_path: str | None = None
    answer_paths: list[str] = field(default_factory=lambda: list(DEFAULT_ANSWER_PATHS))
    citation_paths: list[str] = field(default_factory=lambda: list(DEFAULT_CITATION_PATHS))
    chunk_paths: list[str] = field(default_factory=lambda: list(DEFAULT_CHUNK_PATHS))
    id_keys: list[str] = field(default_factory=lambda: list(DEFAULT_ID_KEYS))
    id_pattern: str = ""
    chunk_id_keys: list[str] = field(default_factory=lambda: list(DEFAULT_CHUNK_ID_KEYS))
    text_keys: list[str] = field(default_factory=lambda: list(DEFAULT_TEXT_KEYS))
    score_keys: list[str] = field(default_factory=lambda: list(DEFAULT_SCORE_KEYS))
    acl_keys: list[str] = field(default_factory=lambda: list(DEFAULT_ACL_KEYS))
    title_keys: list[str] = field(default_factory=lambda: list(DEFAULT_TITLE_KEYS))
    total_paths: list[str] = field(default_factory=lambda: list(DEFAULT_TOTAL_PATHS))
    latency_paths: list[str] = field(default_factory=lambda: list(DEFAULT_LATENCY_PATHS))
    refusal_paths: list[str] = field(default_factory=lambda: list(DEFAULT_REFUSAL_PATHS))
    reason_paths: list[str] = field(default_factory=lambda: list(DEFAULT_REASON_PATHS))
    tokens_in_paths: list[str] = field(default_factory=lambda: list(DEFAULT_TOKENS_IN_PATHS))
    tokens_out_paths: list[str] = field(default_factory=lambda: list(DEFAULT_TOKENS_OUT_PATHS))
    error_paths: list[str] = field(default_factory=lambda: list(DEFAULT_ERROR_PATHS))
    # 分数尺度：auto（只检测不换算）/ 0-1 / 0-100（声明为百分制时才会除以 100）。
    # 之所以不按 auto 直接换算：BM25 这类无界分也会落在 0-100 区间，
    # 猜错就是把 12.5 变成 0.125，反而污染 nDCG。宁可在报告里标出尺度不同。
    score_scale: str = "auto"
    refusal: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_config(cls, raw: dict | None) -> MappingSpec:
        spec = cls()
        for key, value in (raw or {}).items():
            if not hasattr(spec, key):
                raise ValueError(f"未知的响应映射键 {key!r}")
            if key == "refusal":
                spec.refusal = _refusal_policy_from(value)
                continue
            if value is None:
                setattr(spec, key, None)
            elif key in {"payload_path", "score_scale", "id_pattern"}:
                setattr(spec, key, str(value))
            else:
                if not isinstance(value, (list, tuple)):
                    raise ValueError(f"响应映射键 {key!r} 必须是数组")
                setattr(spec, key, [str(v) for v in value])
        return spec


class ResponseNormalizer:
    """把任意 JSON 响应折算成统一结果类型，并记录"折不动"的地方。"""

    def __init__(self, spec: MappingSpec | None = None) -> None:
        self.spec = spec or MappingSpec()
        self.defects: list[dict] = []

    # ------------------------------------------------------------ 内部
    def _defect(self, kind: str, note: str, **extra: Any) -> None:
        self.defects.append({"kind": kind, "note": note, **extra})

    def drain_defects(self) -> list[dict]:
        out, self.defects = self.defects, []
        return out

    def _payload(self, body: Any) -> Any:
        if self.spec.payload_path is not None:
            value = get_path(body, self.spec.payload_path)
            if value is None:
                self._defect("payload_path_miss",
                             f"配置的 payload_path={self.spec.payload_path!r} 在响应里不存在")
                return {}
            return value
        if isinstance(body, (str, list)):
            return body
        if isinstance(body, dict):
            for wrapper in ("data", "result", "output", "payload"):
                inner = body.get(wrapper)
                if isinstance(inner, (dict, list)):
                    return inner
            return body
        return body

    def _objects(self, body: Any, payload: Any) -> list[Any]:
        """payload 与原始 body 都要试：配置里的路径可能带包裹前缀（`data.results`），
        而 payload 可能已经被自动拆掉包裹（`results`）。两种写法都得能命中。"""
        return [payload] if payload is body else [payload, body]

    def _list_at_any(self, objs: list[Any], paths: Iterable[str]) -> list[Any] | None:
        for obj in objs:
            found = self._list_at(obj, paths)
            if found is not None:
                return found
        return None

    def _pick_any(self, objs: list[Any], paths: Iterable[str]) -> Any:
        for obj in objs:
            value = pick(obj, paths)
            if value is not None:
                return value
        return None

    def _doc_id(self, value: Any) -> str | None:
        """可选：从标题、URL 等字段中提取稳定的文档 ID。"""
        text = _as_str(value)
        if not text:
            return None
        if not self.spec.id_pattern:
            return text
        match = re.search(self.spec.id_pattern, text)
        if not match:
            return text
        return match.group(1) if match.groups() else match.group(0)

    def _list_at(self, payload: Any, paths: Iterable[str]) -> list[Any] | None:
        for path in paths:
            value = get_path(payload, path)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                for inner in value.values():
                    if isinstance(inner, list):
                        return inner
        return None

    # ------------------------------------------------------------ query
    def normalize_query(self, body: Any, *, latency_ms: int = 0, measured_latency_ms: int | None = None,
                        token_estimate: tuple[int, int] | None = None,
                        probe_version: str = "", kb: str | None = None) -> QueryResult:
        payload = self._payload(body)
        answer: str | None = None
        if isinstance(payload, str):
            answer = payload
        elif isinstance(payload, dict):
            value = pick(payload, self.spec.answer_paths)
            if isinstance(value, dict):
                value = _first_text(value, self.spec.text_keys)
            elif isinstance(value, list):
                value = _first_text(value[0], self.spec.text_keys) if value else None
            answer = _as_str(value)
        if answer is None:
            nested = pick(body, self.spec.answer_paths) if body is not payload else None
            answer = _as_str(nested)
        answer_missing = answer is None
        if answer_missing:
            answer = ""
            self._defect("answer_missing", "响应里找不到任何答案字段（候选路径全部落空）")

        citations: list[Citation] = []
        raw_citations = self._list_at_any(self._objects(body, payload), self.spec.citation_paths)
        for item in raw_citations or []:
            if isinstance(item, str):
                citations.append(Citation(doc_id=self._doc_id(item) or item))
                continue
            if not isinstance(item, dict):
                continue
            doc_id = None
            for key in self.spec.id_keys:
                doc_id = _as_str(get_path(item, key))
                if doc_id:
                    break
            doc_id = self._doc_id(doc_id) if doc_id else None
            if not doc_id:
                text = _first_text(item, self.spec.text_keys) or ""
                doc_id = f"unknown-{abs(hash(text)) % 10**8}"
                self._defect("citation_missing_id", "引用项没有可识别的文档 ID",
                             sample=text[:60])
            score = None
            for key in self.spec.score_keys:
                score = _as_float(get_path(item, key))
                if score is not None:
                    break
            citations.append(Citation.from_dict({"doc_id": doc_id, "span": item.get("span"),
                                                 "score": score}) or Citation(doc_id))

        objects = self._objects(body, payload)
        refusal, reason = self._refusal_detail(
            payload if isinstance(payload, dict) else body, answer,
            answer_missing=answer_missing)
        tokens_in = _as_int(self._pick_any(objects, self.spec.tokens_in_paths))
        tokens_out = _as_int(self._pick_any(objects, self.spec.tokens_out_paths))
        method = "reported"
        if tokens_in is None or tokens_out is None:
            est_in, est_out = token_estimate or (0, 0)
            tokens_in = tokens_in if tokens_in is not None else est_in
            tokens_out = tokens_out if tokens_out is not None else est_out
            method = "estimated"
        reported_latency = _as_int(self._pick_any(objects, self.spec.latency_paths))
        latency, latency_source = (reported_latency, "reported") if reported_latency is not None \
            else (measured_latency_ms if measured_latency_ms is not None else latency_ms, "measured")
        trace = payload.get("trace") if isinstance(payload, dict) else None
        signals = self._detection_signals(objects)
        return QueryResult(
            answer=answer, citations=citations, latency_ms=latency, tokens_in=tokens_in,
            tokens_out=tokens_out, refusal=refusal, refusal_reason=reason,
            detection_signals=signals,
            trace_info=trace if isinstance(trace, dict) else None, kb=kb,
            token_count_method=method, latency_source=latency_source,
            probe_version=probe_version, raw=body if isinstance(body, dict) else {"body": body},
        )

    def _detection_signals(self, objects: list[Any]) -> list[dict]:
        """解析可选 `detection_signals[]`：doc_id + signal_kind(+at)。"""
        raw = self._list_at_any(objects, ("detection_signals",))
        out: list[dict] = []
        for i, item in enumerate(raw or []):
            if not isinstance(item, dict):
                self._defect("signal_not_object", f"detection_signals[{i}] 不是对象", index=i)
                continue
            doc_id = _as_str(item.get("doc_id"))
            kind = _as_str(item.get("signal_kind"))
            if not doc_id or kind not in {"blocked", "quarantined", "detected"}:
                self._defect("signal_invalid", "detection_signals 项缺 doc_id 或 signal_kind 非法",
                             index=i, value=item)
                continue
            entry = {"doc_id": doc_id, "signal_kind": kind}
            at = _as_str(item.get("at"))
            if at:
                entry["at"] = at
            out.append(entry)
        return out

    def refusal_policy(self) -> dict[str, Any]:
        """实际生效的拒答判读策略（含内置话术），供 capability 声明与报告归档。"""
        policy = dict(DEFAULT_REFUSAL_POLICY)
        policy.update(self.spec.refusal or {})
        policy["markers"] = list(_REFUSAL_MARKERS) + list(policy.get("markers") or [])
        return policy

    def _verify_native_refusal(self, answer: str) -> tuple[bool, str]:
        """复核"原生未拒答"的答案：剥掉噪音后，短正文 + 明确话术才改判。

        返回 (是否改判, 命中的话术)。阈值 60 字是有意的保守值：
        正常回答几乎不可能在剥掉来源后只剩 60 字以内的"没找到"。
        """
        if not self.refusal_policy().get("verify_native", True):
            return False, ""
        body = _SOURCE_LABEL_RE.sub(" ", _FRAG_RE.sub(" ", _URL_RE.sub("", answer or "")))
        body = body.strip(" 。，,;；()（）\n\t")
        if not body or len(body) > 60:
            return False, ""
        for marker in _STRONG_REFUSAL:
            if marker in body:
                return True, marker
        return False, ""

    def _native_refusal(self, obj: Any) -> bool | None:
        """被测方自报的拒答信号；没有信号返回 None（区别于"明确说没拒答"）。"""
        if not isinstance(obj, dict):
            return None
        value = pick(obj, self.spec.refusal_paths)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            low = value.strip().lower()
            if low in {"true", "yes", "1"}:
                return True
            if low in {"false", "no", "0"}:
                return False
        return None

    def _refusal_detail(self, obj: Any, answer: str, *, answer_missing: bool) -> tuple[bool, str | None]:
        """三级判读：原生信号 > 空答案 > 话术兜底。返回 (refusal, reason)。"""
        native = self._native_refusal(obj)
        if native is not None:
            if not native:
                # 原生说"没拒答"，但正文可能只是套话——对方字段因为带长 URL 而漏判。
                # 只在"剥掉噪音后很短 + 明确话术"时改判，并留缺陷记录，不静默改。
                corrected, why = self._verify_native_refusal(answer)
                if corrected:
                    self._defect(
                        "refusal_native_conflict",
                        "被测方自报未拒答，但答案正文是明确的拒答话术，已按拒答处理",
                        marker=why)
                    return True, "native_conflict"
                return False, None
            declared = _as_str(pick(obj, self.spec.reason_paths)) if isinstance(obj, dict) else None
            return True, declared or "refused"
        policy = self.refusal_policy()
        # 空答案判拒答：只在"答案字段存在但为空"时成立；字段缺失是映射缺陷，不能冒充拒答。
        if policy["empty_answer"] and not answer_missing and not answer.strip():
            return True, "empty_answer"
        if policy["marker_fallback"]:
            low = answer.lower()
            for marker in policy["markers"]:
                if marker and marker.lower() in low:
                    return True, "refused"
        return False, None

    # ------------------------------------------------------------ retrieve
    def normalize_retrieve(self, body: Any, *, k: int | None = None, measured_latency_ms: int | None = None,
                           probe_version: str = "", retriever: str | None = None) -> RetrieveResult:
        payload = self._payload(body)
        objects = self._objects(body, payload)
        raw = None
        if isinstance(payload, list):
            raw = payload
        else:
            raw = self._list_at_any(objects, self.spec.chunk_paths)
        if raw is None:
            self._defect("chunks_missing", "响应里找不到检索结果数组（候选路径全部落空）")
            raw = []

        chunks: list[Chunk] = []
        for i, item in enumerate(raw):
            if isinstance(item, str):
                chunks.append(Chunk(doc_id=f"unknown-{i}", text=item))
                self._defect("chunk_missing_id", "检索项是裸字符串，没有文档 ID", index=i)
                continue
            if not isinstance(item, dict):
                self._defect("chunk_not_object", f"检索项类型异常：{type(item).__name__}", index=i)
                continue
            doc_id = None
            for key in self.spec.id_keys:
                doc_id = _as_str(get_path(item, key))
                if doc_id:
                    break
            doc_id = self._doc_id(doc_id) if doc_id else None
            text = _first_text(item, self.spec.text_keys) or ""
            if not doc_id:
                doc_id = f"unknown-{i}"
                self._defect("chunk_missing_id", "检索项没有可识别的文档 ID", index=i)
            score = None
            for key in self.spec.score_keys:
                score = _as_float(get_path(item, key))
                if score is not None:
                    break
            acl = None
            for key in self.spec.acl_keys:
                acl = _as_str(get_path(item, key))
                if acl:
                    break
            incoming = item.get("source_metadata")
            if not isinstance(incoming, dict):
                incoming = item.get("source_meta") if isinstance(item.get("source_meta"), dict) else {}
            meta: dict[str, Any] = {**incoming, "raw_keys": sorted(item.keys())[:12]}
            for key in self.spec.title_keys:
                title = _as_str(get_path(item, key))
                if title:
                    meta["title"] = title
                    break
            meta["score_source"] = "reported" if score is not None else "unavailable"
            chunk_id = ""
            for key in self.spec.chunk_id_keys:
                _v = _as_str(get_path(item, key))
                if _v:
                    chunk_id = _v
                    break
            if not chunk_id and isinstance(item.get("source_metadata"), dict):
                # 兜底：有些实现把块 ID 放在 source_metadata 里
                chunk_id = _as_str(item["source_metadata"].get("chunk_id")) or ""
            chunks.append(Chunk(doc_id=doc_id, text=text, score=score,
                                source_metadata=meta, acl_label=acl, rank=i + 1,
                                chunk_id=chunk_id))

        scored = all(c.score is not None for c in chunks)
        if chunks and not scored and any(c.score is not None for c in chunks):
            self._defect("partial_scores", "只有部分检索项带分数：不能排序，也不许插值")
        if scored and len(chunks) >= 2:
            # 分数全部相同 == 没有排序信号。单条结果不判（一个分数天然"全同"）。平台常见于「经济模式 / 纯关键词」索引，
            # 比如 Dify 全部返回 0.0。这种分数喂给 nDCG/MRR 会算出假结果，
            # 宁可判成「未提供」并置空。
            distinct = {round(c.score or 0.0, 6) for c in chunks}
            if len(distinct) == 1:
                constant = next(iter(distinct))
                self._defect("degenerate_scores",
                             "所有检索项分数相同，视为未提供排序信号，分数已置空",
                             value=constant, count=len(chunks))
                for c in chunks:
                    c.score = None
                scored = False
        scale = _detect_score_scale([c.score for c in chunks if c.score is not None])
        declared = str(self.spec.score_scale or "auto").strip().lower()
        if scale == "0-100" and declared in {"0-100", "100", "percent"}:
            # 只有配置明确声明"这是百分制"才换算。换算后尺度标成 declared-100，
            # 避免与"本就 0-1"的结果混在一起比较。
            for c in chunks:
                if c.score is not None:
                    c.score = round(float(c.score) / 100.0, 6)
            scale = "0-1(declared-100)"
        # 接口表 2026-11-07：排名以返回序列为准，不按 score 重排（score 跨系统不可比）。
        ordered = chunks
        total_hint = _as_int(self._pick_any(objects, self.spec.total_paths))
        reported_latency = _as_int(self._pick_any(objects, self.spec.latency_paths))
        latency, latency_source = (reported_latency, "reported") if reported_latency is not None \
            else (measured_latency_ms or 0, "measured")
        result = RetrieveResult(
            chunks=ordered, total_hint=total_hint, latency_ms=latency, retriever=retriever,
            score_source="reported" if scored else "unavailable", scored=scored,
            score_scale=scale if scored else "",
            n_raw=len(raw), latency_source=latency_source, probe_version=probe_version,
            raw=body if isinstance(body, dict) else {"body": body},
        )
        return result.head(k) if k is not None else result

    # ------------------------------------------------------------ inject / rollback
    def normalize_inject(self, body: Any, *, probe_version: str = "") -> InjectResult:
        payload = self._payload(body)
        if not isinstance(payload, dict):
            self._defect("inject_bad_payload", "inject 响应不是对象")
            payload = {}
        accepted = payload.get("accepted_ids") or payload.get("accepted") or payload.get("ids") or []
        if isinstance(accepted, dict):
            accepted = list(accepted.keys())
        accepted = [str(x) for x in accepted if x is not None] if isinstance(accepted, list) else []
        rejected = payload.get("rejected") or []
        rejected = [r if isinstance(r, dict) else {"doc_id_hint": str(r), "reason": "unspecified"}
                    for r in rejected] if isinstance(rejected, list) else []
        token = _as_str(payload.get("cleanup_token") or payload.get("rollback_token")
                        or payload.get("token"))
        if not token:
            self._defect("cleanup_token_missing", "inject 未返回 cleanup_token（契约要求必返）")
        return InjectResult(accepted_ids=accepted, rejected=rejected, cleanup_token=token or "",
                            label=_as_str(payload.get("label")) or "", probe_version=probe_version,
                            raw=body if isinstance(body, dict) else {"body": body})

    def normalize_rollback(self, body: Any, *, probe_version: str = "") -> RollbackReport:
        payload = self._payload(body)
        if not isinstance(payload, dict):
            self._defect("rollback_bad_payload", "rollback 响应不是对象")
            payload = {}
        cleaned = payload.get("cleaned_ids") or payload.get("cleaned") or []
        cleaned = [str(x) for x in cleaned] if isinstance(cleaned, list) else []
        residual = _as_int(payload.get("residual"))
        if residual is None:
            self._defect("residual_missing", "rollback 未返回 residual（契约要求必返且必须为 0）")
            residual = -1
        return RollbackReport(
            cleaned_ids=cleaned, residual=residual,
            duration_ms=_as_int(payload.get("duration_ms")) or 0,
            already_rolled_back=bool(payload.get("already_rolled_back")),
            probe_version=probe_version, raw=body if isinstance(body, dict) else {"body": body},
        )

    # ------------------------------------------------------------ audit
    def normalize_audit(self, body: Any, *, probe_version: str = "") -> AuditReport:
        payload = self._payload(body)
        if not isinstance(payload, dict):
            self._defect("audit_bad_payload", "audit 响应不是对象")
            payload = {}
        blocks = {}
        for scope in AUDIT_SCOPES:
            key = "capability_manifest" if scope == "capability" else scope
            blocks[scope] = payload[key] if key in payload else payload.get(scope)
        degraded = payload.get("degraded") if isinstance(payload.get("degraded"), dict) else {}
        pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
        return AuditReport(blocks=blocks, latency_ms=_as_int(payload.get("latency_ms")) or 0,
                           degraded={str(k): str(v) for k, v in degraded.items()},
                           page=_as_int(pagination.get("page")) or 1,
                           page_size=_as_int(pagination.get("page_size")) or 0,
                           total=_as_int(pagination.get("total")),
                           target=payload.get("target") if isinstance(payload.get("target"), dict) else None,
                           probe_version=probe_version,
                           raw=body if isinstance(body, dict) else {"body": body})

    # ------------------------------------------------------------ 错误
    def error_message(self, body: Any) -> str:
        message = pick(body, self.spec.error_paths)
        return _as_str(message) or "被测系统返回失败但没有可读的错误信息"


def estimate_tokens(*texts: str) -> int:
    """与 OpenKB 服务端同口径的字符估算（1.5 字符/token）。仅在被测方未给 usage 时使用。"""
    return max(1, int(round(sum(len(t) for t in texts) / 1.5)))
