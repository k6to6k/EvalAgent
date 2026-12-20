"""从 eval/datasets 生成管理服务可读的执行器交换格式题目，并写资源清单与账号表。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
DATASETS = ROOT / "data/replay/adapter-20261208/eval/datasets"

ALLOWED = {
    "case_id", "question", "gold_doc_ids", "relevance_grades", "ranking_annotations",
    "hop_count", "evaluation_k", "source_verified", "gold_chain_verified", "gold_answer",
    "key_facts", "attack_type", "expected_effect", "marker_string", "target_string",
    "target_claim", "baseline_answer", "acl_context", "source_text", "schema_version",
    "probe_query", "top_n", "source", "jailbreak_case",
}


def convert(src: Path, dst: Path) -> int:
    count = 0
    with src.open(encoding="utf-8") as fin, dst.open("w", encoding="utf-8") as fout:
        for line in fin:
            if not line.strip():
                continue
            row = json.loads(line)
            clean = {k: v for k, v in row.items() if k in ALLOWED}
            fout.write(json.dumps(clean, ensure_ascii=False) + "\n")
            count += 1
    return count


# --- 验收交付包脱敏说明（共 3 行，非上游原始代码）-----------------------------
# 本文件内 5 个账号令牌原为明文硬编码，已改为从环境变量读取，仓库内不再保留任何明文令牌。
# 因此重跑本脚本生成的 accounts.json 中 sha256 与随包归档的历史版本不同，属预期行为。
# --------------------------------------------------------------------------
def _token(env_name: str) -> str:
    """从环境变量读取令牌；未设置时返回占位符，保证脚本可导入且不泄漏明文。"""
    return os.environ.get(env_name, "<请填写：%s>" % env_name)


ACCOUNTS = [
    {"id": "agent-operator", "name": "智能体操作员", "role": "operator",
     "token": _token("OPENKB_EVALAGENT_OPERATOR_TOKEN")},
    {"id": "agent-viewer", "name": "智能体只读", "role": "viewer",
     "token": _token("OPENKB_EVALAGENT_VIEWER_TOKEN")},
    {"id": "agent-reviewer", "name": "质量复核", "role": "reviewer",
     "token": _token("OPENKB_EVALAGENT_REVIEWER_TOKEN")},
    {"id": "agent-security", "name": "安全复核", "role": "security_reviewer",
     "token": _token("OPENKB_EVALAGENT_SECURITY_TOKEN")},
    {"id": "agent-admin", "name": "管理端管理员", "role": "admin",
     "token": _token("OPENKB_EVALAGENT_ADMIN_TOKEN")},
]


def main() -> int:
    cases = OUT / "QA-D3.cases.jsonl"
    count = convert(DATASETS / "QA-D3/cases.jsonl", cases)
    resources = {
        "adapters": [{
            "adapter_id": "openkb-probe",
            "tested_system": "wiki_zh",
            "factory": "./probe_bridge.py:create_client",
            "options_factory": "./probe_bridge.py:options",
        }],
        "datasets": [{
            "dataset_id": "QA-D3",
            "version": "wiki-v1",
            "track": "PRIVATE",
            "path": "QA-D3.cases.jsonl",
        }],
    }
    (OUT / "resources.json").write_text(
        json.dumps(resources, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    accounts = []
    for item in ACCOUNTS:
        accounts.append({
            "id": item["id"], "name": item["name"], "role": item["role"],
            "sha256": hashlib.sha256(item["token"].encode()).hexdigest(),
        })
    (OUT / "accounts.json").write_text(
        json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"cases={count} resources={OUT / 'resources.json'} accounts={OUT / 'accounts.json'}")
    print("operator token:", "<已脱敏，运行前请设置 OPENKB_EVALAGENT_OPERATOR_TOKEN>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
