# -*- coding: utf-8 -*-
"""103905：五份文件补交 + 定向修订包打 zip（零模型调用）。

五份文件从受控根原样复制（不改动），逐份实算 SHA256；
对应关系=v2b 三包（staging 曾复制但打包器未收包，三包内均无这五份——已解包验证）。
"""
import hashlib
import json
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
STAGE = HERE / "r2_revision_103905"
BATCH = Path("/home/meta/maifast/private_corpora/d1_batch_103493")
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
FIVE = ["case_id_renumber_map_103695.json", "doc_mapping_103695_v2.json",
        "doc_authorization_audit_103695.json", "s3_handover_v2_manifest_103695.json",
        "s3_package_status_103695.json"]
ZIPS = {"d1_103695_subbatch_v2_1.zip": "QAD1-0122..0146（25 题）",
        "d1_103695_subbatch_v2_2.zip": "QAD1-0147..0171（25 题）",
        "d1_103695_subbatch_v2_3.zip": "QAD1-0172..0193（22 题）"}

sup = STAGE / "five_files_supplement"
sup.mkdir(parents=True, exist_ok=True)
rows = []
for f in FIVE:
    src = BATCH / f
    data = src.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    dst = sup / f
    dst.write_bytes(data)
    # 回读校验
    assert hashlib.sha256(dst.read_bytes()).hexdigest() == sha
    rows.append({"file": f, "size_bytes": len(data), "sha256": sha,
                 "origin": "受控根 d1_batch_103493/" + f, "byte_identical_copy": True})

supplement = {
    "schema_version": "qad1-103905-five-files-supplement/1",
    "demand": 103905,
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "why": "S3 离线复核指出：v2b 三包均引用但未实际包含以下五份文件。经解包验证：三包顶层仅 MANIFEST.json/SHA256SUMS.txt/batch_intake_index.json/request_archive_index.json/task_ledger.json，五份文件确不在包内（handover_v2_103695.py 曾复制到 staging 根，但 build_handover_package 打包器仅收 runs/ 与账本索引，未收 staging 根散文件）。",
    "relation_to_v2b_packages": {
        "note": "五份文件为 103695 编号核正/映射/审计/打包清单产物，与 v2b 三包的对应关系如下；本次按字节原样补交（SHA 与受控根一致）",
        "packages": [{"zip": z, "cases": c,
                      "sha256": hashlib.sha256((CWD / z).read_bytes()).hexdigest()} for z, c in ZIPS.items()],
        "per_file_role": {
            "case_id_renumber_map_103695.json": "72 题旧号新号四锚映射（old/new/run_dir/question_head）——三包内 candidates/task_ledger 的新号视图来源",
            "doc_mapping_103695_v2.json": "10 docs 的 doc_id→原件相对路径→raw_sha256 映射——三包 s3_intake 的 count_resolved 依据",
            "doc_authorization_audit_103695.json": "77 冻结任务逐项授权审计（全部落在授权语料 10 docs）——三包授权合规依据",
            "s3_handover_v2_manifest_103695.json": "v2b 三包打包 manifest（各包题号范围/count/sha256）",
            "s3_package_status_103695.json": "旧 v1 三包（已标待核正）与 v2b 新包的状态与替代关系",
        },
    },
    "files": rows,
}
(sup / "five_files_sha256.json").write_text(
    json.dumps(supplement, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

# 包内 SHA256SUMS（含 five_files_supplement 全部文件）
sums = []
for p in sorted(STAGE.rglob("*")):
    if p.is_file() and p.name != "SHA256SUMS.txt":
        sums.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(STAGE).as_posix()}")
(STAGE / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")

# 打 zip
zpath = CWD / "d1_103905_r2_revision.zip"
if zpath.exists():
    zpath.unlink()
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(STAGE.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(STAGE).as_posix())
zsha = hashlib.sha256(zpath.read_bytes()).hexdigest()
print("zip:", zpath)
print("zip sha256:", zsha, "| size:", zpath.stat().st_size)
print("\n五份补交文件：")
for r in rows:
    print(f"  {r['file']}  {r['sha256'][:16]}…  {r['size_bytes']}B")
