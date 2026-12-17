"""S3 批量产线：S2 交付包 -> 双验 -> 送审信封 + 交接包。

用法：
  # 全量（真跑 NLI + 反向验证）
  python src/s3_produce.py --base <S2包.zip> --batch-id B-xxx --rev xxx \
      --workers 2 --reverse-samples 3 --reverse-policy majority --threshold 0.80

  # 双包布局（原包 + 补件）
  python src/s3_produce.py --base <原包.zip> --supp <补件.zip> ...

  # 仅装配（复用 verify_results.csv，不调模型）
  python src/s3_produce.py --base ... --batch-id ... --rev ... --assemble-only

产线阶段：
  1 校验入参 SHA-256 与 zip 完整性
  2 布局识别与合并（candidates / S2 信封+侧车）
  3 并发双验：NLI（本地）+ 反向验证（API，默认 3 次采样）
  4 单题判定（NLI ∧ 反向双通过）+ 批次门槛
  5 信封装配（摘要求值、签发 validation_id）
  6 自检 20 项
  7 打包 + SHA256SUMS
"""
from __future__ import annotations

import argparse
import os
import ast
import concurrent.futures as cf
import csv
import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

# 已并入主仓（2026-12-13，原 s3_pipeline/ 独立交付布局）：
# - 以包模块方式运行（python -m openkb_eval.datasets.builder.s3_verify.s3_produce）无需引导；
# - 脚本直跑时把仓库 src/ 加入 sys.path（可用 S3_SRC 覆盖），使 openkb_eval.* 命名空间可解析。
_S3_HERE = Path(__file__).resolve()
_S3_SRC = Path(os.environ.get("S3_SRC") or _S3_HERE.parents[4])
if _S3_SRC.is_dir() and str(_S3_SRC) not in sys.path:
    sys.path.insert(0, str(_S3_SRC))
try:
    from .s4_normalize import content_sha256, normalize_unit  # type: ignore # noqa: E402
except ImportError:  # 脚本直跑（无包上下文）时按平级模块导入
    from s4_normalize import content_sha256, normalize_unit  # noqa: E402


def _s3_repo_root() -> Path:
    """向上定位仓库根（含 pyproject.toml），作为 ROOT 默认值（S3_ROOT 可覆盖）。"""
    for _p in _S3_HERE.parents:
        if (_p / "pyproject.toml").is_file():
            return _p
    return _S3_HERE.parents[4]


ROOT = Path(os.environ.get("S3_ROOT") or _s3_repo_root())
CONFIG_PATH = Path(os.environ.get("S3_CONFIG") or (ROOT / "configs" / "s3_probe_v2.json"))
THRESHOLD = 0.80
NLI_CONF = 0.9
NLI_MODEL = "MoritzLaurer/mDeBERTa-v3-base-mnli-xnli@8adb042d524ecd5c26d3e3ba0e3fbcf7e2d0864c"
ANSWER_MODEL = "MiniMax-M3.1-Flash"
REQUIRED_REPORT = ["checked", "passed", "failed", "pass_rate", "unit_results", "failed_ids",
                   "replacements", "model_versions", "threshold_version", "calibration_version",
                   "score_semantics", "nli_backend", "no_llm_fallback"]
UNIT_FIELDS = {"unit_id", "dataset", "difficulty", "question", "gold", "contexts", "track",
               "metadata", "scenario", "source", "evaluation_k"}
UNIT_RESULT_FIELDS = {"unit_id", "status", "content_sha256", "validation_id"}


# ---------- 工具 ----------
def sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def span_text(s) -> str:
    if isinstance(s, str):
        return s.strip()
    if isinstance(s, dict):
        return str(s.get("span") or "").strip()
    return ""


def parse_list(text: str) -> list:
    if not text:
        return []
    try:
        v = ast.literal_eval(text)
        return list(v) if isinstance(v, (list, tuple)) else []
    except (ValueError, SyntaxError):
        return []


def difficulty_of(question: str, n_points: int) -> str:
    q = len(question or "")
    if n_points <= 2 and q <= 80:
        return "easy"
    if n_points <= 4 and q <= 160:
        return "medium"
    return "hard"


# ---------- 1 入参 ----------
def stage_verify(args) -> dict:
    out = {}
    for label, path, want in (("base", args.base, args.base_sha),
                              ("supp", args.supp, args.supp_sha)):
        if not path:
            continue
        p = Path(path)
        if not p.exists():
            raise SystemExit(f"[1] 文件不存在: {p}")
        got = sha_file(p)
        if want and got != want.lower():
            raise SystemExit(f"[1] {label} 包 SHA 不一致\n  声明 {want}\n  实算 {got}")
        with zipfile.ZipFile(p) as zf:
            bad = zf.testzip()
            if bad:
                raise SystemExit(f"[1] {label} 包损坏: {bad}")
        out[label] = {"path": str(p), "sha256": got, "size": p.stat().st_size}
        print(f"[1] {label}: {p.name} ({p.stat().st_size} B) sha={got[:16]}… OK")
    return out


# ---------- 2 合并 ----------
def stage_merge(args, workdir: Path) -> dict:
    base_dir, supp_dir = workdir / "base", workdir / "supp"
    base_dir.mkdir(parents=True, exist_ok=True)
    supp_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.base) as zf:
        zf.extractall(base_dir)

    # ---- 布局 A：单包交付（candidates/<case>.json 每题一份，自带 trace/要点/分级）----
    per_case = sorted(base_dir.rglob("candidates/*.json"))
    if per_case:
        cases, supp, grades = {}, {}, {}
        for f in per_case:
            d = json.loads(f.read_text(encoding="utf-8"))
            cid = d.get("case_id") or f.stem
            cases[cid] = d
            supp[cid] = d                      # 让 trace_chunks 成为证据面
            rg = (d.get("fields") or {}).get("relevance_grades")
            if rg:
                grades[cid] = rg
        print(f"[2] 单包交付布局：{len(cases)} 题（每题自带 trace/要点/分级）")
        return {"cases": cases, "supp": supp, "grades": grades, "layout": "delivery"}

    # ---- 布局 B：原包 + 补件包 ----
    if not args.supp:
        raise SystemExit("[2] 原包内既无 candidates/*.json 也无 candidates*.jsonl，且未提供 --supp")
    with zipfile.ZipFile(args.supp) as zf:
        zf.extractall(supp_dir)

    cand_files = list(base_dir.rglob("candidates*.jsonl"))
    if not cand_files:
        raise SystemExit("[2] 原包内找不到 candidates*.jsonl")
    cases = {}
    for line in cand_files[0].read_text(encoding="utf-8").splitlines():
        if line.strip():
            o = json.loads(line)
            cases[o["case_id"]] = o

    supp = {}
    for f in sorted(supp_dir.rglob("*.json")):
        if f.name.startswith("relevance_grades") or f.name.startswith("已验"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and d.get("case_id"):
            supp[d["case_id"]] = d

    grades = {}
    gfile = next(iter(supp_dir.rglob("relevance_grades*.json")), None)
    if gfile:
        grades = json.loads(gfile.read_text(encoding="utf-8")).get("grades", {})

    print(f"[2] 原包 {len(cases)} 题 | 补件 {len(supp)} 题 | grades {len(grades)} 条")
    unmapped = [c for c in supp if c not in cases]
    if unmapped:
        raise SystemExit(f"[2] 补件题号在原包中找不到: {unmapped}")
    return {"cases": cases, "supp": supp, "grades": grades}


# ---------- 3 双验 ----------
def guess_doc_id(chunk_text: str, gids: list[str], gold_text: dict) -> str | None:
    """trace 选块可能不带 doc_id，按正文归属推断。"""
    if len(gids) == 1:
        return gids[0]
    probe = (chunk_text or "")[:80]
    for d in gids:
        if probe and probe in (gold_text.get(d) or ""):
            return d
    return gids[0] if gids else None


def build_evidence(case: dict, sp: dict | None) -> tuple[str, str, str]:
    """返回 (scope, ev_text, ev_json)。证据面优先用补件 trace 选块。"""
    gids = case.get("gold_doc_ids") or []
    if not gids:
        gids = [d.get("doc_id") for d in (case.get("doc_versions") or []) if d.get("doc_id")]
    gold_text = case.get("gold_doc_text") or {}
    by_doc: dict[str, list[str]] = {}
    if sp and sp.get("trace_chunks"):
        for t in sp["trace_chunks"]:
            doc = t.get("doc_id") or guess_doc_id(t.get("text", ""), gids, gold_text)
            if not doc:
                continue
            by_doc.setdefault(doc, [])
            if t["text"] not in by_doc[doc]:
                by_doc[doc].append(t["text"])
        scope = "trace_chunks"
    else:
        for s in (sp.get("gold_spans") if sp else case.get("gold_spans")) or []:
            doc = s.get("doc_id") if isinstance(s, dict) else (gids[0] if gids else None)
            txt = span_text(s)
            if doc and txt:
                by_doc.setdefault(doc, [])
                if txt not in by_doc[doc]:
                    by_doc[doc].append(txt)
        scope = "gold_spans"
    ev_text = "\n\n".join("\n\n".join(v) for v in by_doc.values())
    ev_json = json.dumps([{"doc_id": k, "text": "\n\n".join(v)} for k, v in by_doc.items()],
                         ensure_ascii=False)
    return scope, ev_text, ev_json


def points_of(case: dict, sp: dict | None) -> list[str]:
    src = (sp.get("answer_points") if sp else None) or case.get("answer_points") or []
    out = [(x if isinstance(x, str) else str(x.get("point") or "")).strip() for x in src]
    return [p for p in out if p]


def stage_verify_units(args, merged: dict, workdir: Path) -> dict:
    from openkb_eval.datasets.builder.s3_verify.s3_backends import ChatBackend, LocalNliBackend
    from openkb_eval.datasets.builder.s3_verify.s3_models import S3Config
    from openkb_eval.datasets.builder.s3_verify.s3_runtime import model_runtime
    import httpx

    cases, supp = merged["cases"], merged["supp"]
    cache = workdir / "verify_results.csv"
    done = {}
    if cache.exists():
        with cache.open(encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                if None not in r:
                    done[r["case_id"]] = r
    todo = [c for c in sorted(cases) if c not in done]
    if args.limit:
        todo = todo[:args.limit]
    print(f"[3] 待验 {len(todo)} / {len(cases)}（缓存 {len(done)}）")
    if not todo:
        return done

    cfg = S3Config.model_validate(
        {**json.loads(CONFIG_PATH.read_text(encoding="utf-8")),
         "nli_device": args.nli_device}
    ).model_copy(update={
        "max_model_calls": 100000, "max_total_tokens": 10 ** 9,
        "request_token_ceiling": 40000, "diagnostic_only": True,
        "budget_ledger_path": str(workdir / "budget.json"),
        "budget_scope": f"produce-{args.batch_id}",
    })
    cfg, url, key, timeout = model_runtime(cfg)

    nli = LocalNliBackend(ChatBackend(cfg, httpx.Client(timeout=timeout, trust_env=False),
                                      url, key, retries=0))
    nli_lock = __import__("threading").Lock()

    def one(cid: str) -> dict:
        c = cases[cid]
        sp = supp.get(cid)
        scope, ev_text, ev_json = build_evidence(c, sp)
        pts = points_of(c, sp)
        bad, detail = [], []
        for p in pts:
            try:
                with nli_lock:
                    d = nli.entail(ev_text, p)
                ok = d.label == "entailment" and d.confidence >= NLI_CONF
                detail.append(f"{d.label}:{d.confidence:.3f}{'' if ok else '✗'}")
                if not ok:
                    bad.append(p[:40])
            except Exception as exc:  # noqa: BLE001
                detail.append(f"ERR:{type(exc).__name__}")
                bad.append(p[:40])
        nli_passed = bool(pts) and not bad
        row = dict(case_id=cid, evidence_scope=scope, evidence_len=len(ev_text), points_n=len(pts),
                   nli_passed=nli_passed, nli_detail="|".join(detail))
        # 反向验证：多次采样（作答随机性），按策略定判
        samples, votes = [], 0
        errs = 0
        with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as cl:
            b = ChatBackend(cfg, cl, url, key, retries=1)
            for k in range(max(1, args.reverse_samples)):
                try:
                    ans = b.answer(c["question"], ev_json)
                    cmp = b.compare(ans.answer, pts, None)
                    ok = bool(ans.answerable and all(cmp.coverage) and not cmp.contradicts)
                    samples.append({"run": k + 1, "answerable": ans.answerable,
                                    "coverage": list(cmp.coverage), "contradicts": cmp.contradicts,
                                    "passed": ok})
                    votes += 1 if ok else 0
                except Exception as exc:  # noqa: BLE001  单次失败不整题判错
                    errs += 1
                    samples.append({"run": k + 1, "error": type(exc).__name__, "passed": False})
        n = len(samples)
        good = n - errs
        if good == 0:
            row.update(reverse_answerable="", reverse_coverage="", reverse_contradicts="",
                       reverse_passed=f"ERR:{samples[0].get('error', 'BackendError')}",
                       reverse_samples=json.dumps(samples, ensure_ascii=False),
                       reverse_votes="", final="ERROR")
        else:
            # 计票以「计划样本数」为准：报错的样本不算通过票。
            # majority = 3 次中至少 2 票通过（与交接说明一致）
            planned = max(1, args.reverse_samples)
            if args.reverse_policy == "any":
                rp = votes >= 1
            elif args.reverse_policy == "all":
                rp = votes == planned
            else:  # majority
                rp = votes * 2 > planned
            last = next(s for s in reversed(samples) if "coverage" in s)
            row.update(reverse_answerable=last["answerable"], reverse_coverage=last["coverage"],
                       reverse_contradicts=last["contradicts"], reverse_passed=rp,
                       reverse_samples=json.dumps(samples, ensure_ascii=False),
                       reverse_votes=f"{votes}/{planned}票" + (f"(err {errs})" if errs else ""),
                       final="PASS" if (nli_passed and rp) else "FAIL")
        return row

    fields = ["case_id", "evidence_scope", "evidence_len", "points_n", "nli_passed", "nli_detail",
              "reverse_answerable", "reverse_coverage", "reverse_contradicts", "reverse_passed",
              "reverse_samples", "reverse_votes", "final"]
    isnew = not cache.exists()
    with cache.open("a", encoding="utf-8-sig" if isnew else "utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        if isnew:
            w.writeheader()
        with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(one, c): c for c in todo}
            for i, fut in enumerate(cf.as_completed(futs), 1):
                try:
                    row = fut.result()
                except Exception as exc:  # noqa: BLE001
                    row = dict(case_id=futs[fut], final="ERROR", reverse_passed=f"ERR:{type(exc).__name__}")
                    row = {k: row.get(k, "") for k in fields}
                w.writerow(row)
                fh.flush()
                print(f"    [{i}/{len(todo)}] {row['case_id']} -> {row['final']}", flush=True)
                done[row["case_id"]] = row
    return done


# ---------- 5 信封 ----------
def stage_envelope(args, merged: dict, results: dict, inputs: dict, workdir: Path,
                   prev_env: Path | None) -> Path:
    cases, supp, grades = merged["cases"], merged["supp"], merged["grades"]
    prev_units = {}
    if prev_env and prev_env.exists():
        prev_units = {u["unit_id"]: u for u in json.loads(prev_env.read_text(encoding="utf-8"))["units"]}

    # 排序文档快照（干扰文档，用于 nDCG；S4 要求必须进 contexts）
    rank_snap = {}
    for cand in (workdir / "base").rglob("排序文档快照.json"):
        try:
            rank_snap = json.loads(cand.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            rank_snap = {}
        break

    units, unit_results, diagnostics = [], [], []
    for cid in sorted(cases):
        c = cases[cid]
        sp = supp.get(cid)
        m = results.get(cid) or {}
        fields = c.get("fields") or {}
        gids = c.get("gold_doc_ids") or [d.get("doc_id") for d in (c.get("doc_versions") or []) if d.get("doc_id")]
        pts = points_of(c, sp)
        spans = [{"doc_id": (s.get("doc_id") if isinstance(s, dict) else (gids[0] if gids else None)),
                  "span": span_text(s)} for s in ((sp.get("gold_spans") if sp else c.get("gold_spans")) or [])]
        spans = [s for s in spans if s["span"] and s["doc_id"]]

        rg = c.get("relevance_grades") or grades.get(cid)
        if not rg and cid in prev_units:
            rg = prev_units[cid]["gold"]["relevance_grades"]
        if not rg:
            rg = [{"doc_id": d, "grade": 3} for d in gids]

        if sp and (sp.get("fields") or {}).get("difficulty") not in (None, "", "absent"):
            diff, dsrc = sp["fields"]["difficulty"], "S2 补件包生成期记录"
        elif cid in prev_units and prev_units[cid].get("difficulty") in ("easy", "medium", "hard"):
            diff, dsrc = prev_units[cid]["difficulty"], "上一轮已送审信封沿用（S4 已接受）"
        else:
            diff = difficulty_of(c["question"], len(pts))
            dsrc = "heuristic-points-question-length-v1（非人工标注）"

        grouped: dict[str, list[str]] = {}
        for s in spans:
            grouped.setdefault(s["doc_id"], [])
            if s["span"] not in grouped[s["doc_id"]]:
                grouped[s["doc_id"]].append(s["span"])
        contexts = [{"doc_id": d, "text": "\n\n".join(v), "title": d} for d, v in grouped.items()]
        for rid in [x.get("doc_id") for x in (c.get("ranking_annotations") or [])]:
            if not rid or any(x["doc_id"] == rid for x in contexts):
                continue
            ent = rank_snap.get(rid) or {}
            txt = (ent.get("text") or "").strip()
            if txt:
                contexts.append({"doc_id": rid, "text": txt, "title": rid})

        unit = {
            "unit_id": cid, "dataset": "QA-D1", "difficulty": diff, "question": c["question"],
            "gold": {"answer_points": pts, "gold_doc_ids": gids, "relevance_grades": rg,
                     "ranking_annotations": [
                         {"doc_id": x.get("doc_id"), "grade": x.get("grade")}
                         for x in (c.get("ranking_annotations") or [])
                         if x.get("doc_id") and x.get("grade") in (0, 1)
                     ],
                     "expected_refusal": False,
                     "absence_reason": None, "gold_spans": spans},
            "contexts": contexts, "track": "PRIVATE",
            "metadata": {
                "generation_model": fields.get("generation_model", "GLM-5.3"),
                "difficulty_source": dsrc,
                "dual_verification": {
                    "nli_passed": str(m.get("nli_passed")) == "True",
                    "reverse_passed": str(m.get("reverse_passed")) == "True",
                    "reverse_coverage": parse_list(m.get("reverse_coverage", "")),
                    "answer_model": ANSWER_MODEL,
                },
                "domain": fields.get("domain"), "lang": fields.get("lang", "zh"),
                "created_at": fields.get("created_at"),
                "batch_source": args.label_supp if sp else args.label_base,
            },
            "scenario": "同域", "source": "synthetic", "evaluation_k": 5,
        }

        if m.get("final") == "PASS":
            sha = content_sha256(normalize_unit(unit))
            units.append(unit)
            unit_results.append({"unit_id": cid, "status": "PASS", "content_sha256": sha,
                                 "validation_id": f"{args.batch_id}:QA-D1:{cid}@{sha[:12]}"})
        else:
            # openkb.s3-s4.v2 的 UnitResult 是 extra=forbid。失败原因和
            # 双验细节必须保留在旁路证据中，不能塞进正式信封。
            unit_results.append({"unit_id": cid, "status": "FAIL"})
            diagnostics.append({
                "unit_id": cid,
                "reason": ("NLI 未通过" if str(m.get("nli_passed")) != "True" else "")
                          + ("；" if str(m.get("nli_passed")) != "True"
                             and str(m.get("reverse_passed")) != "True" else "")
                          + ("反向验证未通过" if str(m.get("reverse_passed")) != "True" else ""),
                "nli_detail": m.get("nli_detail", ""),
                "reverse_coverage": m.get("reverse_coverage", ""),
                "reverse_votes": m.get("reverse_votes", ""),
            })

    passed = sum(1 for r in unit_results if r["status"] == "PASS")
    failed = len(unit_results) - passed
    env = {
        "contract_version": "openkb.s3-s4.v2", "mode": "formal",
        "batch_id": args.batch_id, "source_revision": args.rev,
        "units": units,
        "s3_report": {
            "checked": len(unit_results), "passed": passed, "failed": failed,
            "pass_rate": round(passed / len(unit_results), 4),
            "unit_results": unit_results,
            "failed_ids": [r["unit_id"] for r in unit_results if r["status"] == "FAIL"],
            "replacements": [],
            "model_versions": {"answer_model": ANSWER_MODEL, "nli_model": NLI_MODEL},
            "threshold_version": "nli-entailment-0.9-20261209",
            "calibration_version": "nli-0.9-not-calibrated-20261209",
            "score_semantics": "softmax_entailment_score_selected_premise_hypothesis_pair",
            "nli_backend": "local", "no_llm_fallback": True,
            "code_version": "openkb-eval 0.1.0.dev0 + fork-patch-1/2 (2026-12-09)",
            "config_version": "s3_probe_v2@f4055a553537",
        },
        "source_manifest": {
            "note": "本批发布双验全部通过的单元；未通过见 s3_report.failed_ids。",
            "inputs": inputs,
            "denominator": {"full": len(unit_results), "published": passed, "excluded": failed,
                            "threshold": THRESHOLD},
        },
        "checksums": {},
        "warnings": [
            "NLI 未做正式校准冻结：calibration_version 标注 not-calibrated，不得据此外推为已校准概率。",
            "NLI 置信度阈值 0.9 为 S3 自设；规范 L455 仅要求标签为 entailment，未给数值阈值。",
            "部分 difficulty 为可复现启发式占位（metadata.difficulty_source 标注），非人工分层标注。",
            "反向验证为单次采样，存在采样抖动；采样策略待固化。",
            "source 统一填 synthetic（原文为公开法规/条款，题面与答案为模型生成）。",
        ],
    }
    (workdir / "失败诊断详情.jsonl").write_text(
        "\n".join(json.dumps(d, ensure_ascii=False) for d in diagnostics) + ("\n" if diagnostics else ""),
        encoding="utf-8")
    p = workdir / "envelope" / "source-envelope.formal.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(env, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[5] 信封 -> {p.name} | 发布 {passed} | checked {len(unit_results)} | "
          f"pass_rate {passed/len(unit_results):.4f} | 门槛 {'达标' if passed/len(unit_results) >= THRESHOLD else '未达标'}")
    return p


# ---------- 6 自检 ----------
def stage_validate(env_path: Path, threshold: float = 0.80) -> bool:
    env = json.loads(env_path.read_text(encoding="utf-8"))
    rep, units = env["s3_report"], env["units"]
    ok = True

    def chk(name, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print(f"    [{'OK' if cond else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")

    chk("contract/mode", env["contract_version"] == "openkb.s3-s4.v2" and env["mode"] == "formal")
    chk("15 字段齐备", all(k in rep for k in REQUIRED_REPORT))
    chk("checked=passed+failed", rep["checked"] == rep["passed"] + rep["failed"])
    chk("pass_rate 一致", abs(rep["pass_rate"] - rep["passed"] / rep["checked"]) < 1e-9)
    chk(f"pass_rate>={threshold}", rep["pass_rate"] >= threshold, str(rep["pass_rate"]))
    st = {r["unit_id"]: r["status"] for r in rep["unit_results"]}
    chk("发布全 PASS", all(st.get(u["unit_id"]) == "PASS" for u in units))
    chk("units==passed", len(units) == rep["passed"])
    extra_result_fields = {
        r["unit_id"]: sorted(set(r) - UNIT_RESULT_FIELDS)
        for r in rep["unit_results"] if set(r) - UNIT_RESULT_FIELDS
    }
    chk("UnitResult 无额外字段", not extra_result_fields,
        str(extra_result_fields) if extra_result_fields else f"{len(rep['unit_results'])}/{len(rep['unit_results'])}")
    mv = rep.get("model_versions") or {}
    chk("model_versions", bool(mv.get("answer_model")) and bool(mv.get("nli_model")))
    chk("no_llm_fallback", rep.get("no_llm_fallback") is True)
    chk("nli_backend=local", rep.get("nli_backend") == "local")
    chk("score_semantics", rep.get("score_semantics") != "uncalibrated_probability")
    mism = [u["unit_id"] for u in units
            if content_sha256(normalize_unit(u))
            != next(r for r in rep["unit_results"] if r["unit_id"] == u["unit_id"])["content_sha256"]]
    chk("摘要可复算", not mism, f"{mism}" if mism else f"{len(units)}/{len(units)}")
    vids = [r["validation_id"] for r in rep["unit_results"] if r["status"] == "PASS"]
    pat = re.compile(r"^.+:QA-D1:QAD1-\d+@[0-9a-f]{12}$")
    chk("validation_id 格式", all(pat.match(v) for v in vids))
    chk("validation_id 唯一", len(set(vids)) == len(vids))
    chk("单元 11 字段", all(UNIT_FIELDS <= set(u) for u in units))
    # S4 入库口径要求 metadata.created_at 非空；空值会被规范化剔除，导致摘要不可复算
    missing_created = [
        u["unit_id"] for u in units
        if not str((u.get("metadata") or {}).get("created_at") or "").strip()
    ]
    chk("metadata.created_at 非空", not missing_created,
        f"{len(missing_created)} 个缺失，例 {missing_created[:5]}")

    chk("difficulty 合法", all(u["difficulty"] in ("easy", "medium", "hard") for u in units))
    chk("scenario=同域", all(u["scenario"] == "同域" for u in units))
    chk("contexts 覆盖金标+干扰文档", all(
        u["contexts"]
        and set(u["gold"]["gold_doc_ids"]) | {x["doc_id"] for x in u["gold"].get("ranking_annotations") or []}
        <= {c["doc_id"] for c in u["contexts"]}
        for u in units))
    print("    => 自检", "全部通过" if ok else "存在问题")
    return ok


# ---------- 7 打包 ----------
def stage_pack(args, merged: dict, results: dict, env_path: Path, workdir: Path) -> Path:
    pkg = workdir / "pkg_s4"
    if pkg.exists():
        shutil.rmtree(pkg)
    (pkg / "S4信封").mkdir(parents=True)
    (pkg / "证据").mkdir(parents=True)
    shutil.copyfile(env_path, pkg / "S4信封/source-envelope.formal.json")
    env = json.loads(env_path.read_text(encoding="utf-8"))
    rep = env["s3_report"]

    rows = []
    for r in rep["unit_results"]:
        m = results.get(r["unit_id"]) or {}
        reason = ""
        if r["status"] != "PASS":
            reason = (("NLI 未通过；" if str(m.get("nli_passed")) != "True" else "")
                      + ("反向验证未通过" if str(m.get("reverse_passed")) != "True" else ""))
        rows.append({"unit_id": r["unit_id"], "status": r["status"],
                     "content_sha256": r.get("content_sha256", ""),
                     "validation_id": r.get("validation_id", ""), "reason": reason})
    with (pkg / "00_总清单.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    led = [{"unit_id": r["unit_id"], "validation_id": r["validation_id"],
            "content_sha256": r["content_sha256"], "batch_id": env["batch_id"],
            "source_revision": env["source_revision"]}
           for r in rep["unit_results"] if r["status"] == "PASS"]
    if led:
        with (pkg / "validation_id_台账_已签发.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(led[0].keys()))
            w.writeheader()
            w.writerows(led)
    else:
        print("[7] 警告：无发布单元，台账为空")

    fail = []
    for r in rep["unit_results"]:
        if r["status"] == "PASS":
            continue
        m = results.get(r["unit_id"]) or {}
        fail.append({
            "unit_id": r["unit_id"],
            "status": r["status"],
            "reason": (("NLI 未通过；" if str(m.get("nli_passed")) != "True" else "")
                       + ("反向验证未通过" if str(m.get("reverse_passed")) != "True" else "")),
            "nli_detail": m.get("nli_detail", ""),
            "reverse_coverage": m.get("reverse_coverage", ""),
            "reverse_contradicts": m.get("reverse_contradicts", ""),
            "evidence_scope": m.get("evidence_scope", ""),
        })
    if fail:
        with (pkg / "返修清单.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(fail[0].keys()))
            w.writeheader()
            w.writerows(fail)
        with (pkg / "证据/失败诊断详情.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
            for row in fail:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    shutil.copyfile(workdir / "verify_results.csv", pkg / "证据/双验总表.csv")

    ents = [(p.relative_to(pkg).as_posix(), p) for p in sorted(pkg.rglob("*")) if p.is_file()]
    ents = [(n, p) for n, p in ents if n != "SHA256SUMS.txt"]
    sums = ("\n".join(f"{sha_file(p)}  {n}" for n, p in ents) + "\n").encode("utf-8")
    (pkg / "SHA256SUMS.txt").write_bytes(sums)

    out = Path(args.out) if args.out else (ROOT / "outputs" / f"S3_S4_{args.batch_id}_送审.zip")
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(pkg.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(pkg).as_posix())
    print(f"[7] 包 -> {out} | {out.stat().st_size} B | sha256 {sha_file(out)[:16]}…")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--supp", default=None, help="补件包；单包交付布局时可省略")
    ap.add_argument("--base-sha")
    ap.add_argument("--supp-sha")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--rev", required=True)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--threshold", type=float, default=0.80)
    ap.add_argument("--nli-device", default="cuda:0")
    ap.add_argument("--prev-env", default=str(ROOT / "s4_out/S3_S4交接_20261209/batch_A/source-envelope.formal.json"))
    ap.add_argument("--assemble-only", action="store_true", help="复用已有 verify_results.csv，不调模型")
    ap.add_argument("--limit", type=int, default=0, help="仅处理前 N 题（压测用）")
    ap.add_argument("--reverse-samples", type=int, default=3, help="反向验证采样次数")
    ap.add_argument("--reverse-policy", choices=["any", "majority", "all"], default="majority")
    ap.add_argument("--label-base", default="base")
    ap.add_argument("--label-supp", default="supplement")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    workdir = Path(args.workdir) if args.workdir else (ROOT / "s4_out" / f"prod_{args.batch_id}")
    workdir.mkdir(parents=True, exist_ok=True)

    inputs = stage_verify(args)
    merged = stage_merge(args, workdir)
    if args.assemble_only:
        cache = workdir / "verify_results.csv"
        if not cache.exists():
            raise SystemExit("[3] assemble-only 但缺少 verify_results.csv")
        with cache.open(encoding="utf-8-sig", newline="") as fh:
            results = {r["case_id"]: r for r in csv.DictReader(fh) if None not in r}
        print(f"[3] 复用缓存 {len(results)} 题")
    else:
        results = stage_verify_units(args, merged, workdir)

    env_path = stage_envelope(args, merged, results, inputs, workdir, Path(args.prev_env))
    ok = stage_validate(env_path, args.threshold)
    if not ok:
        print("[6] 自检未通过，仍打包供排查")
    stage_pack(args, merged, results, env_path, workdir)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())












