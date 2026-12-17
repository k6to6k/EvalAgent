"""S2 信封布局适配器：`source-envelope.s2.json` + 侧车证据 → 管线内生的 candidates 布局。

支持两种 S2 交付形态：
  1. 纯信封：source-envelope.s2.json 自带 gold / contexts / metadata
  2. 信封 + 侧车：证据在 evidence_chunks.jsonl（按 unit_id 索引），
     可再用 source_chunks.jsonl 做 §复算校验

用法：
  python s2_envelope.py --envelope <含 source-envelope.s2.json 的目录或 zip> \\
      --out <输出目录> [--zip <输出.zip>] [--batch <批次号>] [--rev <修订号>]

产出（供 s3_produce.py --base 直接使用）：
  <out>/candidates/<unit_id>.json
  <out>/题单_N.json
  <out>/排序文档快照.json      （可选，来自 contexts 中的干扰文档）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ENV_NAME = "source-envelope.s2.json"
SIDECAR = "evidence_chunks.jsonl"
SOURCE_CHUNKS = "source_chunks.jsonl"


# ---------- 工具 ----------
def sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha_text(t: str) -> str:
    return sha_bytes(t.encode("utf-8"))


def canon(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def as_grade_array(value) -> list[dict]:
    """S2 常用 dict{doc_id:grade}，契约要求 [{doc_id,grade}]，按 doc_id 升序。"""
    if isinstance(value, dict):
        return [{"doc_id": k, "grade": value[k]} for k in sorted(value)]
    if isinstance(value, list):
        out = [e for e in value if isinstance(e, dict) and "doc_id" in e]
        return sorted(out, key=lambda x: x["doc_id"])
    return []


def point_of(p) -> str:
    return p.get("point", "") if isinstance(p, dict) else str(p)


def load_dir(target: Path, work: Path) -> Path:
    """目录直接用；zip 解到临时目录。"""
    if target.is_dir():
        return target
    if target.suffix.lower() == ".zip":
        work.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target) as zf:
            zf.extractall(work)
        return work
    raise SystemExit(f"不是目录也不是 zip: {target}")


def find(root: Path, name: str) -> Path | None:
    for p in root.rglob(name):
        return p
    return None


def read_jsonl(p: Path, key: str = "unit_id") -> dict[str, dict]:
    """按指定字段建索引：侧车用 unit_id，源块用 chunk_id。"""
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            k = r.get(key)
            if k:
                out[k] = r
    return out


# ---------- 校验 ----------
def check_sidecar(envelope_units: list[dict], side: dict[str, dict],
                  source: dict[str, dict], report: dict) -> None:
    """核对 evidence_ref 行摘要、chunk_text_sha256（整块）、char_range 切片关系。"""
    ref_ok = ref_bad = 0
    chunk_full_ok = chunk_full_bad = 0
    slice_ok = slice_bad = 0
    missing = []

    for u in envelope_units:
        uid = u.get("unit_id")
        row = side.get(uid)
        if not row:
            missing.append(uid)
            continue
        ref = (u.get("metadata") or {}).get("evidence_ref") or {}
        want = ref.get("row_sha256")
        if want:
            if sha_text(canon(row)) == want:
                ref_ok += 1
            else:
                ref_bad += 1
        for c in row.get("trace_chunks") or []:
            cid = c.get("chunk_id")
            want_c = c.get("chunk_text_sha256")
            s = source.get(cid)
            if s and want_c:
                if sha_text(s.get("text") or "") == want_c:
                    chunk_full_ok += 1
                else:
                    chunk_full_bad += 1
            if s:
                a, b = c.get("char_range") or [0, 0]
                if (s.get("text") or "")[a:b] == (c.get("text") or ""):
                    slice_ok += 1
                else:
                    slice_bad += 1

    report["evidence_ref"] = {"ok": ref_ok, "bad": ref_bad}
    report["chunk_text_sha256"] = {"whole_chunk_ok": chunk_full_ok, "whole_chunk_bad": chunk_full_bad}
    report["char_range_slice"] = {"ok": slice_ok, "bad": slice_bad}
    report["sidecar_missing"] = missing


# ---------- 转换 ----------
def convert(env: dict, side: dict[str, dict], out: Path) -> dict:
    units = env.get("units") or []
    (out / "candidates").mkdir(parents=True, exist_ok=True)
    stats = {"units": len(units), "no_trace": [], "no_points": []}
    snap: dict[str, dict] = {}

    for u in units:
        uid = u["unit_id"]
        gold = u.get("gold") or {}
        meta = u.get("metadata") or {}
        row = side.get(uid) or {}
        chunks = row.get("trace_chunks") or []
        if not chunks:
            stats["no_trace"].append(uid)

        binds = {b.get("point"): (b.get("unit_ids") or [])
                 for b in (row.get("answer_point_bindings") or [])}
        points = []
        for p in gold.get("answer_points") or []:
            points.append(p if isinstance(p, dict) else {"point": p, "unit_ids": binds.get(p, [])})
        if not points:
            stats["no_points"].append(uid)

        gids = gold.get("gold_doc_ids") or []
        doc_text = {c["doc_id"]: (c.get("text") or "")
                    for c in (u.get("contexts") or []) if c.get("doc_id") in gids}
        for c in u.get("contexts") or []:
            did = c.get("doc_id")
            if did and did not in gids and did not in snap:
                snap[did] = {"doc_id": did, "chars": len(c.get("text") or ""),
                             "sha256": c.get("sha256"), "text": c.get("text") or ""}

        rec = {
            "case_id": uid,
            "question": u.get("question"),
            "paraphrases": meta.get("paraphrases") or [],
            "answer_points": points,
            "gold_doc_ids": gids,
            "gold_spans": gold.get("gold_spans") or [],
            "gold_doc_text": doc_text,
            "doc_versions": [{"doc_id": d, "chars": len(t)} for d, t in doc_text.items()],
            "trace_chunks": [{"unit_id": c.get("unit_id"), "doc_id": c.get("doc_id"),
                              "text": c.get("text")} for c in chunks],
            "relevance_grades": as_grade_array(gold.get("relevance_grades")),
            "ranking_annotations": as_grade_array(gold.get("ranking_annotations")),
            "fields": {
                "domain": u.get("domain") or meta.get("domain"),
                "scenario": meta.get("scenario") or u.get("scenario") or "same_domain",
                "difficulty": u.get("difficulty"),
                "difficulty_is_heuristic": meta.get("difficulty_is_heuristic", True),
                "created_at": meta.get("created_at"),
                "question_type": meta.get("question_type"),
                "relevance_grades": as_grade_array(gold.get("relevance_grades")),
            },
            "source": {"candidate_source": meta.get("candidate_source")
                       or meta.get("construction_mode") or "synthetic"},
            "revision": env.get("source_revision"),
        }
        (out / "candidates" / f"{uid}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    (out / f"题单_{len(units)}.json").write_text(json.dumps({
        "batch": env.get("batch_id"), "source_revision": env.get("source_revision"),
        "dataset": (units[0].get("dataset") if units else "QA-D1"),
        "count": len(units),
        "note": "由 S2 信封经 adapters/s2_envelope.py 转换，证据取自侧车",
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if snap:
        (out / "排序文档快照.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    stats["distractors"] = len(snap)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--envelope", required=True, help="含 source-envelope.s2.json 的目录或 zip")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--zip", default=None, help="同时打一个 zip 供管线直接使用")
    ap.add_argument("--batch", default=None, help="覆盖 batch_id（可选）")
    args = ap.parse_args()

    temp = Path(tempfile.mkdtemp(prefix="s2env_"))
    try:
        root = load_dir(Path(args.envelope), temp)
        env_p = find(root, ENV_NAME)
        if not env_p:
            raise SystemExit(f"未找到 {ENV_NAME}")
        env = json.loads(env_p.read_text(encoding="utf-8"))
        if args.batch:
            env["batch_id"] = args.batch
        print(f"信封 {env_p.name} | batch {env.get('batch_id')} | rev {env.get('source_revision')}")

        side_p = find(root, SIDECAR)
        src_p = find(root, SOURCE_CHUNKS)
        side = read_jsonl(side_p) if side_p else {}
        source = read_jsonl(src_p, "chunk_id") if src_p else {}
        print(f"侧车 {SIDECAR}: {'有，' + str(len(side)) + ' 行' if side else '无'}")
        print(f"源块 {SOURCE_CHUNKS}: {'有，' + str(len(source)) + ' 行' if source else '无'}")

        report: dict = {"batch_id": env.get("batch_id"),
                        "source_revision": env.get("source_revision")}
        out = Path(args.out)
        if out.exists():
            shutil.rmtree(out)
        out.mkdir(parents=True)

        stats = convert(env, side, out)
        if side:
            check_sidecar(env.get("units") or [], side, source, report)

        print(f"\n转换 {stats['units']} 题 | 无证据 {len(stats['no_trace'])} | "
              f"无要点 {len(stats['no_points'])} | 干扰文档 {stats.get('distractors', 0)} 篇")
        if report.get("evidence_ref"):
            print(f"  evidence_ref 行摘要: 一致 {report['evidence_ref']['ok']} / "
                  f"不符 {report['evidence_ref']['bad']}")
        if report.get("chunk_text_sha256"):
            c = report["chunk_text_sha256"]
            print(f"  chunk_text_sha256（整块）: 一致 {c['whole_chunk_ok']} / 不符 {c['whole_chunk_bad']}")
        if report.get("char_range_slice"):
            s = report["char_range_slice"]
            print(f"  char_range 切片关系: 一致 {s['ok']} / 不符 {s['bad']}")
        if report.get("sidecar_missing"):
            print(f"  侧车缺行: {report['sidecar_missing'][:5]}… 共 {len(report['sidecar_missing'])}")

        (out / "_转换报告.json").write_text(
            json.dumps({**report, **stats}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if args.zip:
            zp = Path(args.zip)
            zp.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in sorted(out.rglob("*")):
                    if p.is_file():
                        zf.write(p, p.relative_to(out).as_posix())
            print(f"\nzip -> {zp} | {zp.stat().st_size} B | sha256 {sha_text_files(zp)[:16]}…")
        return 0
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def sha_text_files(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
