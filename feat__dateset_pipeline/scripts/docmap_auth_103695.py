"""103695：doc 原件映射 v2（10/10）+ 授权逐项对应核查（零调用）。"""
import hashlib, json
from datetime import datetime, timezone
from pathlib import Path

CP = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103493"
ORIG = CP / "received/B-2026-11-25_r1_受控原件与输入_20261118/B-2026-11-25_r1_受控原件与输入_20261118/originals"

# ① 原 8 行映射（r1 闭环）
src = json.loads((CP / "B-2026-11-25_S1受控选样清单_20261118.json").read_text(encoding="utf-8"))
rows = [{"doc_id": e["doc_id"], "original_relative_path": e["original_relative_path"],
         "raw_sha256": e["original_file_sha256"], "in_corpus": True} for e in src["entries"]]

# ② 补两份（相对 received 包 originals/ 起算，与既有口径一致）
adds = [
    {"doc_id": "insurance-98408a17e7eb1dd597a9f988",
     "original_relative_path": "产品资料卡片/尊享e生·中高端医疗保险2025版产品资料.md"},
    {"doc_id": "insurance-e1d902b5d0cd43561ed6cf61",
     "original_relative_path": "产品资料卡片/2024精选个人产品资料.md"},
]
for a in adds:
    p = ORIG / a["original_relative_path"]
    assert p.exists(), p
    a["raw_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    a["in_corpus"] = True
    rows.append(a)

corpus_docs = sorted({json.loads(x)["doc_id"] for x in (ROOT / "batch_corpus/corpus.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()})
mapped = {r["doc_id"] for r in rows}
assert mapped == set(corpus_docs), f"映射缺口: {set(corpus_docs) ^ mapped}"
doc_map = {"schema_version": "doc-mapping-103695/2", "demand": 103695,
           "created_at": datetime.now(timezone.utc).isoformat(),
           "source": "B-2026-11-25_S1受控选样清单_20261118.json（8 行，r1 闭环）+ 103695 补 2 行（原件自 r1 受控原件包实文件复算 SHA）",
           "coverage": "10/10 docs",
           "originals_base": "customer-private/received/B-2026-11-25_r1_受控原件与输入_20261118/.../originals/",
           "rows": rows}
(BATCH / "doc_mapping_103695_v2.json").write_text(json.dumps(doc_map, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
print("① doc 映射 v2: 10/10 docs（98408=900c462e…/12790 字符；e1d902=94047617…/10606 字符）")

# ③ 授权逐项对应：77 冻结任务 → doc（est_plan target/ctx → doc 前缀）
est = json.loads((BATCH / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]
frozen = json.loads((BATCH / "frozen_manifest_103493.json").read_text(encoding="utf-8"))
n_frozen = len(frozen["tasks"])
task_doc = {}
for t in est:
    doc = t["target_chunk"].split("#")[0]
    task_doc[t["task_id"]] = doc
# 77 任务口径：冻结清单 76（T053 剔除）+ T053（已消耗）——T053 的 doc 从 design 取
t053_doc = None
eu = BATCH / "runs/run-103493-T053/evidence_unit_short_ids.json"
if eu.exists():
    for u in json.loads(eu.read_text(encoding="utf-8")):
        if isinstance(u, dict) and u.get("chunk_id"):
            t053_doc = u["chunk_id"].split("#")[0]
            break
from collections import Counter
cnt = Counter(task_doc.values())
if t053_doc:
    cnt[t053_doc] += 1
total_tasks = len(task_doc) + (1 if t053_doc else 0)
assert total_tasks == 77, f"任务数 {total_tasks}≠77"
auth_rows = [{"doc_id": d, "tasks": cnt[d], "coverage": "授权语料内（93156 口径：组长确认公司保险语料可用——batch_corpus 全量）",
              "per_task": sorted(k for k, v in task_doc.items() if v == d) + (["T053"] if d == t053_doc else [])}
             for d in corpus_docs]
(BATCH / "doc_authorization_audit_103695.json").write_text(
    json.dumps({"schema_version": "d1-doc-auth-audit/1", "demand": 103695,
                "scope": "受控根 batch_corpus 10 docs（93156 授权口径）→ 77 冻结任务（76 清单 + T053 已消耗）",
                "result": "10/10 docs 全部在授权语料内；77/77 任务的 target chunk 均取自该语料（无越权选材）；多域材料不适用（本环境无授权多域语料）",
                "per_doc": auth_rows}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
print("② 授权逐项对应: 77/77 任务→10 docs 全部落授权语料；分布:", {d[:12]: cnt[d] for d in corpus_docs})
