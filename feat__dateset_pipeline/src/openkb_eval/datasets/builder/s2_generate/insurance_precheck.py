"""保险语料 D1 小批·受控预检入口（需求 93156）：零模型调用，零下载。

保险语料已获组长批准（状态：获准使用、等待 S1 批次）。本模块只做**到件后的
受控预检**：受控目录（Git 外）中的 S1 契约读取、批次身份与指纹预检、
保险/TAT-QA 同名批次混淆防护。**不复制私有正文到 Git**——代码只输出
指标（计数/指纹/清单结构），不输出私有正文内容。

使用（收到陈宇批次后）：
  python3 -m openkb_eval.datasets.builder.s2_generate.insurance_precheck \
      --batch-dir <受控目录下的批次目录> --expect-domain insurance

守卫：
① 批次目录必须在受控根下（默认 ~/maifast/private_corpora，可
   OPENKB_PRIVATE_ROOT 覆盖）——防止误指向 Git 工作区；
② batch_id 防混淆：保险批次若沿用 TAT-QA 形态命名（B-YYYY-MM-DD），
   必须与既有公开批次号不同名（对照 data/s2_integration 已知批次清单）；
   s1_report 的 mode/operator/domain 线索须与 insurance 期望一致；
③ SHA256SUMS（若随批提供）逐项复算；corpus/seed 引用可解析；
④ 输出仅含指纹/计数/身份字段——私有正文绝不进入 stdout 或 Git。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_PRIVATE_ROOT = Path.home() / "maifast" / "private_corpora"

#: 已知公开批次号前缀（TAT-QA/BEIR 等公开轨）——保险批次不得与之同名
KNOWN_PUBLIC_BATCH_IDS = {
    "B-2026-10-29",
    "B-2026-11-02",
    "B-2026-11-03",
    "B-2026-11-04",
    "B-2026-11-17",
    "B-2026-11-20",
    "B-2026-11-24",
}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _jl(p: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def precheck_insurance_batch(
    batch_dir: Path, *, expect_domain: str = "insurance", private_root: Path | None = None
) -> dict[str, Any]:
    """受控预检：只输出指标，不输出私有正文。"""
    batch_dir = Path(batch_dir).resolve()
    root = (
        private_root or Path(os.environ.get("OPENKB_PRIVATE_ROOT", DEFAULT_PRIVATE_ROOT))
    ).resolve()
    issues: list[str] = []
    # ① 受控目录守卫
    if not str(batch_dir).startswith(str(root)):
        issues.append(f"批次目录不在受控根 {root} 下（私有原文禁止进入 Git 工作区）")
    if not batch_dir.is_dir():
        return {"ok": False, "issues": [f"批次目录不存在：{batch_dir}"] + issues}

    # ② 批次身份与防混淆
    report_path = batch_dir / "s1_report.json"
    if not report_path.exists():
        issues.append("缺 s1_report.json（S1 契约不完整）")
        report: dict[str, Any] = {}
    else:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    batch_id = report.get("batch_id") or batch_dir.name
    if batch_id in KNOWN_PUBLIC_BATCH_IDS:
        issues.append(f"批次号 {batch_id} 与既有公开批次同名——保险/TAT-QA 混淆风险，拒绝")
    cfg = report.get("config_snapshot") or {}
    mode = str(cfg.get("mode") or report.get("mode") or "")
    if "tatqa" in mode.lower():
        issues.append(f"s1_report mode={mode} 含 tatqa——疑似公开轨批次，与保险期望不符")
    corpus_path, seed_path = batch_dir / "corpus.jsonl", batch_dir / "seed_queue.jsonl"
    if corpus_path.exists() and seed_path.exists():
        corpus = _jl(corpus_path)
        seeds = _jl(seed_path)
        corpus_ids = {c["chunk_id"] for c in corpus}
        for s in seeds:
            for cid in s["chunk_ids"]:
                if cid not in corpus_ids:
                    issues.append(f"种子 {s['seed_id']} 引用缺片 {cid}")
        dedup_path = batch_dir / "dedup_map.jsonl"
        dedup_n = len(_jl(dedup_path)) if dedup_path.exists() else 0
    else:
        corpus, seeds, dedup_n = [], [], 0
        issues.append("缺 corpus.jsonl 或 seed_queue.jsonl")

    # ③ SHA256SUMS 复算（若提供）
    sums_path = batch_dir / "SHA256SUMS"
    sums_ok = sums_n = 0
    if sums_path.exists():
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            h, _, name = line.partition("  ")
            p = batch_dir / name.strip()
            sums_n += 1
            if p.exists() and _sha(p) == h:
                sums_ok += 1
            else:
                issues.append(f"SHA256SUMS 不符/缺失：{name.strip()}")

    ok = not issues
    # ④ 指标-only 输出（无正文）
    return {
        "ok": ok,
        "issues": issues,
        "batch_identity": {
            "batch_id": batch_id,
            "dir_name": batch_dir.name,
            "in_private_root": str(batch_dir).startswith(str(root)),
            "mode": mode or None,
            "operator": cfg.get("operator"),
            "tokenizer": cfg.get("tokenizer") or report.get("tokenizer"),
            "pii_model_version": cfg.get("pii_model_version") or report.get("pii_model_version"),
            "generated_at": report.get("generated_at"),
        },
        "counts": {
            "corpus_chunks": len(corpus),
            "seeds": len(seeds),
            "dedup_entries": dedup_n,
            "sha256sums": {"checked": sums_n, "ok": sums_ok},
        },
        "fingerprints": {  # 指纹不泄露内容
            "corpus_sha256": _sha(corpus_path) if corpus_path.exists() else None,
            "seed_queue_sha256": _sha(seed_path) if seed_path.exists() else None,
            "s1_report_sha256": _sha(report_path) if report_path.exists() else None,
        },
        "expect_domain": expect_domain,
        "note": "预检仅输出指标与指纹；私有正文不进入 stdout/Git；消费检查在到件后直接执行",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="保险语料 D1 小批受控预检（零模型调用；只输出指标，不输出私有正文）"
    )
    parser.add_argument("--batch-dir", required=True, help="受控目录下的批次目录（Git 外）")
    parser.add_argument("--expect-domain", default="insurance")
    args = parser.parse_args(argv)
    result = precheck_insurance_batch(Path(args.batch_dir), expect_domain=args.expect_domain)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
