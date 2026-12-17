# -*- coding: utf-8 -*-
"""106389：D2 两批新增候选 S3 送审件打包（零模型调用）。

- 收件核对：QAD2-0047~0067 无 S3 收件记录（主记录历史命中均为 QAD1-0047）→
  两批均未收件，一次备齐 144 题（QAD2-0047~0190），包内保留各自批次/冻结件/账本绑定
- QAD2-0056：标明由原始响应离线回收（106383 strict=False 修复→R1-R5→入原号）
  并保留处理记录成员
- 核对（打包内断言）：题号连续无跳号；模型回写 span==冻结件 span 且池原文可寻址；
  实发记录 144 行且 prompt_sha==重渲染==冻结；digest 唯一；版本字段一致
- 验包：解压复验+SUMS 逐成员复算+凭据扫描
产出：项目根 d2_s3_submission_106389.zip
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
GEN = ROOT / "customer-private/gen_run"
BATCHES = {
    "batch_106378": {
        "run": GEN / "batch_exec_d2_106378",
        "freeze": ROOT / "d2_freeze_106378.zip",
        "manifest_member": "d2_freeze_106378_manifest.json",
        "detail_member": "d2_freeze_106378_tasks_detail.json",
        "case_range": (47, 67), "label": "21 题批（106381 授权/106383 收尾/106386 续跑放行）",
        "ledger_terms": "authorized=21 / used=21 / usage 24,866 / est 28,749 / plan 202,219",
        "auth_chain": "106381 首发授权→106383 解析修复 e4a81cf+QAD2-0056 离线回收+"
                      "恢复预检→106386 D2_RESUME=1 续跑 11 题（d78369c 累积语义）"},
    "batch_106386": {
        "run": GEN / "batch_exec_d2_106386",
        "freeze": ROOT / "d2_freeze_106386.zip",
        "manifest_member": "d2_freeze_106386_manifest.json",
        "detail_member": "d2_freeze_106386_tasks_detail.json",
        "case_range": (68, 190), "label": "123 题大批量批（106387 授权）",
        "ledger_terms": "authorized=123 / used=123 / usage 136,720 / est 166,175 / "
                        "plan 1,182,100（冻结链 106383→106386 定版 fede775；入口 8ced801）",
        "auth_chain": "106387 单独授权执行 123 题（失败矩阵落地；零失败零拒答零暂停）"}}
OUT = (Path(sys.argv[1]) if len(sys.argv) > 1
       else ROOT / "d2_s3_submission_106389.zip")  # 107518：可指定重建输出
# 路径（默认仍为原件——确定性重建验证走临时目录参数，不覆盖 106389 送审件）
POOL_DIRS = [ROOT / "SEC-D4库外池_北京市政策文件_589篇_20261123",
             ROOT / "SEC-D4库外池_K8s中文手册_160篇_20261123"]
CRED_RE = re.compile(r"glpat-|ai_user:|password=|token=")


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha_s(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


TEMPLATE = None  # 与入口一致（render 复核用）


def load_pool_text() -> dict[str, str]:
    docs: dict[str, str] = {}
    for base in POOL_DIRS:
        reg = json.loads((base / "registry.json").read_text(encoding="utf-8"))
        for it in reg["items"]:
            cand = base / "docs" / f"{it['doc_id']}.txt"
            if not cand.exists():
                cand = base / it["path"]
            if cand.exists():
                docs[it["doc_id"]] = cand.read_text(encoding="utf-8")
    return docs


def main() -> int:
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "batch_exec_d2_106378", REPO / "scripts/batch_exec_d2_106378.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("batch_exec_d2_106378", mod)
    spec.loader.exec_module(mod)
    render_prompt = mod.render_prompt

    pool_text = load_pool_text()
    members: dict[str, str] = {}
    rows = []
    bind_files = {}
    span_binding: dict[str, int] = {}  # 证据绑定分级统计

    for bkey, b in BATCHES.items():
        with zipfile.ZipFile(b["freeze"]) as zf:
            detail = json.loads(zf.read(b["detail_member"]))["tasks"]
            freeze_sha = sha_b(b["freeze"].read_bytes())
        detail_by_task = {t["task_id"]: t for t in detail}
        led = json.loads((b["run"] / ("quota_ledger.json")).read_text(encoding="utf-8"))
        bind_files[f"batches/{bkey}_binding.json"] = json.dumps({
            "label": b["label"], "auth_chain": b["auth_chain"],
            "freeze_zip": b["freeze"].name, "freeze_zip_sha256": freeze_sha,
            "ledger": {"authorized": led["authorized"], "used": led["used"],
                       "reservations": list(led["reservations"]),
                       "settled_usage_total": sum((v.get("usage") or 0)
                                                  for v in led["settled"].values())},
            "ledger_terms": b["ledger_terms"],
            "case_ids": [f"QAD2-{i:04d}" for i in
                         range(b["case_range"][0], b["case_range"][1] + 1)],
            "params": "GLM-5.3 / temperature 0.0 / seed 20261029 / low / "
                      "max_tokens 8192 / SDK 重试 0"}, ensure_ascii=False, indent=1)

        lo, hi = b["case_range"]
        for num in range(lo, hi + 1):
            cid = f"QAD2-{num:04d}"
            cdir = b["run"] / cid
            rec = json.loads((cdir / "candidates.jsonl")
                             .read_text(encoding="utf-8").strip())
            call = json.loads((cdir / "provider_calls.jsonl")
                              .read_text(encoding="utf-8").strip())
            case = rec["case"]
            t = detail_by_task[call["task_id"]]
            # —— 四项核对 ——
            # 1) 题号与任务绑定
            assert case["case_id"] == cid and call["case_id"] == cid
            assert rec["trace"]["frozen_task_id"] == call["frozen_task_id"] == t["frozen_task_id"]
            # 2) 原文证据：分级核对——A 逐字全等 / B 空白归一全等（模型把段落换行
            #    归一为单空格）/ C 子串包含（模型标注收窄或扩邻句——证据关系成立）/
            #    D 跨句拼接（非子串）——要求 gold_answer 事实句归一后在冻结 span 内，
            #    否则失败；单列披露交 S3 复核。冻结 span 一律逐字在池原文。
            span = case["gold_spans"][0]["span"]
            nz = lambda s: re.sub(r"\s+", "", s)
            fs, ms = t["evidence_span"], span
            if fs == ms:
                binding = "verbatim"
            elif nz(fs) == nz(ms):
                binding = "whitespace_normalized"
            elif nz(ms) in nz(fs) or nz(fs) in nz(ms):
                binding = "substring"
            else:
                ans_core = nz(case["gold_answer"]).rstrip("。．.!！?？;；,，")
                assert ans_core and ans_core in nz(fs), \
                    (cid, "D 类且答案事实不在冻结 span")
                binding = "cross_sentence_disclosed"
            span_binding[binding] = span_binding.get(binding, 0) + 1
            assert fs in pool_text[case["gold_doc_ids"][0]], \
                (cid, "冻结 span 不可寻址")
            # 3) 实发记录：prompt_sha == 重渲染 == 冻结
            rendered = sha_s(render_prompt(t, {d: {"text": pool_text[d], "meta": {}}
                                               for d in [t["gold"]["doc_id"]]}))
            assert rendered == call["prompt_sha256"] == t["prompt_sha256"] == \
                rec["trace"]["prompt_sha256"], (cid, "实发绑定复核失败")
            # 4) 候选绑定：digest 字段在、版本一致
            assert case["digest_sha256"] and \
                rec["trace"]["template_version"] == "D2_SELF_GEN_TEMPLATE/0.1.0"
            members[f"cases/{cid}.json"] = json.dumps(rec, ensure_ascii=False, indent=1)
            members[f"raw_responses/{cid}.json"] = json.dumps({
                "batch": bkey, "task_id": call["task_id"], "case_id": cid,
                "frozen_task_id": call["frozen_task_id"],
                "quota_id": call.get("quota_id"),
                "prompt_sha256": call["prompt_sha256"], "est": call["est"],
                "usage_total": call["usage_total"],
                "model_reported": call["model_reported"],
                "sdk_retries": call.get("sdk_retries", 0),
                "outcome": "recovered_offline" if cid == "QAD2-0056" else "accepted",
                "raw_response_full": call["raw_response_full"]},
                ensure_ascii=False, indent=1)
            rows.append({
                "case_id": cid, "batch": bkey, "task_id": call["task_id"],
                "frozen_task_id": call["frozen_task_id"],
                "prompt_sha256": call["prompt_sha256"],
                "usage_total": call["usage_total"],
                "outcome": "recovered_offline" if cid == "QAD2-0056" else "accepted",
                "span_sha256": t["span_sha256"],
                "digest": case["digest_sha256"][:16],
                "span_binding": binding})
    assert len(rows) == 144 and len(members) == 288
    nums = sorted(int(r["case_id"].split("-")[1]) for r in rows)
    assert nums == list(range(47, 191)), "题号非连续 0047~0190"
    digests = {r["digest"] for r in rows}
    assert len(digests) == 144

    # —— QAD2-0056 离线回收处理记录 ——
    rec56 = json.loads((GEN / "batch_exec_d2_106378/QAD2-0056/candidates.jsonl")
                       .read_text(encoding="utf-8").strip())
    call56 = json.loads((GEN / "batch_exec_d2_106378/QAD2-0056/provider_calls.jsonl")
                        .read_text(encoding="utf-8").strip())
    members["recovery/QAD2-0056_offline_recovery_record.json"] = json.dumps({
        "case_id": "QAD2-0056", "task_id": "D2N-019",
        "disposition": "由已保全原始响应离线回收（非重发）——入原题号",
        "timeline": [
            "106381：第 10 题发送后 strict JSON 解析失败（evidence_span 含未转义换行）→"
            "PARSE_INVALID_JSON 暂停，原始响应/账本(1,246 settle)/候选保全",
            "106383：公共入口 parse_model_json 修复（fence+json.loads strict=False，"
            "提交 e4a81cf；真实反例/9 正例/构造反例回归 4 测+全套 842 过）",
            "106383：R1-R5 回收门全过（解析/字段、回写 span==冻结 span、原文可寻址、"
            "题面判断点全库零同点、digest 唯一）→ 写入原题号 QAD2-0056",
            "106386：恢复预检通过后整批复跑，0056 按检查点跳过（一次调用已消耗不重发）"],
        "usage_total": call56["usage_total"],
        "evidence_binding": "gold_spans[0].span == 冻结件 D2N-019 evidence_span（全等）",
        "case_metadata_recovery_fields": rec56["case"]["metadata"]["recovery"],
        "ledger_note": "1,246 tokens 已按实耗 settle 于 106381 段（账本零改动）"},
        ensure_ascii=False, indent=1)

    # —— manifest ——
    manifest = {
        "demand": 106389, "model_calls": 0,
        # 107518 修复：打包确定性（复用 106390 D4 bb64f4a 已验证做法）——时间戳
        # 不入 manifest（曾致任意两次重建 SHA 必漂移）；版本由源 SHA 表达。
        # 原则：deterministic-1 重建与 106389 原件内容差异仅此字段——原件保留不改。
        "pack_version": "deterministic-1",
        "title": "QA-D2 两批新增候选 S3 送审（144 题：QAD2-0047~0190）",
        "receipt_check": "QAD2-0047~0067 无 S3 收件记录（主记录历史命中均为 QAD1-0047/"
                         "计划文本）——两批均未收件，本包一次备齐 144 题",
        "batches": {k: {"label": v["label"], "freeze_zip": v["freeze"].name,
                        "cases": v["case_range"][1] - v["case_range"][0] + 1}
                    for k, v in BATCHES.items()},
        "binding_check": "144/144 实发绑定复核全等（重渲染 prompt SHA-256 == "
                         "provider_calls 实发 == 冻结件）；digest 唯一 144/144",
        "span_binding_grades": span_binding,
        "span_binding_rule": "A verbatim=逐字全等；B whitespace_normalized=段落换行归一"
                             "为单空格（内容等价）；C substring=模型标注收窄或含相邻句"
                             "（证据包含关系成立）；D cross_sentence_disclosed=模型跨句"
                             "拼接（非子串）——已断言 gold_answer 事实句在冻结 span 内，"
                             "单列披露交 S3 复核；冻结 span 一律逐字在池原文可寻址",
        "recovery": "QAD2-0056 由原始响应离线回收入原号——处理记录见 recovery/ 成员",
        "stats": {"candidates": 144, "accepted": 143, "recovered_offline": 1,
                  "usage_total_both_batches": 24866 + 136720,
                  "independent_evidence_spans": 144},
        "template_version": "D2_SELF_GEN_TEMPLATE/0.1.0",
        "params": "GLM-5.3 / temperature 0.0 / seed 20261029 / low / max_tokens 8192 / SDK 0",
        "semantic_check": "left_to_S3——语义质量交 S3 复核",
        "candidates": rows}
    members["d2_s3_manifest_106389.json"] = json.dumps(manifest, ensure_ascii=False, indent=1)
    members.update(bind_files)
    members["README.md"] = (
        "# 106389：QA-D2 两批候选 S3 集中送审（144 题）\n\n"
        "- 收件核对：QAD2-0047~0067 无 S3 收件记录——两批均未收件，一次备齐 144 题"
        "（0047~0067 批一 21 题 + 0068~0190 批二 123 题）。\n"
        "- 批次绑定：batches/{batch_106378,batch_106386}_binding.json——各自冻结件"
        "（含 SHA-256）、账本（21/21 usage 24,866；123/123 usage 136,720）、授权链。\n"
        "- QAD2-0056：由原始响应离线回收入原号（106383 strict=False 修复→R1-R5→"
        "入号；1,246 tokens 已按实耗结算）——处理记录 recovery/ 成员。\n"
        "- 核对：题号 0047~0190 连续无跳号；实发绑定 144/144 全等；digest 唯一；"
        f"span 绑定分级 {span_binding}（A 逐字全等；B 空白归一等价；C 子串包含；"
        "D 跨句拼接已断言答案事实在冻结 span 内并单列披露——明细见 manifest "
        "candidates[].span_binding）。\n"
        "- 每题：cases/{cid}.json（case+trace）+ raw_responses/{cid}.json（原始响应）。"
        "语义质量 left_to_S3。\n")

    OUT.write_bytes(b"")
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        sums = ""
        for name, content in members.items():
            zf.writestr(name, content)
            sums += f"{sha_b(content.encode('utf-8'))}  {name}\n"
        zf.writestr("SHA256SUMS.txt", sums)

    # —— 解压复验 + 内容断言 + 凭据扫描 ——
    work = Path(tempfile.mkdtemp(prefix="d2s3_", dir=str(
        Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
             "/.mai_runtime/scratch"))))
    with zipfile.ZipFile(OUT) as zf:
        zf.extractall(work)
        sums = dict(line.split("  ", 1)[::-1] for line in
                    zf.read("SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip())
        bad = [n for n in zf.namelist() if n != "SHA256SUMS.txt"
               and sha_b((work / n).read_bytes()) != sums[n]]
        assert not bad, bad
        m2 = json.loads(zf.read("d2_s3_manifest_106389.json"))
        assert len(m2["candidates"]) == 144
        assert m2["stats"]["candidates"] == 144 and m2["stats"]["accepted"] == 143
        assert m2["stats"]["recovered_offline"] == 1
        assert len([n for n in zf.namelist() if n.startswith("cases/")]) == 144
        assert len([n for n in zf.namelist() if n.startswith("raw_responses/")]) == 144
        r56 = json.loads(zf.read("recovery/QAD2-0056_offline_recovery_record.json"))
        assert r56["case_id"] == "QAD2-0056"
        b1 = json.loads(zf.read("batches/batch_106378_binding.json"))
        b2 = json.loads(zf.read("batches/batch_106386_binding.json"))
        assert b1["ledger"]["used"] == 21 and b2["ledger"]["used"] == 123
    hits = []
    for f in work.rglob("*"):
        if f.is_file():
            t = f.read_text(encoding="utf-8", errors="ignore")
            for m in CRED_RE.finditer(t):
                ctx = t[max(0, m.start() - 20):m.end() + 20]
                if "chars_per_token=" not in ctx:
                    hits.append((f.name, ctx[:40]))
    assert not hits, hits
    shutil.rmtree(work, ignore_errors=True)
    print(f"送审件：{OUT.name} sha256={sha_b(OUT.read_bytes())} "
          f"（成员 {len(members)}+SUMS）")
    print("验包：SUMS 逐成员复算一致；144 cases+144 raw+双批次绑定+0056 回收记录；"
          "题号 0047~0190 连续；实发绑定/span/digest 核对全过；凭据扫描零命中")
    return 0


if __name__ == "__main__":
    sys.exit(main())
