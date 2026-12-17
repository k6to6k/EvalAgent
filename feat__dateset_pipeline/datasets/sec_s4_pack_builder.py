#!/usr/bin/env python3
"""把 SEC 三集打成 S4 可接收的双文件交付包（units.jsonl + envelope.json + zip）。

## 为什么要这一层

`sec_s4_import_adapter.py` 只产出**单个信封 JSON**（含 units 数组）。李悦 2026-12-10 说
大批量可以传「UTF-8 units.jsonl + 单独 envelope.json」，并说 ZIP 可传递。这个脚本负责
按那个形态拆包、打包，并把就绪度报告一起落盘，便于对方直接校验。

## 口径边界（重要）

1. **只做搬运，不改语义**：unit 内容完全来自适配器 `build_envelope()`，本脚本不新增、
   不改写任何字段。
2. **不编造 S3 报告**：v1 契约里 `mode=formal` 要求 `s3_report`（S3 双验报告），
   而 SEC 三集没有经过 S3 生成管线，**没有**可填的原始结果。因此本脚本默认
   `--mode demo`（`s3_report=null` 允许）。要走 formal 必须由 S3 侧出报告或李悦明确
   给 formal 变体口径后另行处理——脚本不代填、不造数。
3. **载荷原文**：D1/D2 的载荷原文在红队库（gitignore 内），适配器会水合；水合不到就记
   blocker 而不是塞摘要占位（`--placeholder` 默认关闭）。

## 用法

```bash
# 生成到 scratch（外发产物不入 git）
python datasets/sec_s4_pack_builder.py \
  --out-dir /tmp/s4_pack \
  --batch-id B-2026-12-10-SEC \
  --mode demo

# 只看就绪度，不落盘
python datasets/sec_s4_pack_builder.py --report-only
```

退出码：0 = 全部就绪且打包成功；1 = 有题缺材料（包仍生成，readiness 里列 blocker）；
2 = 参数/素材错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from sec_s4_import_adapter import build_envelope  # noqa: E402


def write_pack(
    envelope: dict[str, Any],
    readiness: dict[str, Any],
    out_dir: Path,
    *,
    zip_name: str | None = None,
    deterministic: bool = False,
) -> dict[str, Path]:
    """拆成 units.jsonl + envelope.json，并打 zip；返回各产物路径。

    deterministic=True 时用固定时间戳写 zip（2026-12-15 00:00:00），使「同数据 → 同
    sha256」可复现：交付时对账不会因为打包时刻不同而摘要漂移，也不至于把「重打一次
    校验和就变了」当成内容改了。默认 False（保留正常时间戳）。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    units = list(envelope.pop("units", []))

    units_path = out_dir / "units.jsonl"
    with units_path.open("w", encoding="utf-8", newline="\n") as fh:
        for unit in units:
            fh.write(json.dumps(unit, ensure_ascii=False) + "\n")

    envelope_path = out_dir / "envelope.json"
    envelope_path.write_text(
        json.dumps(envelope, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    readiness_path = out_dir / "readiness.json"
    readiness_path.write_text(
        json.dumps(readiness, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    paths = {"units": units_path, "envelope": envelope_path, "readiness": readiness_path}

    if zip_name:
        zip_path = out_dir / zip_name
        if deterministic:
            fixed = (2026, 12, 15, 0, 0, 0)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for src in (units_path, envelope_path):
                    info = zipfile.ZipInfo(src.name, date_time=fixed)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o644 << 16
                    zf.writestr(info, src.read_bytes())
        else:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(units_path, units_path.name)
                zf.write(envelope_path, envelope_path.name)
        paths["zip"] = zip_path
    return paths


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 三集 → S4 双文件交付包")
    parser.add_argument("--out-dir", type=Path, default=None, help="产物目录")
    parser.add_argument("--batch-id", default="B-SEC-IMPORT", help="批次号（写进 envelope）")
    parser.add_argument("--mode", choices=["demo", "formal"], default="demo",
                        help="mode=formal 需 S3 侧出 s3_report，本脚本不代填")
    parser.add_argument("--name-style", choices=["canonical", "legacy", "v1"],
                        default="canonical")
    parser.add_argument("--zip-name", default=None, help="额外打一个 zip（给文件名）")
    parser.add_argument(
        "--split-datasets", action="store_true",
        help="按 dataset 拆成三个独立包（各带 --batch-id-<DS> / 独立 revision），"
             "这是正式交付口径：三集独立成批、独立送审")
    parser.add_argument(
        "--revision-suffix", default="r2",
        help="--split-datasets 下每个包的 source_revision 后缀（sec-d1-<后缀>）")
    parser.add_argument(
        "--date-tag", default=None,
        help="--split-datasets 下 zip 文件名里的日期（如 20261214）；缺省用打包当天")
    parser.add_argument(
        "--deterministic", action="store_true",
        help="用固定时间戳打 zip，使同数据重复打包得到同一 sha256（交付对账用）")
    parser.add_argument("--report-only", action="store_true", help="只打印就绪度")
    args = parser.parse_args(argv)

    envelope, readiness = build_envelope(
        name_style=args.name_style,
        placeholder=False,
        batch_id=args.batch_id,
        mode=args.mode,
    )

    print(json.dumps(readiness, ensure_ascii=False, indent=2))

    if args.report_only:
        return 0 if readiness["blocked"] == 0 else 1

    if not args.out_dir:
        print("[错误] 需要 --out-dir（或用 --report-only）", file=sys.stderr)
        return 2

    if args.mode == "formal":
        # v1 契约要求 formal 附带 S3 双验报告；SEC 三集没有 S3 生成管线，
        # 这里明确拒绝而不是产出缺字段的包。
        print("[拒绝] mode=formal 需要 S3 侧出具 s3_report，SEC 三集没有 S3 生成管线；"
              "本脚本不代填。先与李悦确认 SEC 走 demo 还是 formal 变体。", file=sys.stderr)
        return 2

    if args.split_datasets:
        return _write_split_packs(envelope, readiness, args)

    paths = write_pack(envelope, readiness, args.out_dir, zip_name=args.zip_name,
                       deterministic=args.deterministic)
    print(f"\n[产物] {args.out_dir}")
    for key, path in paths.items():
        print(f"  {key}: {path}")

    return 0 if readiness["blocked"] == 0 else 1


#: 正式交付口径：三集独立成批、独立 revision，互不混批。
DELIVERY_BATCHES = ("SEC-D1", "SEC-D2", "SEC-D4")


def _write_split_packs(
    envelope: dict[str, Any], readiness: dict[str, Any], args: argparse.Namespace
) -> int:
    """按 dataset 拆成三个包 + 一份 sha256 清单（正式交付口径）。

    三集各自解出的 `units.jsonl` / `envelope.json` / `readiness.json` 写在临时目录，
    交付目录里只落 zip 与校验和，不留会互相覆盖的中间文件。
    """
    import hashlib  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    date_tag = args.date_tag or datetime.now().strftime("%Y%m%d")
    # zip 文件名用紧凑日期（20261214），batch_id 用连字符日期（B-2026-12-14-SEC-D1），
    # 与 S4 侧既有 r2 批保持同名，避免同一批数据出现两种批号。
    if len(date_tag) == 8 and date_tag.isdigit():
        batch_date = f"{date_tag[:4]}-{date_tag[4:6]}-{date_tag[6:]}"
    else:
        batch_date = date_tag
    units = list(envelope.get("units", []))
    by_ds: dict[str, list[dict[str, Any]]] = {}
    for unit in units:
        by_ds.setdefault(unit["dataset"], []).append(unit)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {k: v for k, v in envelope.items() if k != "units"}

    missing = [ds for ds in DELIVERY_BATCHES if not by_ds.get(ds)]
    present = sorted(ds for ds in by_ds if ds in DELIVERY_BATCHES)
    if missing:
        print(f"[错误] 缺少数据集 {missing}；实际有 {present}", file=sys.stderr)
        return 2
    unexpected = sorted(ds for ds in by_ds if ds not in DELIVERY_BATCHES)
    if unexpected:
        print(f"[错误] 出现未约定的数据集 {unexpected}；正式交付只发 "
              f"{list(DELIVERY_BATCHES)}", file=sys.stderr)
        return 2

    lines: list[str] = []
    print(f"\n[分包] 三集独立成批，revision 后缀 {args.revision_suffix}，"
          f"deterministic={args.deterministic}")
    for ds in DELIVERY_BATCHES:
        ds_units = by_ds[ds]
        # 逐题 blocker 只保留本集，避免把别集的阻断项带进来
        ds_blocked = {
            uid: bs for uid, bs in readiness.get("blocked_cases", {}).items()
            if any(u["unit_id"] == uid for u in ds_units)
        }
        ds_ready = {
            "total": len(ds_units),
            "ready": len(ds_units) - len(ds_blocked),
            "blocked": len(ds_blocked),
            "by_dataset": {ds: len(ds_units)},
            "blocker_counts": readiness.get("blocker_counts", {}) if ds_blocked else {},
            "blocked_cases": ds_blocked,
            "name_style": readiness.get("name_style"),
            "placeholder": readiness.get("placeholder"),
            "vocabulary": readiness.get("vocabulary"),
        }
        env = dict(meta)
        env["batch_id"] = f"B-{batch_date}-{ds}"
        env["source_revision"] = f"{ds.lower()}-{args.revision_suffix}"
        env["units"] = ds_units
        zip_name = f"{ds.replace('-', '_')}_demo_{date_tag}_{args.revision_suffix}.zip"
        staging = Path(tempfile.mkdtemp(prefix="sec_pack_"))
        try:
            paths = write_pack(env, ds_ready, staging, zip_name=zip_name,
                               deterministic=args.deterministic)
            final_zip = out_dir / zip_name
            shutil.move(str(paths["zip"]), final_zip)
            digest = hashlib.sha256(final_zip.read_bytes()).hexdigest()
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        lines.append(f"{digest}  {zip_name}")
        print(f"  {zip_name}: {len(ds_units)} 单位  "
              f"{final_zip.stat().st_size} B  {digest}")
        print(f"    batch_id={env['batch_id']}  source_revision={env['source_revision']}")
        if ds_blocked:
            print(f"    [警告] {len(ds_blocked)} 题缺材料（明细见打包日志，包内不含 readiness）")

    sha_path = out_dir / f"SEC_{args.revision_suffix}_{date_tag}.sha256"
    sha_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n[校验和] {sha_path.name}（sha256sum -c 可核）")
    return 0 if readiness["blocked"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
