"""103695：找 98408/e1d902 两 doc 的受控原件（只读）。"""
import hashlib, json
from pathlib import Path
# 选样清单的原件路径前缀形态："20款产品/<产品>/xxx.md" —— 原件库位置探测
cands = [
    Path("/home/meta/maifast/private_corpora"),
    Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/received"),
]
hits = []
for base in cands:
    if not base.exists():
        continue
    for p in base.rglob("*.md"):
        rel = str(p)
        if "尊享e生" in rel or "中高端" in rel or "精选个人" in rel or "20款产品" in rel:
            hits.append(p)
print("候选原件文件:")
for p in hits[:20]:
    print("  ", p)
# doc 内容特征匹配：98408=ZXS-zgd-2025；e1d902=2024-jx-gr
targets = {"insurance-98408a17e7eb1dd597a9f988": "ZXS-zgd-2025", "insurance-e1d902b5d0cd43561ed6cf61": "2024-jx-gr"}
search_roots = [Path("/home/meta/maifast/private_corpora"), Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")]
found = {}
for base in search_roots:
    if not base.exists():
        continue
    for p in base.rglob("*"):
        if p.suffix.lower() in {".md", ".txt", ".json"} and p.stat().st_size < 3_000_000:
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for doc, marker in targets.items():
                if doc not in found and marker in txt and ("产品唯一标识" in txt or "产品资料" in txt):
                    found[doc] = (str(p), hashlib.sha256(p.read_bytes()).hexdigest(), len(txt))
print("\n内容特征命中:")
for doc, (path, sha, size) in found.items():
    print(f"  {doc}: {path} ({size} 字符) sha256={sha[:16]}…")
print("未命中:", [d for d in targets if d not in found])
