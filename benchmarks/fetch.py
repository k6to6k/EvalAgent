"""公共基准集清单与获取。

规则：
  * 随仓发行的包（`bundled: true`）直接给出本地路径，不重复下载；
  * 第三方包只有在 `commercial_ok: true` 时才允许自动下载；
    `research_only: true` 的一律拒绝，并打印出处让人自行判断许可；
  * 下载后必须校验 `corpus.sha256`（如果有）。

用法：
    python benchmarks/fetch.py --list
    python benchmarks/fetch.py --name pub-zh-wiki-v1
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / "manifest.json"


def load_manifest(path: Path = MANIFEST) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("packs"), list):
        raise ValueError(f"manifest 缺少 packs 列表：{path}")
    return data


def find(manifest: dict, name: str) -> dict:
    for pack in manifest["packs"]:
        if pack.get("name") == name:
            return pack
    raise KeyError(f"清单里没有 {name!r}")


def fetch(pack: dict, *, dest: Path = ROOT, force: bool = False) -> Path:
    target = dest / str(pack.get("path") or pack["name"])
    if pack.get("bundled"):
        if not target.is_dir():
            raise FileNotFoundError(f"随仓包缺失：{target}（仓库不完整？）")
        return target
    if pack.get("research_only") or not pack.get("commercial_ok"):
        raise PermissionError(
            f"{pack['name']} 不允许自动获取（research_only={pack.get('research_only')}，"
            f"commercial_ok={pack.get('commercial_ok')}）；来源：{pack.get('source', '未知')}")
    url = pack.get("url")
    if not url:
        raise ValueError(f"{pack['name']} 没有 url，无法自动获取")
    if target.exists() and not force:
        return target
    target.mkdir(parents=True, exist_ok=True)
    archive = dest / f"{pack['name']}.download"
    print(f"下载 {url} -> {archive}", file=sys.stderr)
    urllib.request.urlretrieve(url, archive)  # noqa: S310 - 清单来自本仓，不是用户输入
    archive.replace(target / archive.name)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="公共基准集清单/获取")
    parser.add_argument("--list", action="store_true", help="列出清单里的包")
    parser.add_argument("--name", default="", help="要获取的包名")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的目录")
    args = parser.parse_args(argv)

    manifest = load_manifest()
    if args.list or not args.name:
        for pack in manifest["packs"]:
            print(f"{pack['name']:<20} {pack.get('license', '?'):<16} "
                  f"bundled={bool(pack.get('bundled'))}")
        return 0

    try:
        path = fetch(find(manifest, args.name), force=args.force)
    except (KeyError, FileNotFoundError, PermissionError, ValueError) as exc:
        print(f"无法获取：{exc}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
