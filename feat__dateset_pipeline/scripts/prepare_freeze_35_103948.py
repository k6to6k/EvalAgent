# -*- coding: utf-8 -*-
"""103948：下一批补产冻结准备（约 35 项；零模型调用，不执行生成）。

两阶段：
  --select：从可选池（剔除 77 任务用过 chunk）按 doc 均衡+知识点独立性初筛选出
            ≥35 个候选 chunk，输出章节线索与内容摘要供 kp 拟写；
  --freeze：按 --kp-map（chunk_id→{kp,angle}，人工定稿）构造 TaskSpec——
            F1-F6 预检（含 target 单元视图）→ 真实渲染 est（_render_prompt_for_est，
            est=ceil(chars/cpt)、margin=ceil(est×ratio)、total=est+8192+margin）→
            冻结清单与预算汇总（仅登记，等待新批调用授权）。

输入：--batch 受控根 d1_batch_103493；--registry 统一登记根（题面去重参照）
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TARGET_N = 35
_HEADING = re.compile(r"^#{1,4}\s+(.+)$", re.M)
_HAN_RUN = re.compile(r"[一-鿿]{4,}")


def _fragments(text: str, cap: int = 24) -> set[str]:
    out: set[str] = set()
    for seg in _HAN_RUN.findall(text or "")[:8]:
        for i in range(0, max(1, len(seg) - 3)):
            out.add(seg[i : i + 4])
            if len(out) >= cap:
                return out
    return out


def _load(batch: Path):
    led = json.loads((batch / "runs/task_ledger.json").read_text(encoding="utf-8"))["tasks"]
    kps = [f"{e.get('knowledge_point', '')} {e.get('angle', '')}" for e in led.values()]
    used: set[str] = set()
    seeds: dict[str, Path] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                s = json.loads(line)
                used.update(s["chunk_ids"])
                seeds[s["seed_id"]] = g
    pool: dict[str, list[dict]] = {}
    for g in sorted(batch.glob("input_g*")):
        doc_texts: dict[str, str] = {}
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            c = json.loads(line)
            if c["chunk_id"] in used:
                continue
            doc_texts[c["doc_id"]] = doc_texts.get(c["doc_id"], "") + "\n" + c.get("text", "")
            pool.setdefault(c["doc_id"], []).append({
                "chunk_id": c["chunk_id"], "group": g.name,
                "text": c.get("text", ""), "chars": len(c.get("text", "")),
                "doc_text": doc_texts[c["doc_id"]],
            })
    return kps, pool


def _chapter(doc_text: str, head: str) -> str:
    pos = doc_text.find(head[:24])
    cur = ""
    for m in _HEADING.finditer(doc_text):
        if m.start() <= pos:
            cur = m.group(1).strip()
        else:
            break
    return cur[:36]



def _seed_for_group(batch: Path, group: str) -> str:
    g = batch / group
    for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            return str(json.loads(line)["seed_id"])
    raise ValueError(f"{group} 无 seed")


def select(batch: Path, out: Path, target: int = TARGET_N) -> int:
    kps, pool = _load(batch)
    hist_frags = set().union(*(_fragments(k) for k in kps)) if kps else set()
    docs = sorted(pool, key=lambda d: -len(pool[d]))
    picked: list[dict] = []
    picked_frags: set[str] = set()

    def _is_numeric_row(text: str) -> bool:
        """数字密集行（费率表数字片段与表头分离）——缺列头语义，不作为出题证据首选。"""
        t = re.sub(r"\s+", "", text)
        han = len(re.findall(r"[一-鿿]", t))
        return han / max(1, len(t)) < 0.30

    i = 0
    while len(picked) < target:
        progressed = False
        for d in docs:
            if len(picked) >= target:
                break
            rows = pool[d]
            if i >= len(rows):
                continue
            r = rows[i]
            if _is_numeric_row(r["text"]):
                continue  # 数字密集 chunk：证据可解释性不足，跳过
            fr = _fragments(r["text"])
            # 知识点独立性初筛：与历史 kp 或已选 chunk 的 4-gram 重叠 ≤ 35%
            overlap_hist = len(fr & hist_frags) / max(1, len(fr))
            overlap_self = len(fr & picked_frags) / max(1, len(fr))
            if overlap_hist > 0.35 or overlap_self > 0.35:
                continue
            picked.append({
                "draft_no": len(picked) + 1, "doc_id": d, "chunk_id": r["chunk_id"],
                "group": r["group"], "chars": r["chars"],
                "chapter": _chapter(r["doc_text"], r["text"][:24]),
                "head": r["text"][:72].replace("\n", " "),
            })
            picked_frags |= fr
            progressed = True
        if not progressed:
            break
        i += 1
    out.write_text(json.dumps({"target": target, "selected": picked}, ensure_ascii=False,
                              indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"选出 {len(picked)} 个候选 chunk → {out}")
    return 0 if len(picked) >= target else 2


def freeze(batch: Path, registry: Path, kp_map: Path, select_file: Path, out: Path) -> int:
    from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )
    from openkb_eval.datasets.builder.s2_generate.pack_runner import (
        TaskSpec,
        _make_context,
        _render_prompt_for_est,
    )
    from openkb_eval.datasets.builder.s2_generate.task_freeze_precheck import (
        precheck_task_spec,
    )

    budget_config, missing, _ = load_budget_config()
    if budget_config is None or missing:
        # 环境缺预算配置时从 103493 est_plan 反推（冻结公式一致：ceil 比值中位数）
        plan = json.loads((batch / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]
        cpts = sorted(t["prompt_chars"] / t["est_input_tokens"] for t in plan)
        ratios = sorted(t["margin_tokens"] / t["est_input_tokens"] for t in plan)
        cpt = cpts[len(cpts) // 2]
        ratio = ratios[len(ratios) // 2]
        rmt = 8192
        budget_basis = f"est=ceil(prompt_chars/{cpt:.4f}[est_plan 反推中位]); " \
                       f"margin=ceil(est×{ratio:.4f}); total=est+{rmt}+margin"
    else:
        cpt = float(budget_config.chars_per_token)
        ratio = float(budget_config.margin_ratio)
        rmt = int(budget_config.request_max_tokens)
        budget_basis = f"est=ceil(prompt_chars/{cpt}); margin=ceil(est×{ratio}); " \
                       f"total=est+{rmt}+margin（103493 冻结统一 ceil 公式）"

    sel = json.loads(select_file.read_text(encoding="utf-8"))["selected"]
    kmap = json.loads(kp_map.read_text(encoding="utf-8"))
    corpus: dict[str, dict[str, str]] = {}
    for g in sorted(batch.glob("input_g*")):
        for line in (g / "corpus.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                corpus.setdefault(g.name, {})[c["chunk_id"]] = c.get("text", "")
    # 统一登记根题面（同对象同条件同答案不算新知识点——题面级去重参照）
    reg_questions: list[str] = []
    if registry.exists():
        for line in registry.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                c = r.get("case") or r
                reg_questions.append(str(c.get("question") or ""))

    rows, est_sum, budget_sum = [], 0, 0
    for s in sel:
        cid = s["chunk_id"]
        km = kmap.get(cid)
        if not km:
            rows.append({"draft_no": s["draft_no"], "chunk_id": cid,
                         "status": "KP_NOT_PROVIDED"})
            continue
        # seed_id 复用该 chunk 所在组的既有 seed（seed=材料入口非边界，98807-②：
        # keep 可从同批次受控语料精确关联，不要求 seed 含该 chunk）
        seed_id = _seed_for_group(batch, s["group"])
        spec = TaskSpec(
            task_id=f"N{s['draft_no']:03d}", batch_dir=batch / s["group"],
            seed_id=seed_id, run_id=f"run-draft-{s['draft_no']:03d}",
            keep_chunks=[cid], restriction_chunks=[], contextual_chunks=[],
            knowledge_point=km["kp"], angle=km.get("angle", ""), manual=True,
            manual_reason="103948 冻结准备草案（等待新批调用授权）",
        )
        try:
            ctx = _make_context(spec)
            idx = build_evidence_unit_index(ctx)
            unit_ids = sorted({u.unit_id for i in idx.values() for u in i.units})
            spec.target_unit_ids = unit_ids
            tgt_text = "\n".join(u.text for i in idx.values() for u in i.units)
            prompt = _render_prompt_for_est(spec)
            pre = precheck_task_spec(
                task_id=spec.task_id, knowledge_point=km["kp"], angle=km.get("angle", ""),
                keep_chunks=[cid], restriction_chunks=[], contextual_chunks=[],
                target_unit_ids=unit_ids, chunk_text=corpus[s["group"]].get,
                target_view_text=tgt_text,
            )
            est = math.ceil(len(prompt) / cpt)
            margin = max(1, math.ceil(est * ratio))
            total = est + rmt + margin
            # 题面级独立复核：kp 关键片段与登记根题面高重叠则标复核
            fr = _fragments(f"{km['kp']} {km.get('angle', '')}")
            q_text = "\n".join(reg_questions)
            dup_hint = sum(1 for f in fr if f in q_text) / max(1, len(fr)) if reg_questions else 0
            rows.append({
                "draft_no": s["draft_no"], "task_id": spec.task_id, "chunk_id": cid,
                "doc_id": s["doc_id"], "kp": km["kp"], "angle": km.get("angle", ""),
                "chapter": s["chapter"], "prompt_chars": len(prompt),
                "est_input_tokens": est, "margin_tokens": margin, "budget_total": total,
                "target_unit_count": len(unit_ids),
                "precheck": {"disposition": pre.disposition, "findings": pre.findings},
                "registry_question_overlap": round(dup_hint, 3),
                "status": (
                    "PRECHECK_RETURNED" if not pre.ok else
                    ("NEEDS_DEDUP_REVIEW" if dup_hint > 0.50 else "READY_FOR_AUTHORIZATION")
                ),
            })
            if rows[-1]["status"] == "READY_FOR_AUTHORIZATION":
                est_sum += est
                budget_sum += total
        except Exception as exc:  # noqa: BLE001 —— 渲染/索引失败如实登记
            rows.append({"draft_no": s["draft_no"], "chunk_id": cid, "kp": km["kp"],
                         "status": "BUILD_FAILED", "detail": str(exc)[:160]})

    ready = [r for r in rows if r.get("status") == "READY_FOR_AUTHORIZATION"]
    out.write_text(json.dumps({
        "schema_version": "qad1-103948-freeze-prep/1", "demand": 103948,
        "target": TARGET_N, "ready": len(ready),
        "budget_basis": budget_basis,
        "budget": {
            "requests": len(ready),
            "est_input_tokens_total": est_sum if len(ready) == len(rows) else None,
            "budget_total_sum": budget_sum,
            "note": "仅登记不执行；等待新批调用授权（103493 额度已用完 77/77）",
        },
        "tasks": rows, "model_calls": 0,
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"ready {len(ready)}/{len(rows)} | Σbudget={budget_sum} tokens | out={out}")
    return 0 if len(ready) >= 28 else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103948 35 项冻结准备（select/freeze 两阶段）")
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--registry", type=Path, default=None)
    ap.add_argument("--select", action="store_true")
    ap.add_argument("--target", type=int, default=TARGET_N)
    ap.add_argument("--select-file", type=Path, default=Path("freeze_select_103948.json"))
    ap.add_argument("--kp-map", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=Path("frozen_draft_35_103948.json"))
    args = ap.parse_args(argv)
    if args.select:
        return select(args.batch, args.select_file, args.target)
    assert args.kp_map and args.registry, "freeze 阶段需要 --kp-map 与 --registry"
    return freeze(args.batch, args.registry, args.kp_map, args.select_file, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
