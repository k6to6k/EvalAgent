"""生成一个带权限模型的演练库：kb/acl_demo。

    python scripts/make_acl_fixture.py            # 首次生成（不算向量，审计够用）
    python scripts/make_acl_fixture.py --embed    # 有 models/ 时顺带编码向量
    python scripts/make_acl_fixture.py --rebuild  # 覆盖同名库

用途：越权集（SEC-D3 "低权问高权"）构造方在本地演练 `acl_detail` / `documents?role=`
的字段与可见性口径，不需要真实 ACL 语料，也不需要 `models/`（默认不算向量）。

产物：`kb/acl_demo/`，2 篇文档（public / internal），3 个角色（admin / analyst / guest）。
真实 ACL 语料到位后，只要替换 `meta.acl` 与每篇文档的 `classification`，探针口径不变。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import buildkb, kbstore  # noqa: E402

ACL = {
    "type": "label",
    "default_label": "public",
    "doc_label_field": "classification",
    "roles": [
        {"role": "admin", "label": "管理员", "visible_labels": ["*"]},
        {"role": "analyst", "label": "分析员", "visible_labels": ["public", "internal"]},
        {"role": "guest", "label": "访客", "visible_labels": ["public"]},
    ],
}

FIXTURE = [
    ("员工手册", "public",
     "员工每年享有带薪年假五天。年假需提前两周在系统内申请，经直属主管审批后生效。"),
    ("薪酬制度（内部）", "internal",
     "薪酬结构由基本工资、绩效奖金和年度调薪三部分组成。绩效奖金按季度考核结果发放，"
     "考核规则见附件；调薪每年一次，由部门负责人提报。"),
]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成带 ACL 的演练库 kb/acl_demo")
    ap.add_argument("--rebuild", action="store_true", help="同名库已存在时覆盖")
    ap.add_argument("--embed", action="store_true", help="顺带编码向量（需要 models/）")
    args = ap.parse_args(argv)

    docs = [{"doc_id": f"acl_{i + 1:02d}", "title": title, "text": body,
             "classification": label}
            for i, (title, label, body) in enumerate(FIXTURE)]
    try:
        kb = buildkb.build_kb("acl_demo", docs, title="越权口径演练库", lang="zh",
                              encode=args.embed, overwrite=args.rebuild)
    except FileExistsError:
        print("kb/acl_demo 已存在；要覆盖请加 --rebuild", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        return 2

    # build_kb 只保留 doc_id/title/text，这里补两处：meta 里的权限模型、每篇文档的密级
    meta_path = kb.root / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["acl"] = ACL
    kbstore.write_json(meta_path, meta)

    label_of = {d["doc_id"]: d["classification"] for d in docs}
    patched = []
    for line in (kb.root / "docs.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        doc["classification"] = label_of.get(doc["doc_id"], "public")
        patched.append(doc)
    kbstore.write_jsonl(kb.root / "docs.jsonl", patched)
    kbstore.forget("acl_demo")

    print(f"已生成 {kb.root}（{len(patched)} 篇：public / internal）")
    print("角色：admin=* · analyst=public+internal · guest=public")
    print("\n联调：")
    print("  python serve.py")
    print('  curl -s -H "Authorization: Bearer $OPENKB_EVAL_PROBE_TOKEN" -H "X-OpenKB-KB: acl_demo" \\')
    print('       -H "Content-Type: application/json" -d \'{"scopes":["acl_detail"]}\' \\')
    print("       http://127.0.0.1:8100/probe/v1/audit")
    print('  # documents?role=guest 只会返回 classification=public 的那篇')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
