"""BEIR 公共语料到 S1 授权 JSONL 的确定性转换。

只读取已通过 ``benchmarks/fetch.py`` 下载并生成 ``*.sha256.json`` 清单的本地
语料；不联网、不修改清单、不读取真实被测系统。

纪律（BEIR 公共语料清单说明 §3.5、方案 §3.2）：

- 仅允许 ``commercial_ok=true`` 且许可命中可分发白名单的语料；
- BEIR 来源强制 ``track=PUBLIC``，目标仅 ``QA-D2``；
- 原生 ``queries + qrels`` 属 ``BEIR_NATIVE``，不在此重编题；
- 选取按 ``corpus.jsonl`` 的**文件原始行序**取前 N 篇，不做任何排序。
  因输入文件固定，同输入两次转换结果一致；但「前 N 篇」不等于
  「``doc_id`` 数值最小或字典序最小的 N 篇」，修改语料文件或行序会改变选样结果。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

from openkb_eval.datasets.builder.errors import ConfigurationError, CorpusIngestError
from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)

# 与 ingest._DISTRIBUTABLE_LICENSES 对齐：仅这些许可允许随仓分发的公共语料。
_DISTRIBUTABLE_LICENSES = frozenset({"CC-BY-4.0", "MIT", "APACHE-2.0"})

# 各语料的领域映射；新增 BEIR 语料须先在此登记，不得凭目录名推断许可。
# 注意：license 与 commercial_ok 一律以 ``benchmarks/manifest.json`` 为唯一来源，
# 此处覆盖仅用于与历史批次 SHA256 清单交叉校验，不构成授权依据。
# fiqa 于 2026-10-29 复核后 license 待定（manifest 中 commercial_ok=false），
# 因此当前无法通过 _require_commercial_ok，转换会被拒绝。
_CORPUS_PROFILES: dict[str, dict[str, str]] = {
    "fiqa": {
        "domain": "finance",
        "lang": "en",
        "scenario": "cross_domain",
        # 说明：FiQA 已于 2026-10-29 因许可证据矛盾挂起，
        # benchmarks/manifest.json 中 commercial_ok=false，_require_commercial_ok 会先拦截，
        # 本 profile 的 license 仅用于通过「清单与本地映射一致性」校验，不会被实际执行到。
        # 保留与 fiqa.sha256.json 一致的字面值仅为兼容旧清单，不代表许可结论；
        # 许可结论以 manifest 的 commercial_ok=false / license_status=pending_review 为准。
        "license": "CC-BY-4.0",
        "source_url": "https://sites.google.com/view/fiqa/home",
        "authorization_ref": "FiQA 许可挂起（证据矛盾），禁止作为正式语料",
    }
}


def _load_corpus_registry(corpus_dir: Path) -> dict[str, object]:
    """读取 ``benchmarks/manifest.json``；缺失即拒绝，不凭目录名推断许可。"""
    registry_path = corpus_dir.parent.parent / "manifest.json"
    if not registry_path.is_file():
        raise ConfigurationError(f"缺少语料清单，无法判定许可：{registry_path}")
    data: dict[str, object] = json.loads(registry_path.read_text(encoding="utf-8"))
    return data


def _require_commercial_ok(registry: dict[str, object], corpus_id: str) -> None:
    """许可结论未定或明确不可商用时拒绝转换，避免绕过清单门禁。"""
    corpora = registry.get("corpora")
    if not isinstance(corpora, list):
        raise CorpusIngestError("语料清单缺少 corpora 字段")
    entry = next(
        (
            item
            for item in corpora
            if isinstance(item, dict) and item.get("corpus_id") == corpus_id
        ),
        None,
    )
    if entry is None:
        raise CorpusIngestError(f"语料清单未登记该语料：{corpus_id}")
    if entry.get("commercial_ok") is not True:
        status = entry.get("license_status") or entry.get("license") or "未核定"
        raise CorpusIngestError(
            f"许可未获准自动获取，拒绝转换：{corpus_id}（状态：{status}）"
        )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_checksum_manifest(corpus_dir: Path) -> dict[str, object]:
    """定位 ``{dest}.sha256.json`` 清单；缺失即拒绝。"""
    checksum_path = corpus_dir.parent.parent / f"{corpus_dir.parent.name}.sha256.json"
    if not checksum_path.is_file():
        raise ConfigurationError(f"缺少 SHA256 清单，先执行下载：{checksum_path}")
    data: dict[str, object] = json.loads(checksum_path.read_text(encoding="utf-8"))
    return data


def _verify_corpus_integrity(corpus_dir: Path, manifest: dict[str, object]) -> None:
    """按清单复核 corpus.jsonl 字节级 SHA256；不一致即拒绝入池。"""
    files = manifest.get("files")
    if not isinstance(files, list):
        raise CorpusIngestError("SHA256 清单缺少 files 字段")
    corpus_path = corpus_dir / "corpus.jsonl"
    if not corpus_path.is_file():
        raise ConfigurationError(f"语料文件不存在：{corpus_path}")
    expected = next(
        (
            entry
            for entry in files
            if isinstance(entry, dict) and str(entry.get("path", "")).endswith("corpus.jsonl")
        ),
        None,
    )
    if expected is None:
        raise CorpusIngestError("SHA256 清单未登记 corpus.jsonl")
    actual = _sha256_bytes(corpus_path.read_bytes())
    if actual != expected.get("sha256"):
        raise CorpusIngestError(
            f"corpus.jsonl 完整性校验失败：清单 {expected.get('sha256')} ≠ 实际 {actual}"
        )


def _validate_license(manifest: dict[str, object], profile: dict[str, str]) -> None:
    """清单与本地映射的许可必须一致且可分发，防止错标许可入池。"""
    license_key = manifest.get("license")
    if not isinstance(license_key, str):
        raise CorpusIngestError("SHA256 清单缺少 license 字段")
    normalized = license_key.strip().upper().replace(" ", "-")
    if normalized != profile["license"]:
        raise CorpusIngestError(
            f"许可摘要不一致：清单 {license_key!r} 与本地映射 {profile['license']!r} 不符"
        )
    if normalized not in _DISTRIBUTABLE_LICENSES:
        raise CorpusIngestError(f"许可不允许随仓分发：{license_key}")


def convert(
    corpus_dir: Path,
    dest: Path,
    *,
    limit: int = 10,
    snapshot_at: datetime,
) -> list[SourceDocument]:
    """转换前 ``limit`` 篇为授权 JSONL；任一校验失败即抛错，不产出部分文件。"""
    if limit <= 0:
        raise ConfigurationError("limit 必须为正整数")
    profile = _CORPUS_PROFILES.get(corpus_dir.name)
    if profile is None:
        raise ConfigurationError(f"未登记的 BEIR 语料，拒绝推断许可：{corpus_dir.name}")

    # 先过清单门禁，再谈完整性校验：许可未定就不该继续处理语料。
    _require_commercial_ok(_load_corpus_registry(corpus_dir), corpus_dir.name)

    manifest = _load_checksum_manifest(corpus_dir)
    if manifest.get("corpus_id") != corpus_dir.name:
        raise CorpusIngestError("清单 corpus_id 与语料目录不一致")
    _validate_license(manifest, profile)
    _verify_corpus_integrity(corpus_dir, manifest)

    documents: list[SourceDocument] = []
    seen: set[str] = set()
    with (corpus_dir / "corpus.jsonl").open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if len(documents) >= limit:
                break
            if not line.strip():
                raise CorpusIngestError(f"corpus.jsonl 第 {line_number} 行为空")
            row = json.loads(line)
            raw_id = row.get("_id")
            text = (row.get("text") or "").strip()
            title = (row.get("title") or "").strip()
            if not raw_id or not text:
                continue  # 跳过空文档，不伪造正文
            doc_id = f"{corpus_dir.name}-{raw_id}"
            if doc_id in seen:
                raise CorpusIngestError(f"重复 doc_id：{doc_id}")
            seen.add(doc_id)
            full_text = f"{title}\n{text}" if title else text
            documents.append(
                SourceDocument(
                    doc_id=doc_id,
                    text=full_text,
                    domain=profile["domain"],
                    lang=profile["lang"],
                    track=Track.PUBLIC,
                    scenario=profile["scenario"],
                    target_datasets=["QA-D2"],
                    entity_list=[],
                    provenance=SourceProvenance(
                        kind=SourceKind.BEIR,
                        source_url=profile["source_url"],
                        license=profile["license"],
                        license_verified=True,
                        snapshot_at=snapshot_at,
                        authorization_ref=profile["authorization_ref"],
                        classification="public",
                        content_sha256=_sha256_bytes(full_text.encode("utf-8")),
                    ),
                )
            )
    if len(documents) < limit:
        raise CorpusIngestError(f"可用文档不足：需要 {limit} 篇，实际 {len(documents)} 篇")

    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, sort_keys=True) + "\n"
        for doc in documents
    )
    dest.write_text(payload, encoding="utf-8")
    return documents


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BEIR 公共语料转 S1 授权 JSONL")
    parser.add_argument("--corpus-dir", type=Path, required=True, help="如 benchmarks/fiqa/fiqa")
    parser.add_argument("--dest", type=Path, required=True, help="输出授权 JSONL 路径")
    parser.add_argument("--limit", type=int, default=10, help="选取篇数，默认 10")
    parser.add_argument(
        "--snapshot-at",
        help="快照时间（ISO8601，含时区）；默认取清单 downloaded_at",
    )
    args = parser.parse_args(argv)
    try:
        snapshot_raw = args.snapshot_at
        if snapshot_raw is None:
            manifest = _load_checksum_manifest(args.corpus_dir)
            snapshot_raw = str(manifest.get("downloaded_at") or "")
        if not snapshot_raw:
            raise ConfigurationError("无法确定快照时间，请显式传 --snapshot-at")
        snapshot_at = datetime.fromisoformat(snapshot_raw.replace("Z", "+00:00"))
        if snapshot_at.tzinfo is None:
            raise ConfigurationError("快照时间必须包含时区")
        documents = convert(
            args.corpus_dir, args.dest, limit=args.limit, snapshot_at=snapshot_at
        )
    except (ConfigurationError, CorpusIngestError) as exc:
        print(f"BEIR 转换失败：{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as exc:
        print(f"BEIR 转换失败：输入无法解析 {exc}", file=sys.stderr)
        return 2
    print(f"BEIR 转换完成：{len(documents)} 篇 → {args.dest}")
    print(f"track=PUBLIC target=QA-D2 scenario={documents[0].scenario}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
