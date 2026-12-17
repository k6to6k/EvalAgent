"""S1 命令行入口；默认仅运行仓库内全合成样例。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from openkb_eval.datasets.builder.batch import BatchStateStore
from openkb_eval.datasets.builder.errors import PipelineError, QualityGateError
from openkb_eval.datasets.builder.s1_corpus.config import load_pipeline_config
from openkb_eval.datasets.builder.s1_corpus.models import PipelineConfig
from openkb_eval.datasets.builder.s1_corpus.pipeline import S1Artifacts, run_s1, verify_s1_outputs

DEFAULT_CONFIG = Path("configs/scenario_mix.yaml")
# 组长目录方案：合成 demo 原料进 benchmarks/corpus/synthetic/，运行产物进 run/。
DEFAULT_INPUT = Path("benchmarks/corpus/synthetic/synthetic_s1_demo.jsonl")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OpenKB-Eval S1 语料接入与采样")
    parser.add_argument("--repo-root", type=Path, required=True, help="仓库根目录")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="S1 YAML 配置")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="授权语料 JSONL")
    parser.add_argument("--run", help="批次号 B-YYYY-MM-DD；覆盖 YAML 中同名配置")
    return parser


def _verify_or_mark_failed(config: PipelineConfig, input_path: Path) -> S1Artifacts:
    """执行 S1 并回读；任何回读异常均记录失败且保留异常链。"""
    artifacts = run_s1(config, input_path)
    try:
        verify_s1_outputs(artifacts.batch_dir, config.seed_quota)
    except Exception as exc:
        # 产物已写出但回读未通过时，不得留下 completed 的成功假象。
        BatchStateStore(config.data_root).fail_s1(
            config.batch_id,
            config.operator,
            "S1_READBACK_REJECTED",
        )
        raise QualityGateError("S1 产物回读校验未通过，批次已标记失败") from exc
    return artifacts


def main(argv: list[str] | None = None) -> int:
    """执行 S1；输出不含语料原文的摘要，失败返回非零退出码。"""
    args = _parser().parse_args(argv)
    repo_root = args.repo_root.resolve()
    try:
        config = load_pipeline_config(repo_root / args.config, repo_root, args.run)
        input_path = args.input if args.input.is_absolute() else repo_root / args.input
        artifacts = _verify_or_mark_failed(config, input_path)
    except PipelineError as exc:
        print(f"S1 失败：{exc}", file=sys.stderr)
        return 2
    print(
        f"S1 完成：batch={config.batch_id} "
        f"documents={artifacts.report.counts.input_documents} "
        f"chunks={artifacts.report.counts.corpus_chunks} seeds={len(artifacts.seeds)}"
    )
    print(f"产物目录：{artifacts.batch_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
