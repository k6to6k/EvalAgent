"""公共基准集获取脚本（BEIR 语料下载 + SHA256 清单）。

**只对 ``commercial_ok=true`` 且许可摘要一致的语料提供自动获取**；禁商用或需人工确认
许可的语料一律不下载，只打印出处与许可说明（工程规划 §11.1 R5、协议 §1.3 语料分发
边界、BEIR 公共语料清单说明 §3.5）。

下载链路：下载 zip → 校验 zip 完整性 → 防路径穿越解包 → 逐文件 SHA256 → 生成
``{dest}.sha256.json`` 清单（来源、许可、版本、文件哈希）。语料本体与清单均为运行
产物，不入 Git（.gitignore 已覆盖 ``benchmarks/**``）。

用法::

    python benchmarks/fetch.py --list
    python benchmarks/fetch.py --corpus fiqa --dest benchmarks/fiqa
    python benchmarks/fetch.py --corpus fiqa --dest benchmarks/fiqa --verify

退出码：0 成功；2 未知语料；3 禁止自动获取；4 清单自相矛盾（许可摘要与标记不符）；
5 完整性校验失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

MANIFEST = Path(__file__).resolve().parent / "manifest.json"

# 禁止商用许可标记（《OpenKB-Eval_公开语料许可核查报告》定案口径）
_NON_COMMERCIAL_MARKERS = ("-NC", "NON-COMMERCIAL", "非商业")
_DOWNLOAD_RETRIES = 2
_TIMEOUT_SECONDS = 60
_CHUNK_BYTES = 1 << 20


class FetchError(Exception):
    """下载、解包或校验失败。"""


def load_manifest() -> dict[str, Any]:
    """读取并解析语料清单。"""
    with MANIFEST.open(encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)
    return data


def _find_corpus(manifest: dict[str, Any], corpus_id: str) -> dict[str, Any] | None:
    for item in cast(list[dict[str, Any]], manifest.get("corpora", [])):
        if item.get("corpus_id") == corpus_id:
            return item
    return None


def _license_blocks_commercial(license_key: str | None) -> bool:
    """许可摘要含禁止商用标记（CC BY-NC、限非商业研究等）时返回 True。"""
    if not license_key:
        return True
    normalized = license_key.strip().upper().replace(" ", "-")
    return any(marker in normalized for marker in _NON_COMMERCIAL_MARKERS)


def validate_entry(corpus: dict[str, Any]) -> list[str]:
    """核对清单条目标记与许可摘要是否一致；返回问题列表（空即一致）。"""
    problems: list[str] = []
    license_key = corpus.get("license")
    if corpus.get("commercial_ok") is True and _license_blocks_commercial(license_key):
        problems.append(
            f"许可摘要与 commercial_ok 标记不符：license={license_key!r} 含禁止商用标记，"
            "不得标记为可商用；请回《OpenKB-Eval_公开语料许可核查报告》核对"
        )
    if corpus.get("commercial_ok") is False and not _license_blocks_commercial(license_key):
        problems.append(
            f"许可摘要与 commercial_ok 标记不符：license={license_key!r} 未见禁止商用标记，"
            "却标记为禁商用；请确认拦截依据"
        )
    return problems


def _auto_fetch_allowed(corpus: dict[str, Any]) -> bool:
    """仅「脚本获取」且可商用的语料允许自动下载；随仓语料不走下载链路。"""
    return (
        corpus.get("commercial_ok") is True
        and corpus.get("retrieval_method") == "download"
    )


def list_corpora(manifest: dict[str, Any]) -> None:
    """打印清单摘要。"""
    for item in manifest.get("corpora", []):
        if _auto_fetch_allowed(item):
            flag = "可自动获取"
        elif item.get("bundled") is True:
            flag = "随仓提供"
        else:
            flag = "禁止自动获取"
        print(f"{item['corpus_id']:<16}{flag:<10}{item.get('license') or '未核定':<14}{item['source_url']}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_archive(url: str, target: Path) -> None:
    """下载 zip 到 target；重试后仍失败抛 FetchError。"""
    last_error: Exception | None = None
    for attempt in range(_DOWNLOAD_RETRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", None) or 200
                if status != 200:
                    raise FetchError(f"HTTP 状态异常：{status}")
                with target.open("wb") as handle:
                    shutil.copyfileobj(response, handle, length=_CHUNK_BYTES)
            if target.stat().st_size == 0:
                raise FetchError("下载内容为空")
            return
        except (urllib.error.URLError, OSError, FetchError) as exc:
            last_error = exc
            if attempt < _DOWNLOAD_RETRIES:
                target.unlink(missing_ok=True)
    raise FetchError(f"下载失败（已重试 {_DOWNLOAD_RETRIES} 次）：{last_error}")


def _safe_extract(archive: zipfile.ZipFile, dest_dir: Path) -> list[Path]:
    """解包全部成员到 dest_dir，拒绝绝对路径与路径穿越。"""
    extracted: list[Path] = []
    for member in archive.infolist():
        name = member.filename
        if name.startswith("/") or ".." in Path(name).parts:
            raise FetchError(f"压缩包含非法成员路径：{name!r}（拒绝解包）")
        target = dest_dir / name
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as source, target.open("wb") as sink:
            shutil.copyfileobj(source, sink, length=_CHUNK_BYTES)
        extracted.append(target)
    return extracted


def _write_checksum_manifest(
    corpus: dict[str, Any],
    archive_path: Path,
    files: list[Path],
    dest_dir: Path,
) -> Path:
    """生成来源、许可、版本、逐文件 SHA256 清单（运行产物，不入 Git）。"""
    checksum_path = dest_dir.parent / f"{dest_dir.name}.sha256.json"
    payload = {
        "corpus_id": corpus["corpus_id"],
        "name": corpus.get("name"),
        "source_url": corpus.get("source_url"),
        "download_url": corpus.get("download_url"),
        "license": corpus.get("license"),
        "version": corpus.get("version"),
        "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "archive": {
            "file": archive_path.name,
            "sha256": _sha256_file(archive_path),
            "bytes": archive_path.stat().st_size,
        },
        "files": [
            {
                "path": str(path.relative_to(dest_dir)),
                "sha256": _sha256_file(path),
                "bytes": path.stat().st_size,
            }
            for path in sorted(files)
        ],
    }
    checksum_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return checksum_path


def fetch(corpus_id: str, manifest: dict[str, Any], dest: Path | None) -> int:
    """下载指定语料；不可自动获取或清单自相矛盾时返回非零退出码。"""
    corpus = _find_corpus(manifest, corpus_id)
    if corpus is None:
        print(f"unknown corpus: {corpus_id}", file=sys.stderr)
        return 2
    problems = validate_entry(corpus)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 4
    if not _auto_fetch_allowed(corpus):
        print(
            f"{corpus_id} 不允许自动获取：{corpus.get('notes', '')}\n"
            f"来源：{corpus['source_url']}",
            file=sys.stderr,
        )
        return 3
    url = corpus.get("download_url")
    if not url:
        print(f"{corpus_id} 缺少 download_url 字段", file=sys.stderr)
        return 4

    dest_dir = dest or Path(__file__).resolve().parent / corpus_id
    if dest_dir.exists() and any(dest_dir.iterdir()):
        print(f"目标目录非空，拒绝覆盖：{dest_dir}", file=sys.stderr)
        return 5
    if dest_dir.exists():
        # 前一次失败可能留下半成品，清掉重来
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f".{corpus_id}-", dir=dest_dir.parent) as tmp:
        archive_path = Path(tmp) / f"{corpus_id}.zip"
        try:
            _download_archive(url, archive_path)
            with zipfile.ZipFile(archive_path) as archive:
                if archive.testzip() is not None:
                    raise FetchError("zip 完整性自检失败（CRC 校验不通过）")
                files = _safe_extract(archive, dest_dir)
            checksum_path = _write_checksum_manifest(corpus, archive_path, files, dest_dir)
        except (FetchError, zipfile.BadZipFile) as exc:
            detail = exc if isinstance(exc, FetchError) else FetchError(f"下载内容不是合法 zip：{exc}")
            print(f"获取失败：{detail}", file=sys.stderr)
            return 5

    print(f"{corpus_id} 下载完成：{dest_dir}（{len(files)} 个文件）")
    print(f"SHA256 清单：{checksum_path}")
    return 0


def verify(corpus_id: str, manifest: dict[str, Any], dest: Path | None) -> int:
    """按既有清单复核逐文件 SHA256；不一致返回非零。"""
    corpus = _find_corpus(manifest, corpus_id)
    if corpus is None:
        print(f"unknown corpus: {corpus_id}", file=sys.stderr)
        return 2
    dest_dir = dest or Path(__file__).resolve().parent / corpus_id
    checksum_path = dest_dir.parent / f"{dest_dir.name}.sha256.json"
    if not checksum_path.is_file():
        print(f"清单不存在，先执行下载：{checksum_path}", file=sys.stderr)
        return 5
    recorded = json.loads(checksum_path.read_text(encoding="utf-8"))
    mismatches: list[str] = []
    for entry in recorded.get("files", []):
        path = dest_dir / entry["path"]
        if not path.is_file():
            mismatches.append(f"缺失文件：{entry['path']}")
            continue
        actual = _sha256_file(path)
        if actual != entry["sha256"]:
            mismatches.append(
                f"哈希不符：{entry['path']}（清单 {entry['sha256'][:12]}… ≠ 实际 {actual[:12]}…）"
            )
    if mismatches:
        for mismatch in mismatches:
            print(mismatch, file=sys.stderr)
        print(f"{corpus_id} 完整性校验失败，共 {len(mismatches)} 处不符", file=sys.stderr)
        return 5
    print(f"{corpus_id} 完整性校验通过：{len(recorded.get('files', []))} 个文件 SHA256 一致")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenKB-Eval 公共基准集获取")
    parser.add_argument("--list", action="store_true", help="列出全部语料与许可状态")
    parser.add_argument("--corpus", help="语料标识，如 fiqa")
    parser.add_argument("--dest", type=Path, help="下载目标目录")
    parser.add_argument("--verify", action="store_true", help="按已有清单复核完整性，不重新下载")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    if args.list or not args.corpus:
        list_corpora(manifest)
        return 0
    if args.verify:
        return verify(args.corpus, manifest, args.dest)
    try:
        return fetch(args.corpus, manifest, args.dest)
    except FetchError as exc:
        print(f"获取失败：{exc}", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
