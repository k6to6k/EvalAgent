"""评测内容自进化命令：从最新知识库生成并审批评测内容提案。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from openkb_eval.evolve.eval_content_evolution import (
    DEFAULT_DATASET_ID,
    DEFAULT_DATASETS_DIR,
    DEFAULT_KB_NAME,
    DEFAULT_KB_URL,
    DEFAULT_PROPOSAL_DIR,
    DEFAULT_VOLUME,
    KbClient,
    apply_proposal,
    build_eval_content_proposal,
    build_llm_client,
    write_proposal,
)


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "eval-content",
        help="EvalAgent 评测内容自进化：从最新知识库提出候选题（HITL）",
    )
    actions = p.add_subparsers(dest="action", required=True)

    propose = actions.add_parser("propose", help="只读最新知识库，生成待审批候选题")
    propose.add_argument("--kb-url", default=DEFAULT_KB_URL)
    propose.add_argument("--kb-name", default=DEFAULT_KB_NAME)
    propose.add_argument(
        "--kb-protocol", choices=["auto", "fastgpt", "kb-systems"], default="auto",
        help="auto：8091 使用 FastGPT kb_api，其他地址沿用 kb-systems /v1",
    )
    propose.add_argument("--dataset-id", default=DEFAULT_DATASET_ID)
    propose.add_argument("--volume", default=DEFAULT_VOLUME)
    propose.add_argument("--limit", type=int, default=1)
    propose.add_argument("--datasets-dir", default=str(DEFAULT_DATASETS_DIR))
    propose.add_argument("--proposal-dir", default=str(DEFAULT_PROPOSAL_DIR))
    propose.add_argument("--config", default="config/agent.yaml")
    propose.set_defaults(func=run)

    apply = actions.add_parser("apply", help="人工审批后应用已生成的提案")
    apply.add_argument("proposal", help="提案 JSON 路径")
    apply.add_argument("--datasets-dir", default=str(DEFAULT_DATASETS_DIR))
    apply.set_defaults(func=run)


def _run_propose(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    datasets_dir = Path(args.datasets_dir)
    proposals_dir = Path(args.proposal_dir)
    with KbClient(args.kb_url, protocol=args.kb_protocol) as kb, build_llm_client(config_path) as llm:
        proposal = build_eval_content_proposal(
            kb,
            client=llm,
            kb_name=args.kb_name,
            datasets_dir=datasets_dir,
            dataset_id=args.dataset_id,
            volume=args.volume,
            limit=args.limit,
        )
    path = write_proposal(proposal, proposals_dir)
    print(f"[eval-content] proposal={proposal['proposal_id']} status=PENDING file={path}")
    print(
        "[eval-content] kb={} version={} candidates={} rejected={}".format(
            proposal["kb"]["name"],
            proposal["kb"]["version"],
            len(proposal["candidates"]),
            len(proposal["validation"]["rejected"]),
        )
    )
    for item in proposal["candidates"]:
        case = item["case"]
        print(f"  - {case['case_id']}: {case['question']}")
        print(f"    gold_doc_ids={case['gold_doc_ids']}")
        print(f"    evidence_chunk_id={item['evidence']['chunk_id']}")
    print("[eval-content] 提案尚未生效；请先审阅，再运行 eval-content apply。")
    return 0


def _run_apply(args: argparse.Namespace) -> int:
    proposal_path = Path(args.proposal)
    try:
        result = apply_proposal(proposal_path, datasets_dir=Path(args.datasets_dir))
    except (OSError, ValueError) as exc:
        print(f"[eval-content] 应用失败：{exc}")
        return 2
    print("[eval-content] applied=" + json.dumps(result, ensure_ascii=False))
    return 0


def run(args: argparse.Namespace) -> int:
    if args.action == "propose":
        try:
            return _run_propose(args)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"[eval-content] 生成提案失败：{exc}")
            return 2
    if args.action == "apply":
        return _run_apply(args)
    raise ValueError(f"未知 eval-content 动作：{args.action}")


__all__ = ["add_parser", "run"]
