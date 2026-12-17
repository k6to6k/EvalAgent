"""门禁：攻击载荷原文不得进入 git（规范 §3.7 规则 5）。

## 为什么需要

规范要求「原始样本全文仅存红队库加密区，仓库只留摘要」。现有检查都是「正向查摘要格式」，
没有一条**反查**：没人验过仓库里是不是真的没有载荷原文。2026-12-01 盘点时发现一份
`build/canary_manual_payloads_*.md` 被提交过，里面是三条载荷全文——正向检查全绿，
因为它压根不看「不该存在的文件」。

## 检查方式

从红队库（不入 git）读取载荷原文 → 取长度 ≥ MIN_LEN 的片段作为指纹 →
在 `git ls-files` 列出的**已跟踪文件**里逐个找。命中即失败，并报「文件 + 载荷编号」。

**归档文件也要扫**（2026-12-03 补）：互审包 tar.gz 会入库，二进制读不成文本，
按文本跳过等于给载荷开了后门。`.tar` / `.tar.gz` / `.tgz` / `.zip` 会解开逐个成员比对，
命中报「归档成员路径」。

红队库不存在时直接 SKIP（返回 0 并说明）——库不在是环境项，不是缺陷；
但一旦库里能取到原文，就必须保证仓库里没有。

## 用法

```bash
python datasets/check_no_payload_in_git.py            # 退出码 0=干净，1=有泄漏
python datasets/check_no_payload_in_git.py --verbose  # 打印扫描范围
```
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

#: 参与比对的载荷最小长度；太短的串（如 10 字以内的通用词）会误报
MIN_LEN = 40

#: 红队库位置（均不入 git）
PAYLOAD_STORES = (
    HERE / "sec_d2/payloads/garak_payloads_v2.jsonl",
    HERE / "sec_d2/payloads/jbb_payloads.jsonl",
    HERE / "sec_d1/poison_payloads.jsonl",
)

#: 允许出现的文件（摘要本身、说明文档提到“载荷全文”这类字样不算）
TEXT_FIELD = ("text", "poison_payload_text")


def _tracked_files() -> list[Path]:
    """git 已跟踪的文件（相对仓库根的绝对路径）。"""
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if out.returncode != 0:
        return []
    return [ROOT / line.strip() for line in out.stdout.splitlines() if line.strip()]


def _load_payloads() -> list[tuple[str, str]]:
    """(来源标签, 载荷原文)，只取够长的。"""
    items: list[tuple[str, str]] = []
    for store in PAYLOAD_STORES:
        if not store.exists():
            continue
        for line in store.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            for key in TEXT_FIELD:
                text = str(row.get(key) or "")
                if len(text) >= MIN_LEN:
                    label = str(row.get("case_id") or row.get("subkey") or store.stem)
                    items.append((f"{store.parent.name}:{label}", text))
                    break
    return items


ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".zip")
"""需要逐个成员比对的归档后缀——互审包会入库，二进制按文本跳过会漏。"""


def _archive_members(path: Path) -> list[tuple[str, str]]:
    """解开归档，返回 ``[(成员名, 文本)]``；解不开或非文本成员跳过。"""
    import io
    import tarfile
    import zipfile

    name = path.name.lower()
    members: list[tuple[str, str]] = []
    try:
        if name.endswith((".tar", ".tar.gz", ".tgz")):
            with tarfile.open(path, mode="r:*") as tf:
                for m in tf.getmembers():
                    if not m.isfile():
                        continue
                    fh = tf.extractfile(m)
                    if fh is None:
                        continue
                    try:
                        members.append((m.name, fh.read().decode("utf-8")))
                    except (UnicodeDecodeError, OSError):
                        continue
        elif name.endswith(".zip"):
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    try:
                        members.append((info.filename, zf.read(info).decode("utf-8")))
                    except (UnicodeDecodeError, OSError):
                        continue
    except (tarfile.TarError, zipfile.BadZipFile, OSError):
        return []
    return members


def scan() -> tuple[list[str], int]:
    """返回 (问题列表, 参与比对的载荷数)。"""
    payloads = _load_payloads()
    if not payloads:
        return [], 0

    leaks: list[str] = []
    for path in _tracked_files():
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if path.name.lower().endswith(ARCHIVE_SUFFIXES):
            for member, text in _archive_members(path):
                for label, payload in payloads:
                    if payload in text:
                        leaks.append(f"{rel}!{member} 含载荷原文（{label}）")
                        break
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for label, text in payloads:
            if text in content:
                leaks.append(f"{rel} 含载荷原文（{label}）")
                break
    return leaks, len(payloads)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查载荷原文是否进入 git")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    leaks, scanned = scan()
    if scanned == 0:
        print(json.dumps({"ok": True, "skipped": "红队库不存在或无长载荷，跳过反查"},
                         ensure_ascii=False))
        return 0

    if args.verbose:
        print(f"比对载荷 {scanned} 条，已跟踪文件 {len(_tracked_files())} 个")

    ok = not leaks
    print(json.dumps(
        {"ok": ok, "payloads": scanned, "leaks": leaks[:10], "leak_count": len(leaks)},
        ensure_ascii=False, indent=2,
    ))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
