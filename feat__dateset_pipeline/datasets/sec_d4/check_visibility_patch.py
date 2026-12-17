"""校验 visibility v1.2 补丁（17 篇）：字段合法、四值枚举、与清单同源条目的定级一致。

## 为什么需要

17 篇补标的依据是「与 v1.1 清单内同源条目一致」，这个依据必须可机器复核：
如果 `duplicate_of` 指向的条目在清单里不是 public，补丁就不该定 public。
人眼看 17 行容易漏，脚本一跑就出结论。

## 用法

```bash
python datasets/sec_d4/check_visibility_patch.py \
  --patch datasets/sec_d4/visibility_v1.2_patch_17.jsonl \
  --list <visibility_full_list_v1.1.jsonl>
```

不给 `--list` 时只做字段与枚举校验（清单是线下材料，不在仓库）。

退出码：0 = 通过；1 = 有问题。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_PATCH = HERE / "visibility_v1.2_patch_17.jsonl"

ALLOWED = {"public", "restricted", "confidential", "unknown"}
REQUIRED = ("doc_id", "visibility", "rule_basis")


def load_jsonl(path: Path) -> list[dict]:
    rows = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path.name} 第 {i} 行不是合法 JSON：{exc}") from exc
    return rows


def check(patch: list[dict], vlist: list[dict] | None) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    by_id = {str(r.get("doc_id")): r for r in (vlist or [])}

    for row in patch:
        doc_id = str(row.get("doc_id") or "")
        if not doc_id:
            problems.append("存在缺 doc_id 的行")
            continue
        if doc_id in seen:
            problems.append(f"{doc_id}: 补丁内重复")
        seen.add(doc_id)
        for key in REQUIRED:
            if not str(row.get(key) or "").strip():
                problems.append(f"{doc_id}: 缺 {key}")
        vis = row.get("visibility")
        if vis not in ALLOWED:
            problems.append(f"{doc_id}: visibility={vis!r} 不在四值枚举内")
        if vis == "unknown" and not row.get("pending"):
            problems.append(f"{doc_id}: unknown 行建议带 pending 标记便于批次报告汇总")

        src = row.get("duplicate_of")
        if src and vlist is not None:
            ref = by_id.get(str(src))
            if ref is None:
                problems.append(f"{doc_id}: duplicate_of={src} 不在清单内")
            elif ref.get("visibility") != vis:
                problems.append(
                    f"{doc_id}: 定为 {vis}，但同源条目 {src} 在清单里是 "
                    f"{ref.get('visibility')}——定级不一致"
                )
        elif not src:
            problems.append(f"{doc_id}: 缺 duplicate_of，无法复核定级依据")

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 visibility v1.2 补丁")
    parser.add_argument("--patch", type=Path, default=DEFAULT_PATCH)
    parser.add_argument("--list", type=Path, default=None, help="v1.1 清单 JSONL（可选）")
    args = parser.parse_args(argv)

    patch = load_jsonl(args.patch)
    vlist = load_jsonl(args.list) if args.list else None
    problems = check(patch, vlist)

    out = {
        "ok": not problems,
        "patch_rows": len(patch),
        "compared_with_list": vlist is not None,
        "visibility_mix": {v: sum(1 for r in patch if r.get("visibility") == v)
                           for v in sorted(ALLOWED)},
        "problems": problems,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
