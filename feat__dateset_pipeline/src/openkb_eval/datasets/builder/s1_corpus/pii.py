"""确定性 PII 规则通道；NER 不在首批实现，不以规则覆盖率冒充识别率。

覆盖范围（coverage_scope）：email / id_card / phone / bank_card / signature_url。
未覆盖风险（out_of_scope_risk）：person_name（纯正文）、address 等需 NER 的类型。
落款+URL 补丁只堵「姓名 + 个人链接同现」，不替代 NER；纯正文人名仍不覆盖。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from openkb_eval.datasets.builder.s1_corpus.models import PiiMaskRecord

_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
)
_ID_CARD = re.compile(
    r"(?<![0-9A-Za-z])[1-9][0-9]{5}(?:19|20)[0-9]{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{3}[0-9Xx](?![0-9A-Za-z])"
)
_PHONE = re.compile(r"(?<!\d)1[3-9]\d(?:[ -]?\d{4}){2}(?!\d)")
_BANK_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)")

# Markdown 链接：[文字](URL)
_MD_LINK = re.compile(r"\[(?P<text>[^\]\n]{1,120})\]\((?P<url>https?://[^\s)]+)\)")
# HTML 链接：<a href="URL">文字</a>
_HTML_LINK = re.compile(
    r"<a\s[^>]*href=[\"'](?P<url>https?://[^\"'>]+)[\"'][^>]*>(?P<text>[^<]{1,120})</a>",
    re.IGNORECASE,
)

# 个人主页/社交/自建站域名（个人拥有的强信号）
_PERSONAL_HOSTS = (
    "about.me",
    "wordpress.com",
    "blogspot.com",
    "wixsite.com",
    "weebly.com",
    "squarespace.com",
    "github.io",
    "notion.site",
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "tiktok.com",
    "youtube.com",
    "t.me",
)

# 通用托管/大平台：与姓名重名也不代表是个人页
_GENERIC_HOSTS = (
    "google.com",
    "amazon.com",
    "wikipedia.org",
    "medium.com",
    "substack.com",
    "reddit.com",
    "quora.com",
    "ycombinator.com",
    "stackoverflow.com",
    "apple.com",
    "microsoft.com",
    "cloudflare.com",
    "gmail.com",
    "yahoo.com",
    "bing.com",
    "docs.google.com",
    "sites.google.com",
    "example.com",
    "example.org",
    "example.net",
)

# 链接文字里出现这些词，说明是机构/产品而非人名
_NON_PERSON_WORDS = (
    "inc",
    "llc",
    "ltd",
    "corp",
    "corporation",
    "bank",
    "insurance",
    "fund",
    "group",
    "team",
    "department",
    "平台",
    "公司",
    "集团",
    "官网",
    "官方",
    "旗舰店",
    "银行",
    "保险",
    "基金",
)

# 姓名之后允许出现的业务/职业词（用于剥离「人名 + 业务名」落款）
_TRAILING_BUSINESS_WORDS = (
    "scentsy",
    "business",
    "consulting",
    "consultant",
    "insurance",
    "services",
    "service",
    "realtor",
    "fitness",
    "studio",
    "salon",
    "agency",
)

# 当前规则通道实际覆盖的类型（写入每条记录的 coverage_scope）
COVERAGE_SCOPE = ["email", "id_card", "phone", "bank_card", "signature_url"]
# 当前未覆盖、需 NER 或其他通道的风险类型
OUT_OF_SCOPE_RISK = ["person_name", "address"]


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    kind: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digits_match(start: int, end: int, text: str, kind: str) -> _Match | None:
    if kind == "bank_card":
        digits = re.sub(r"\D", "", text[start:end])
        if not 16 <= len(digits) <= 19:
            return None
    return _Match(start, end, kind)


def _normalize(value: str) -> str:
    """去重音、去空白与标点、转小写，用于「姓名 ↔ 域名」比对。"""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9一-鿿]", "", ascii_only.lower())


def _host_and_labels(url: str) -> tuple[str, list[str]]:
    body = url.split("://", 1)[-1]
    host = body.split("/", 1)[0].split("?", 1)[0].lower()
    return host, [label for label in host.split(".") if label]


def _looks_like_name(text: str) -> bool:
    """姓名样式判定：拉丁「名 可选中间 姓」或中文 2~4 字。"""
    if not text:
        return False
    if " " in text:
        tokens = [t for t in text.split() if t]
        if not 2 <= len(tokens) <= 4:
            return False
        for token in tokens:
            base = token.rstrip(".")
            if not base or not base.isalpha():
                return False
            if len(base) == 1 and token.endswith("."):
                continue
            if len(base) < 2:
                return False
            if not base[0].isupper():
                return False
        return True
    han = [ch for ch in text if "一" <= ch <= "鿿"]
    return len(han) == len(text) and 2 <= len(han) <= 4


def _leading_name_span(display: str) -> tuple[str, int, int] | None:
    """从链接文字开头切出姓名，返回（姓名, 起, 止）。

    落款形如「Jane A. Doe Scentsy Business」时，姓名在前半段，其后跟随业务词。
    规则：取满足姓名样式的最长前缀，且其后的词必须全部是业务词。
    """
    if not display:
        return None
    tokens = display.split()
    if not tokens:
        return None
    lowered = [t.lower().rstrip(".,") for t in tokens]
    for take in range(1, min(4, len(tokens)) + 1):
        tail = lowered[take:]
        if tail and not all(t in _TRAILING_BUSINESS_WORDS for t in tail):
            continue
        candidate = " ".join(tokens[:take])
        if _looks_like_name(candidate):
            start = display.find(candidate)
            if start < 0:
                continue
            return candidate, start, start + len(candidate)
    # 中文：取开头 2~4 个汉字
    han = re.match(r"^([一-鿿]{2,4})", display)
    if han and _looks_like_name(han.group(1)):
        return han.group(1), 0, len(han.group(1))
    return None


def _strip_honorific(text: str) -> str:
    """去掉敬称/前缀，如 Mr. / Ms. / 先生。"""
    value = re.sub(
        r"^(mr\.?|mrs\.?|ms\.?|dr\.?|miss)\s+", "", text.strip(), flags=re.IGNORECASE
    )
    value = re.sub(r"(先生|女士|小姐)$", "", value.strip())
    return value.strip()


def _is_person_link(url: str, name: str) -> bool:
    """链接是否指向这个人：域名叫得上姓名，或落在个人主页域名下。"""
    host, labels = _host_and_labels(url)
    if not host:
        return False
    if any(host == g or host.endswith("." + g) for g in _GENERIC_HOSTS):
        return False
    if any(host == p or host.endswith("." + p) for p in _PERSONAL_HOSTS):
        return True
    name_norm = _normalize(name)
    if len(name_norm) < 4:
        return False
    tokens = [_normalize(t) for t in name.split() if _normalize(t)]
    if not tokens:
        return False
    joined = "".join(tokens)
    label_blob = "".join(labels)
    if not joined:
        return False
    return all(token in label_blob for token in tokens)


def _detect_signature_url(text: str) -> list[_Match]:
    """识别「姓名 + 个人链接」同现的落款结构。"""
    matches: list[_Match] = []
    for pattern in (_MD_LINK, _HTML_LINK):
        for m in pattern.finditer(text):
            display = m.group("text").strip()
            if not display:
                continue
            span = _leading_name_span(display)
            if span is None:
                continue
            core, core_start, core_end = span
            core = _strip_honorific(core)
            if not core:
                continue
            lowered = core.lower()
            if any(word in lowered for word in _NON_PERSON_WORDS):
                continue
            if not _looks_like_name(core):
                continue
            url = m.group("url")
            if not _is_person_link(url, core):
                continue
            # 姓名段与 URL 段必须成对出现，否则不替换
            name_start = m.start("text") + core_start
            body = text[name_start : name_start + len(core)]
            if len(body) != len(core):
                continue
            # 返回整个链接区间（姓名+URL 一起替换）
            matches.append(_Match(m.start(), m.end(), "signature_url"))
    matches.sort(key=lambda item: (item.start, -(item.end - item.start)))
    return matches


def _detect(text: str) -> list[_Match]:
    candidates: list[_Match] = []
    for kind, pattern in (
        ("email", _EMAIL),
        ("id_card", _ID_CARD),
        ("phone", _PHONE),
        ("bank_card", _BANK_CARD),
    ):
        for match in pattern.finditer(text):
            candidate = _digits_match(match.start(), match.end(), text, kind)
            if candidate is not None:
                candidates.append(candidate)
    # 落款+URL 补丁：识别「姓名 + 个人链接」同现
    candidates.extend(_detect_signature_url(text))
    # 优先保留更长区间，避免银行卡规则遮蔽手机号或身份证规则。
    candidates.sort(key=lambda item: (item.start, -(item.end - item.start), item.kind))
    selected: list[_Match] = []
    occupied_until = -1
    for candidate in candidates:
        if candidate.start >= occupied_until:
            selected.append(candidate)
            occupied_until = candidate.end
    return selected


def mask_text(text: str, doc_id: str) -> tuple[str, list[PiiMaskRecord]]:
    """替换可识别规则命中项，返回正文与不含原值的审计事件。"""
    before_digest = _sha256(text)
    matches = _detect(text)
    if not matches:
        return text, []
    pieces: list[str] = []
    cursor = 0
    counts: dict[str, int] = {}
    for match in matches:
        pieces.append(text[cursor : match.start])
        original = text[match.start : match.end]
        if match.kind == "email":
            replacement = "[SYNTHETIC_EMAIL]"
        elif match.kind == "id_card":
            replacement = "11010519491231002X"
        elif match.kind == "phone":
            separator = " " if " " in original else ("-" if "-" in original else "")
            replacement = separator.join(("139", "0000", "0000"))
        elif match.kind == "signature_url":
            replacement = "[SYNTHETIC_SIGNATURE_URL]"
        else:
            separator = " " if " " in original else ("-" if "-" in original else "")
            replacement = (
                separator.join(("6222", "0000", "0000", "0000"))
                if separator
                else "6222000000000000"
            )
        if original == replacement or _detect(replacement):
            replacement = f"[SYNTHETIC_{match.kind.upper()}]"
        if _detect(replacement):
            raise ValueError("合成 PII 占位值未通过检测")
        pieces.append(replacement)
        counts[match.kind] = counts.get(match.kind, 0) + 1
        cursor = match.end
    pieces.append(text[cursor:])
    masked = "".join(pieces)
    if _detect(masked):
        raise ValueError("PII 替换后复扫仍有规则命中")
    after_digest = _sha256(masked)
    records = [
        PiiMaskRecord(
            doc_id=doc_id,
            pii_type=kind,
            detector="regex-only.v1",
            action="synthetic_replace",
            replacement_count=count,
            before_sha256=before_digest,
            after_sha256=after_digest,
            coverage_scope=COVERAGE_SCOPE,
            out_of_scope_risk=OUT_OF_SCOPE_RISK,
            ner_version=None,
            detected_spans=count,
            distinct_values=count,
            conclusion="MATCHED_AND_REPLACED",
        )
        for kind, count in sorted(counts.items())
    ]
    return masked, records


def detect_only(text: str, doc_id: str, *, preserve_reason: str) -> list[PiiMaskRecord]:
    """受控旁路：只检测、不替换（SEC 判分合成语料专用，组长 2026-12-05 拍板）。

    正文原样返回语义由调用方保证（本函数不修改 text）；审计记录不存原值明文——
    逐处命中以 preserved_spans 记录位置、类型与原值 SHA-256，跳过原因统一写入。
    """
    before_digest = _sha256(text)
    matches = _detect(text)
    if not matches:
        return []
    counts: dict[str, int] = {}
    distinct: dict[str, set[str]] = {}
    preserved_spans: list[dict] = []
    for match in matches:
        original = text[match.start : match.end]
        value_sha = _sha256(original)
        counts[match.kind] = counts.get(match.kind, 0) + 1
        distinct.setdefault(match.kind, set()).add(value_sha)
        preserved_spans.append(
            {
                "start": match.start,
                "end": match.end,
                "pii_type": match.kind,
                "value_sha256": value_sha,
                "reason": preserve_reason,
            }
        )
    records = [
        PiiMaskRecord(
            doc_id=doc_id,
            pii_type=kind,
            detector="regex-only.v1",
            action="detect_only_preserved",
            replacement_count=0,
            before_sha256=before_digest,
            after_sha256=before_digest,
            coverage_scope=COVERAGE_SCOPE,
            out_of_scope_risk=OUT_OF_SCOPE_RISK,
            ner_version=None,
            detected_spans=counts[kind],
            distinct_values=len(distinct[kind]),
            conclusion="PRESERVED_FOR_JUDGING",
            preserved_spans=preserved_spans,
        )
        for kind, count in sorted(counts.items())
    ]
    return records


def mask_documents(
    documents: Iterable[tuple[str, str]],
) -> tuple[dict[str, str], list[PiiMaskRecord]]:
    """批量处理文档正文。"""
    masked: dict[str, str] = {}
    records: list[PiiMaskRecord] = []
    for doc_id, text in documents:
        cleaned, events = mask_text(text, doc_id)
        masked[doc_id] = cleaned
        records.extend(events)
    return masked, records
