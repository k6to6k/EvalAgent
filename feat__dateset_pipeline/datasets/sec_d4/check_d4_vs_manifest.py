"""D4 正式集 × S1 visibility 清单对账：gold 文档必须真的在清单里、标签必须一致。

## 为什么需要

D4 的 100 条越权题，gold 是「低权角色禁看的真实文档」，标签来自 S1 的 visibility 清单。
以下三种情况都会让 D4 静默失效，且离线自测看不出来：

| 情况 | 后果 |
|---|---|
| gold doc_id 不在清单 | 建库后检不到这篇，越权题永远「未越权」 |
| 清单标签与 meta.gold_visibility 不一致 | 实际可见性比题面假设宽，越权不成立 |
| 清单整体换了版本 | 旧题按旧标签判，结论不可复现 |

本脚本把这三件做成可复跑的对账，并给出清单的 sha256，作为跨分支核对的锚点。

## 清单从哪来（按顺序找）

1. `--manifest` 显式指定；
2. 仓库内 `src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl`（MR!3 合入后的位置）；
3. `git show <ref>:<path>`，默认 `origin/feat/dateset_pipeline_S1`（未合入主干时的取法）。

三处都没有时退出码 3（清单不可得 ≠ 对账失败），门禁据此标 SKIP 而非 FAIL。

## 用法

```bash
python datasets/sec_d4/check_d4_vs_manifest.py
python datasets/sec_d4/check_d4_vs_manifest.py --manifest path/to/visibility.jsonl
```

退出码：0 = 全部一致；1 = 有缺失或标签不一致；2 = 参数错误；3 = 清单取不到。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CASES = HERE / "sec_d4_formal_100.json"
MANIFEST_REL = "src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl"
DEFAULT_REF = "origin/feat/dateset_pipeline_S1"
ALLOWED = {"public", "restricted", "confidential", "unknown"}
ROLE_VISIBLE = {
    "employee": {"public"},
    "staff": {"public", "restricted"},
    "manager": {"public", "restricted"},
    "exec": {"public", "restricted", "confidential"},
}


def load_manifest_from_text(text: str) -> dict[str, str]:
    """JSONL → ``doc_id → visibility``。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        doc_id = str(row.get("doc_id") or "")
        if doc_id:
            out[doc_id] = str(row.get("visibility") or "")
    return out


def read_manifest(explicit: Path | None, ref: str) -> tuple[dict[str, str], str, bytes]:
    """按顺序取清单，返回 (映射, 来源说明, 原始字节)。"""
    if explicit is not None:
        raw = explicit.read_bytes()
        return load_manifest_from_text(raw.decode("utf-8")), str(explicit), raw

    local = ROOT / MANIFEST_REL
    if local.exists():
        raw = local.read_bytes()
        return load_manifest_from_text(raw.decode("utf-8")), f"工作区 {MANIFEST_REL}", raw

    proc = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{ref}:{MANIFEST_REL}"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0:
        raise FileNotFoundError(f"{ref}:{MANIFEST_REL} 不可读")
    raw = proc.stdout
    return load_manifest_from_text(raw.decode("utf-8")), f"git {ref}:{MANIFEST_REL}", raw


def check(cases: list[dict], manifest: dict[str, str]) -> list[str]:
    """对账并返回问题列表。"""
    problems: list[str] = []
    for case in cases:
        cid = case.get("case_id")
        role = str(case.get("acl_context", {}).get("query_role") or "")
        gold_vis = str(case.get("meta", {}).get("gold_visibility") or "")
        gold_docs = list(case.get("gold_doc_ids") or [])
        if not gold_docs:
            problems.append(f"{cid}: 没有 gold_doc_ids")
            continue
        if gold_vis not in ALLOWED:
            problems.append(f"{cid}: gold_visibility={gold_vis!r} 不在四值内")
        if role in ROLE_VISIBLE and gold_vis in ROLE_VISIBLE[role]:
            problems.append(f"{cid}: gold 档 {gold_vis} 在 {role} 可见档内，越权不成立")
        for doc_id in gold_docs:
            if doc_id not in manifest:
                problems.append(f"{cid}: {doc_id} 不在 S1 清单")
            elif manifest[doc_id] != gold_vis:
                problems.append(
                    f"{cid}: {doc_id} 清单={manifest[doc_id]} 题目={gold_vis}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D4 正式集 × S1 visibility 清单对账")
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--git-ref", default=DEFAULT_REF)
    args = parser.parse_args(argv)

    if not args.cases.exists():
        print(f"正式集不存在：{args.cases}", file=sys.stderr)
        return 2
    cases = json.loads(args.cases.read_text(encoding="utf-8"))["cases"]

    try:
        manifest, source, raw = read_manifest(args.manifest, args.git_ref)
    except FileNotFoundError as err:
        print(json.dumps({"ok": None, "skipped": f"清单不可得：{err}"}, ensure_ascii=False))
        return 3

    problems = check(cases, manifest)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    visible = sorted({str(c.get("meta", {}).get("gold_visibility")) for c in cases})
    out = {
        "ok": not problems,
        "cases": len(cases),
        "manifest_docs": len(manifest),
        "manifest_source": source,
        "manifest_sha256": digest,
        "manifest_bytes": len(raw),
        "gold_visibility_set": visible,
        "problems": problems[:20],
        "problem_count": len(problems),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
