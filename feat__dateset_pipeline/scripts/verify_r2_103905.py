# -*- coding: utf-8 -*-
"""103905：定向修订包实际解压复验（零模型调用）。"""
import hashlib
import json
import tempfile
import zipfile
from pathlib import Path

CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
BATCH = Path("/home/meta/maifast/private_corpora/d1_batch_103493")
ZPATH = CWD / "d1_103905_r2_revision.zip"
FIVE = ["case_id_renumber_map_103695.json", "doc_mapping_103695_v2.json",
        "doc_authorization_audit_103695.json", "s3_handover_v2_manifest_103695.json",
        "s3_package_status_103695.json"]
EXPECT_R2 = {"QAD1-0135", "QAD1-0138", "QAD1-0143", "QAD1-0147", "QAD1-0153", "QAD1-0156",
             "QAD1-0157", "QAD1-0160", "QAD1-0164", "QAD1-0165", "QAD1-0166",
             "QAD1-0175", "QAD1-0185", "QAD1-0189"}

ok = []
fail = []
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    with zipfile.ZipFile(ZPATH) as zf:
        zf.extractall(td)
        names = set(zf.namelist())
    # 1) SHA256SUMS 逐条复算
    for line in (td / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        sha, rel = line.split("  ", 1)
        p = td / rel
        got = hashlib.sha256(p.read_bytes()).hexdigest()
        (ok if got == sha else fail).append(f"SUMS {rel}")
    # 2) r2 单元：可解析+题号+digest 复算+必要键
    units = sorted((td / "r2_units").glob("*.json"))
    got_ids = set()
    for u in units:
        obj = json.loads(u.read_text(encoding="utf-8"))
        cid = obj["case_id"]
        got_ids.add(cid)
        for k in ("question", "paraphrases", "verification_facts", "gold_spans",
                  "diff", "fact_bindings", "recompute_digest", "revision"):
            assert k in obj, f"{cid} 缺 {k}"
        canon = json.dumps({"question": obj["question"], "paraphrases": obj["paraphrases"],
                            "verification_facts": obj["verification_facts"],
                            "gold_spans": obj["gold_spans"], "gold_doc_ids": obj["gold_doc_ids"]},
                           ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        d = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        assert d == obj["recompute_digest"]["digest"], f"{cid} digest 不一致"
        assert obj["model_calls"] == 0
    (ok if got_ids == EXPECT_R2 else fail).append(
        f"r2 题集 {len(got_ids)}=={len(EXPECT_R2)}" if got_ids == EXPECT_R2 else f"r2 题集差异 {got_ids ^ EXPECT_R2}")
    # 3) 包级文件可解析+0173 状态
    cs = json.loads((td / "case_status_103905.json").read_text(encoding="utf-8"))
    assert cs["r2_count"] == 14 and cs["r1_kept_open"] == ["QAD1-0173"]
    oi = json.loads((td / "open_items_103905.json").read_text(encoding="utf-8"))
    assert set(oi["items"].keys()) == {"boundary_overlap_0173", "source_ratio_anomaly_0189",
                                       "source_wording_redundancy_0185", "original_monthly_token_loss"}
    rm = json.loads((td / "revision_manifest.json").read_text(encoding="utf-8"))
    assert len(rm["cases"]) == 15 and rm["model_calls"] == 0
    (ok).append("包级文件（case_status/open_items/manifest）解析通过")
    # 4) 五份补交文件：与受控根字节一致
    sup = td / "five_files_supplement"
    for f in FIVE:
        a = hashlib.sha256((sup / f).read_bytes()).hexdigest()
        b = hashlib.sha256((BATCH / f).read_bytes()).hexdigest()
        (ok if a == b else fail).append(f"五份 {f} 与受控根一致" if a == b else f"五份 {f} 不一致!")
    fs = json.loads((sup / "five_files_sha256.json").read_text(encoding="utf-8"))
    assert len(fs["files"]) == 5 and len(fs["relation_to_v2b_packages"]["packages"]) == 3
    (ok).append("five_files_sha256.json 补交说明解析通过（5 文件+3 包对应）")
    # 5) 零凭据扫描（包内全部文本文件）
    cred_hits = []
    for p in td.rglob("*"):
        if p.is_file():
            t = p.read_text(encoding="utf-8", errors="ignore")
            for pat in ("glpat-", "ai_user:", "password=", "token="):
                if pat in t:
                    cred_hits.append(f"{p.name}:{pat}")
    (ok if not cred_hits else fail).append("凭据扫描零命中" if not cred_hits else f"凭据命中 {cred_hits}")
    # 6) zip 完整 sha
    zsha = hashlib.sha256(ZPATH.read_bytes()).hexdigest()
    print("zip sha256:", zsha)
    print("zip 内文件数:", len(names))

print(f"\n通过 {len(ok)} 项：")
for o in ok:
    print("  ✓", o)
if fail:
    print(f"\n失败 {len(fail)} 项：")
    for f_ in fail:
        print("  ✗", f_)
    raise SystemExit(1)
print("\n复验全部通过")
