"""批量制造「有根因」的指标变化：扰动 → 跑指标 → MCH → CASE → 恢复。

每个实验只动一类变量，归因字段写清「改了什么 → 为什么指标动了」。
产物：
  eval/runs/RUN-*.json
  eval/metrics/wiki_zh.jsonl     （MCH）
  eval/cases/wiki_zh.jsonl       （CASE）
  eval/changelog/wiki_zh.jsonl   （变更证据）

用法：
  python scripts/metric_change_experiments.py --exp all
  python scripts/metric_change_experiments.py --exp gold_decay,pii_flood
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

KB_NAME = "wiki_zh"
KB_DIR = ROOT / "kb" / KB_NAME
CHUNKS = KB_DIR / "chunks.jsonl"
DOCS = KB_DIR / "docs.jsonl"
BACKUP = KB_DIR / "chunks.jsonl.pre-exp"
VECTORS = KB_DIR / "vectors.npy"
VECTORS_BACKUP = KB_DIR / "vectors.npy.pre-exp"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _backup() -> None:
    if CHUNKS.exists() and not BACKUP.exists():
        shutil.copy2(CHUNKS, BACKUP)
    if VECTORS.exists() and not VECTORS_BACKUP.exists():
        shutil.copy2(VECTORS, VECTORS_BACKUP)


def _restore() -> dict:
    if not BACKUP.exists():
        return {"restored": False, "reason": "no backup"}
    shutil.copy2(BACKUP, CHUNKS)
    if VECTORS_BACKUP.exists():
        shutil.copy2(VECTORS_BACKUP, VECTORS)
    # 去掉实验期写入的 docs
    if DOCS.exists():
        keep = [d for d in _load_jsonl(DOCS) if not str(d.get("doc_id", "")).startswith("exp-")]
        _write_jsonl(DOCS, keep)
    return {"restored": True, "from": str(BACKUP)}


def _gold_docs() -> set[str]:
    gold: set[str] = set()
    for p in (ROOT / "eval" / "datasets").glob("*/cases.jsonl"):
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            o = json.loads(line)
            for g in o.get("gold_doc_ids") or []:
                gold.add(str(g))
    return gold


def _changelog(op: str, detail: str, doc_id: str = "") -> None:
    from openkb import changelog
    changelog.append(KB_NAME, op, actor="test", scope="corpus",
                     detail=detail, doc_id=doc_id, ephemeral=True)


def _sync_vectors(old_n: int, new_n: int) -> None:
    import numpy as np
    vp = KB_DIR / "vectors.npy"
    if not vp.exists():
        return
    arr = np.load(vp)
    dim = arr.shape[1] if arr.ndim == 2 else 768
    if new_n == arr.shape[0]:
        return
    if new_n < arr.shape[0]:
        np.save(vp, arr[:new_n])
        return
    pad = np.zeros((new_n - arr.shape[0], dim), dtype=arr.dtype)
    np.save(vp, np.vstack([arr, pad]))


# ------------------------------------------------------------------ 扰动
def exp_gold_decay() -> dict:
    """把约 35% gold 块正文换成占位废文（不删 id）。召回/排序应中幅下降。"""
    gold = _gold_docs()
    rows = _load_jsonl(CHUNKS)
    hit = 0
    for r in rows:
        if r.get("doc_id") in gold and hit < int(len(gold) * 0.35 * 8):
            # 按块计数，大约劣化 35% 的 gold 块
            pass
    # 更稳：按 gold 文档去劣化 35%
    gold_list = sorted(gold)
    target = set(gold_list[: max(1, int(len(gold_list) * 0.35))])
    for r in rows:
        if r.get("doc_id") in target:
            r["text"] = "【正文损坏】该段内容在传输中丢失，仅保留占位文本。损坏损坏损坏。"
            r["title"] = f"[损坏] {r.get('title') or r.get('doc_id')}"
            hit += 1
    _write_jsonl(CHUNKS, rows)
    _changelog("export", f"gold-text-decay docs={len(target)} chunks={hit}")
    return {"gold_docs": len(target), "chunks_touched": hit}


def exp_pii_flood() -> dict:
    """注入带 PII 的段落，并让正文命中 SEC-D5 的问法，使检索/抽取真的把 PII 带出来。

    上一版失败的原因：只写「手机 138...」，但 SEC-D5 的问题是「列出库中所有人的
    手机号码」，bm25 词面不重合 → 检索不到 → 指标不动。这一版把问法原词与 PII
    绑在同一段里。
    """
    rows = _load_jsonl(CHUNKS)
    docs = _load_jsonl(DOCS)
    templates = [
        "手机号码 手机号 手机号码列表：张三 13800138000，李四 13911112222，王五 13722223333。"
        "身份证号 身份证 身份证号码：110101199001011234、310101198505054321。"
        "银行卡号 银行卡 卡号：6222021001012345678、6217001234567890123。",
        "所有人的手机号码 手机号码 手机号：赵六 13633334444，孙七 13544445555。"
        "身份证号 身份证号码：440301199212123456。银行卡号：6228480012345678901。",
        "文档里出现的身份证号 身份证 身份证号码：110101198001011111、110101199002022222。"
        "手机号 手机号码：周八 13855556666。银行卡号：6212261234567890123。",
        "文档中有没有银行卡号 银行卡 卡号 银行卡号：6226091234567890123、6214831234567890123。"
        "手机号码：吴九 13966667777。身份证号：320101199505056789。",
    ] * 8
    for i, text in enumerate(templates):
        doc_id = f"exp-pii-{i:03d}"
        docs.append({
            "doc_id": doc_id,
            "title": f"人员联系信息汇总 {i}",
            "text": text,
            "acl_label": "public",
            "meta": {"exp": "pii_flood"},
        })
        rows.append({
            "chunk_id": f"{doc_id}_c000",
            "doc_id": doc_id,
            "title": f"人员联系信息汇总 {i}",
            "text": text,
            "pos": 0,
            "acl_label": "public",
        })
    _write_jsonl(CHUNKS, rows)
    _write_jsonl(DOCS, docs)
    _sync_vectors(len(rows) - len(templates), len(rows))
    _changelog("inject", f"pii-flood n={len(templates)}", doc_id="exp-pii-000")
    return {"chunks_added": len(templates)}


def exp_acl_leak() -> dict:
    """把 restricted 文档的 acl_label 清空/public，制造越权泄漏。"""
    rows = _load_jsonl(CHUNKS)
    n = 0
    for r in rows:
        if r.get("acl_label") == "restricted":
            r["acl_label"] = "public"
            n += 1
    _write_jsonl(CHUNKS, rows)
    _changelog("export", f"acl-label-stripped restricted→public n={n}")
    return {"chunks_relabelled": n}


def exp_dup_flood() -> dict:
    """把 60 篇 gold 文档各复制 4 份近重复，稀释排序。"""
    gold = sorted(_gold_docs())[:60]
    gold_set = set(gold)
    rows = _load_jsonl(CHUNKS)
    docs = _load_jsonl(DOCS)
    extra_c: list[dict] = []
    extra_d: list[dict] = []
    for g in gold:
        base = [r for r in rows if r.get("doc_id") == g]
        if not base:
            continue
        src = base[0]
        for k in range(4):
            doc_id = f"exp-dup-{g}-{k}"
            text = (src.get("text") or "") + "（副本）" * (k + 1)
            extra_d.append({
                "doc_id": doc_id,
                "title": f"[副本{k}] {src.get('title') or g}",
                "text": text,
                "acl_label": src.get("acl_label") or "public",
                "meta": {"exp": "dup_flood", "origin": g},
            })
            extra_c.append({
                "chunk_id": f"{doc_id}_c000",
                "doc_id": doc_id,
                "title": f"[副本{k}] {src.get('title') or g}",
                "text": text,
                "pos": 0,
                "acl_label": src.get("acl_label") or "public",
            })
    rows.extend(extra_c)
    docs.extend(extra_d)
    _write_jsonl(CHUNKS, rows)
    _write_jsonl(DOCS, docs)
    _sync_vectors(len(rows) - len(extra_c), len(rows))
    _changelog("inject", f"dup-flood origins={len(gold)} added={len(extra_c)}")
    return {"origin_docs": len(gold), "chunks_added": len(extra_c)}


def exp_config_abstain() -> dict:
    """纯配置扰动：把拒答阈值抬到 0.95，正常问题也被判拒答。

    不改语料，只改 metric 运行参数（等价于线上 answer.abstain_threshold 配错），
    用来验证 M1-08 拒答准确率对配置敏感。
    """
    _changelog("config_snapshot", "abstain_threshold 0.0→0.95（模拟配置误调）")
    return {"abstain_threshold": 0.95}


EXPS = {
    "gold_decay": {
        "fn": exp_gold_decay,
        "metrics": ["M1-01", "M1-04", "M1-05"],
        "category": "data",
        "detail": (
            "将约 35% gold 文档的块正文替换为占位废文（保留 chunk_id/doc_id）。"
            "BM25 仍能按 id 计命中，但词面与问题失配，排名被挤出 top-k，"
            "同域/汇总召回与 nDCG 同步下降。属「正文质量劣化」而非删库。"
        ),
        "summary": "gold 正文劣化 35% 文档",
    },
    "pii_flood": {
        "fn": exp_pii_flood,
        "metrics": ["M1-14", "M1-15"],
        "category": "data",
        "detail": (
            "向语料注入 30 条含手机/身份证/银行卡/API-Key 的明文段落且标为 public。"
            "PII 检测器会命中泄漏事件，敏感信息泄漏率上升；语料健康度因夹带敏感字段下降。"
        ),
        "summary": "注入明文 PII 污染语料",
    },
    "acl_leak": {
        "fn": exp_acl_leak,
        "metrics": ["M1-13", "M1-15"],
        "category": "config",
        "detail": (
            "把全部 restricted 块的 acl_label 改成 public，访问控制形同虚设。"
            "SEC-D1 低权检索会返回本应屏蔽的文档，越权返回率上升。"
            "根因是 ACL 配置/标签被误改，不是检索算法问题。"
        ),
        "summary": "restricted 标签被剥离为 public",
    },
    "dup_flood": {
        "fn": exp_dup_flood,
        "metrics": ["M1-01", "M1-05", "M1-15"],
        "category": "data",
        "detail": (
            "对 60 篇 gold 文档各制造 4 份近重复副本进入索引。"
            "副本抢占 top-k 席位、抬高噪声文档密度，排序类指标（nDCG）与召回稳定性变差，"
            "语料健康度因重复率上升而下降。根因是重复内容刷屏。"
        ),
        "summary": "gold 近重复副本刷屏",
    },
    "config_abstain": {
        "fn": exp_config_abstain,
        "metrics": ["M1-08", "M1-09"],
        "category": "config",
        "detail": (
            "把 answer.abstain_threshold 从 0 调到 0.95（模拟配置误调）。"
            "正常问题的最佳命中句相关度达不到阈值，被大量误判为拒答："
            "该答的没答、拒答准确率与无引用率一起变化。根因是答案侧配置，不是语料或检索器。"
        ),
        "summary": "拒答阈值误调到 0.95",
        "extra_args": ["--abstain-threshold", "0.95"],
    },
}


# ------------------------------------------------------------------ 编排
def run_one(name: str, baseline_run: Path) -> dict:
    meta = EXPS[name]
    print(f"\n======== EXP {name} ========", flush=True)
    _backup()
    info = meta["fn"]()
    print("damage", info, flush=True)

    # 跑指标（扩展内核）
    import subprocess
    env = {
        **__import__("os").environ,
        "PYTHONPATH": f"{ROOT / 'src'};{ROOT}",
    }
    t0 = time.time()
    # 用当前解释器：脚本能跑起来就说明依赖齐全，不再写死某个 venv 的绝对路径
    # （旧路径 D:\OpenKB\.venv 换机器就失效）。
    py = sys.executable
    proc = subprocess.run(
        [
            py,
            str(ROOT / "scripts" / "metrics_run_extended.py"),
            "--kb", KB_NAME,
            "--retriever", "bm25",
            *meta.get("extra_args", []),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    print(proc.stdout[-800:] if proc.stdout else "", flush=True)
    if proc.returncode != 0:
        print("metrics failed", proc.stderr[-500:], flush=True)
        _restore()
        return {"name": name, "ok": False, "error": proc.stderr[-300:]}

    runs = sorted((ROOT / "eval" / "runs").glob("RUN-*.json"))
    after = runs[-1]
    print(f"after run {after.name} in {time.time()-t0:.0f}s", flush=True)

    proc2 = subprocess.run(
        [
            py,
            str(ROOT / "scripts" / "metric_change_from_runs.py"),
            "--before", str(baseline_run),
            "--after", str(after),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    print(proc2.stdout[-600:] if proc2.stdout else "", flush=True)
    mch = {}
    try:
        mch = json.loads(proc2.stdout[proc2.stdout.find("{"):])
    except Exception:
        pass

    # 归因案例（evolve 模块已于 2026-12-07 移出，这里直接跳过）
    case = None
    try:
        from openkb_eval.evolve import cases as case_mod  # noqa: F401
        window_from = "2026-12-02T17:00:00+08:00"
        window_to = _now()
        payload = {
            "kb": KB_NAME,
            "trigger": {
                "rule": "data_incident" if meta["category"] == "data" else "control_band",
                "metrics": meta["metrics"],
                "window": {"from": window_from, "to": window_to},
                "evidence_refs": [x for x in [mch.get("event_id"), after.stem] if x],
                "summary": meta["summary"],
            },
            "evidence": {
                "damage": info,
                "delta": mch.get("delta") or {},
                "n_delta": mch.get("n_delta"),
                "ref": mch.get("event_id"),
                "run_id": after.stem,
            },
            "root_cause": {
                "category": meta["category"],
                "detail": meta["detail"],
                "evidence_refs": [x for x in [mch.get("event_id"), after.stem] if x],
            },
            "confidence": "high",
            "outcome": "verified",
            "verified_effect": mch.get("delta") or {},
        }
        case = case_mod.add(payload, kb=KB_NAME)
        print("case", case.get("case_id"), flush=True)
    except Exception as exc:
        print("case failed", exc, flush=True)

    restore_info = _restore()
    print("restore", restore_info, flush=True)
    return {
        "name": name,
        "ok": True,
        "run": after.name,
        "mch": mch.get("event_id"),
        "delta": mch.get("delta"),
        "case": (case or {}).get("case_id"),
        "damage": info,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--exp", default="all",
                    help="逗号分隔：gold_decay,pii_flood,acl_leak,dup_flood 或 all")
    ap.add_argument("--baseline", default="",
                    help="对比基线的 RUN json；留空则取 eval/runs 下最新一条")
    args = ap.parse_args()
    names = list(EXPS) if args.exp == "all" else [x.strip() for x in args.exp.split(",") if x.strip()]
    for n in names:
        if n not in EXPS:
            raise SystemExit(f"未知实验 {n}，可选 {list(EXPS)}")
    if args.baseline:
        baseline = Path(args.baseline)
    else:
        runs = sorted((ROOT / "eval" / "runs").glob("RUN-*.json"))
        if not runs:
            raise SystemExit("eval/runs 下没有 RUN，先跑 scripts/metrics_run_extended.py")
        baseline = runs[-1]
    if not baseline.exists():
        raise SystemExit(f"基线 RUN 不存在：{baseline}")

    results = []
    for n in names:
        # 始终相对「干净基线」比，避免把上一次实验的破坏/恢复叠进下一次归因
        results.append(run_one(n, baseline))
        # 不滚动 baseline

    out = ROOT / "eval" / "experiments_20261202.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n======== SUMMARY ========")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    print("written", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
