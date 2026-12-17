"""S4 信封硬门禁：格式不合格直接抛错，不允许出包。

背景：曾两次把带额外字段的 FAIL 条目打进信封，被 S4 退回。
此后所有出包脚本必须先过这道门禁。
"""
from __future__ import annotations

import json
from pathlib import Path

# openkb.s3-s4.v2 的 UnitResult 只允许这四个字段（extra=forbid）
UNIT_RESULT_ALLOWED = {"unit_id", "status", "content_sha256", "validation_id"}
FAIL_ALLOWED = {"unit_id", "status"}
REPORT_REQUIRED = ["checked", "passed", "failed", "pass_rate", "unit_results", "failed_ids",
                   "replacements", "model_versions", "threshold_version", "calibration_version",
                   "score_semantics", "nli_backend", "no_llm_fallback"]
UNIT_REQUIRED = {"unit_id", "dataset", "difficulty", "question", "gold", "contexts", "track",
                 "metadata", "scenario", "source", "evaluation_k"}


class S4GateError(SystemExit):
    """门禁失败：不允许出包。"""


def assert_strict(env_path: Path | str, *, require_diagnostics: Path | None = None) -> dict:
    """校验信封格式；任何不合格直接退出，且不允许写包。"""
    p = Path(env_path)
    if not p.exists():
        raise S4GateError(f"[GATE] 信封不存在: {p}")
    env = json.loads(p.read_text(encoding="utf-8"))
    errs: list[str] = []

    if env.get("contract_version") != "openkb.s3-s4.v2":
        errs.append(f"contract_version 非 openkb.s3-s4.v2: {env.get('contract_version')}")
    if env.get("mode") != "formal":
        errs.append(f"mode 非 formal: {env.get('mode')}")

    rep = env.get("s3_report") or {}
    miss = [k for k in REPORT_REQUIRED if k not in rep]
    if miss:
        errs.append(f"s3_report 缺字段: {miss}")

    results = rep.get("unit_results") or []
    if not results:
        errs.append("unit_results 为空")

    # 核心：UnitResult 严格投影
    for r in results:
        extra = set(r) - UNIT_RESULT_ALLOWED
        if extra:
            errs.append(f"UnitResult 越界字段 {r.get('unit_id')}: {sorted(extra)}")
        if r.get("status") != "PASS":
            extra_f = set(r) - FAIL_ALLOWED
            if extra_f:
                errs.append(f"FAIL 条目越界字段 {r.get('unit_id')}: {sorted(extra_f)}")

    if rep.get("checked") != rep.get("passed", 0) + rep.get("failed", 0):
        errs.append(f"checked != passed+failed: {rep.get('checked')} vs "
                    f"{rep.get('passed')}+{rep.get('failed')}")

    units = env.get("units") or []
    for u in units:
        lack = UNIT_REQUIRED - set(u)
        if lack:
            errs.append(f"单元缺字段 {u.get('unit_id')}: {sorted(lack)}")

        # 规范 L433：relevance_grades 覆盖全部 gold_doc_ids，且 grade 只能 2/3
        gold = u.get("gold") or {}
        gids = set(gold.get("gold_doc_ids") or [])
        rg = gold.get("relevance_grades") or []
        rg_ids = {x.get("doc_id") for x in rg}
        if gids != rg_ids:
            errs.append(f"{u.get('unit_id')}: relevance_grades 未覆盖全部 gold_doc_ids "
                        f"(缺 {sorted(gids - rg_ids)} / 多 {sorted(rg_ids - gids)})")
        bad_g = [x.get("grade") for x in rg if x.get("grade") not in (2, 3)]
        if bad_g:
            errs.append(f"{u.get('unit_id')}: relevance_grades 出现非 2/3 分值 {bad_g}")

        # S4 要求：干扰文档必须进 contexts，否则 EVIDENCE_DOCUMENT_UNKNOWN
        ctx_ids = {x.get("doc_id") for x in (u.get("contexts") or [])}
        need_ids = gids | {x.get("doc_id") for x in (gold.get("ranking_annotations") or []) if x.get("doc_id")}
        if not need_ids <= ctx_ids:
            errs.append(f"{u.get('unit_id')}: contexts 缺文档 {sorted(need_ids - ctx_ids)}")

        # S4 入库要求：metadata.created_at 非空（空值会被规范化剔除，导致摘要不可复算）
        if not str((u.get("metadata") or {}).get("created_at") or "").strip():
            errs.append(f"{u.get('unit_id')}: metadata.created_at 为空或缺失")

        # 规范 L202/L433：ranking_annotations 只能 0/1，且 doc_id 不得与 gold 重复
        rk = gold.get("ranking_annotations") or []
        dup = {x.get("doc_id") for x in rk} & gids
        if dup:
            errs.append(f"{u.get('unit_id')}: ranking_annotations 与 gold_doc_ids 重复 {sorted(dup)}")
        bad_r = [x.get("grade") for x in rk if x.get("grade") not in (0, 1)]
        if bad_r:
            errs.append(f"{u.get('unit_id')}: ranking_annotations 出现非 0/1 分值 {bad_r}")

    # 失败诊断必须旁路存在
    if require_diagnostics is not None:
        dp = Path(require_diagnostics)
        nfail = sum(1 for r in results if r.get("status") != "PASS")
        if nfail and not dp.exists():
            errs.append(f"有 {nfail} 条 FAIL 但缺诊断文件: {dp}")
        elif nfail and dp.exists():
            lines = [l for l in dp.read_text(encoding="utf-8").splitlines() if l.strip()]
            if len(lines) < nfail:
                errs.append(f"诊断条数 {len(lines)} < FAIL 数 {nfail}")

    if errs:
        msg = "[GATE] 信封格式不合格，拒绝出包：\n  - " + "\n  - ".join(errs)
        raise S4GateError(msg)

    print(f"[GATE] 通过：{env['batch_id']} / {env['source_revision']} | "
          f"{rep['passed']}/{rep['checked']} pass_rate={rep['pass_rate']} | "
          f"FAIL {rep['failed']} 条严格投影合规")
    return env


def assert_zip(zip_path: Path | str) -> None:
    """出包后再从 zip 内部复验一次（防止打包后又改坏）。"""
    import zipfile
    z = Path(zip_path)
    with zipfile.ZipFile(z) as zf:
        envs = [n for n in zf.namelist() if n.endswith("source-envelope.formal.json")]
        if not envs:
            raise S4GateError(f"[GATE] 包内无信封: {z}")
        for n in envs:
            env = json.loads(zf.read(n).decode("utf-8"))
            for r in env["s3_report"]["unit_results"]:
                extra = set(r) - UNIT_RESULT_ALLOWED
                if extra:
                    raise S4GateError(f"[GATE] 包内 {n} 的 {r.get('unit_id')} 越界字段: {sorted(extra)}")
    print(f"[GATE] zip 复验通过：{z.name}")


