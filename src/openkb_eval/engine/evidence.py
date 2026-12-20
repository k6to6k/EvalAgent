"""RUN 记录：给一次指标计算定编号、落盘、渲染成人类可读的摘要。

编号格式与页面原型一致：`RUN-YYYYMMDD-NNNN`，按天递增，从目录里已有的文件数推出来
（不依赖数据库，重跑不会撞号）。

落盘产物（`eval/runs/`）：
  RUN-…json   完整记录（指标 + 口径参数 + 版本 + N/A 原因），报告中心与看板的唯一事实源
  RUN-…md     同一份记录的人类可读版，给人看、给 PR 贴

**记录形状以指标引擎为准**：一行 = 一个计算项（``metric_id``），带 ``requirement_id``
（合同条目）、``status``、``sample``、``confidence_interval``。本模块只**读**这些字段
渲染，不重排、不改值；早期 RUN（``mid`` / ``light``）仍能渲染，故取值走
:func:`_field` 一类的兼容访问器。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

#: 状态 → 中文标签。``observation`` 是引擎的"可算但不出灯"（样本不足/无目标值）。
_LIGHT_TEXT = {"green": "绿", "yellow": "黄", "red": "红", "observe": "观察",
               "observation": "观察", "trend": "趋势", "na": "—", "failed": "失败"}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


#: 聚合题集指纹的算法版本。老 RUN 没有这个字段，判「不可判定」而不是「变了」。
DATASET_FP_VERSION = "agg-v1"


def dataset_fingerprint(ds_root: str | Path) -> dict:
    """把 `<ds_root>/*/cases.jsonl` 全部按目录名排序后聚合成一个指纹。

    为什么不用 `file_sha256(case_files[0])`：那只覆盖排序后的**第一个**数据集，
    新增一个目录（例如 AI-GEN）就会让"指纹"变成新目录的哈希，而题集本身
    有没有变完全测不出来。这里把每个卷的**目录名 + 原始字节**依次喂进同一个
    sha256，任何一道增删改都会改变结果。

    返回：`{fingerprint, n, files, datasets, version}`
      datasets: {卷名: {"n": 题数, "sha256": 单卷哈希}}，供归因时逐卷 diff。
    """
    root = Path(ds_root)
    files = sorted(root.glob("*/cases.jsonl"), key=lambda p: p.parent.name) if root.is_dir() else []
    h = hashlib.sha256()
    per: dict[str, dict] = {}
    total = 0
    for path in files:
        name = path.parent.name
        raw = path.read_bytes()
        # 目录名参与哈希：防止两个卷内容互换后指纹不变
        h.update(name.encode("utf-8"))
        h.update(b"\x00")
        h.update(raw)
        h.update(b"\x00")
        n = sum(1 for line in raw.splitlines() if line.strip())
        per[name] = {"n": n, "sha256": file_sha256(path)}
        total += n
    return {
        "fingerprint": h.hexdigest(),
        "n": total,
        "files": len(per),
        "datasets": per,
        "version": DATASET_FP_VERSION,
    }


def next_run_id(out_dir: Path, now: datetime | None = None) -> str:
    day = (now or datetime.now()).strftime("%Y%m%d")
    seq = 0
    for p in Path(out_dir).glob(f"RUN-{day}-*.json"):
        try:
            seq = max(seq, int(p.stem.rsplit("-", 1)[1]))
        except (IndexError, ValueError):
            continue
    return f"RUN-{day}-{seq + 1:04d}"


def build(*, run_id: str, kb: dict, dataset: dict, system: dict, versions: dict,
          computed: dict, observations: dict | None = None,
          created_at: datetime | None = None) -> dict:
    """把 metrics.compute 的结果包成一条 RUN 记录（不改其中任何数值）。

    逐题观测（``cases``）不写进 json，而是由 :func:`save` 单独写成
    ``RUN-*.cases.jsonl``——json 保持“一屏能看完”的聚合视图，明细另存。
    """
    return {
        "run_id": run_id,
        "created_at": (created_at or datetime.now()).isoformat(timespec="seconds"),
        "kb": kb,
        "dataset": dataset,
        "system": system,
        "versions": versions,
        "n": computed.get("n", 0),
        "k_dist": computed.get("k_dist", {}),
        "counts": computed.get("counts", {}),
        "metrics": computed.get("metrics", []),
        "corpus": computed.get("corpus", {}),
        "observations": observations or {},
        # 内部字段，save() 会剥离后单独落盘，不出现在 RUN json 里
        "_cases": computed.get("cases") or [],
    }


def save(record: dict, out_dir: Path) -> dict[str, str]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    body = {k: v for k, v in record.items() if not k.startswith("_")}
    cases = record.get("_cases") or []
    jp = out / f"{record['run_id']}.json"
    mp = out / f"{record['run_id']}.md"
    jp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_text(to_markdown(body), encoding="utf-8")
    written = {"json": str(jp), "md": str(mp)}
    if cases:
        cp = out / f"{record['run_id']}.cases.jsonl"
        cp.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n",
                      encoding="utf-8")
        written["cases"] = str(cp)
    return written


def _adapter_suffix(sysinfo: dict) -> str:
    """系统名后面跟配置出处，便于从 RUN 反查用的哪份 adapter.yaml。"""
    name = str(sysinfo.get("adapter_name") or "").strip()
    cfg = str(sysinfo.get("adapter_config") or "").strip()
    parts = [x for x in (name, cfg) if x]
    return f"（{' · '.join(parts)}）" if parts else ""


def _retriever_label(sysinfo: dict) -> str:
    """检索器 + 来源标记。declared = 被测方声明；unknown = 没声明。"""
    name = sysinfo.get("retriever") or "unknown"
    note = str(sysinfo.get("retriever_note") or "").strip()
    if sysinfo.get("retriever_source") == "declared":
        return f"{name}（被测方自述{('：' + note) if note else ''}）"
    if name == "unknown":
        return "未声明"
    return str(name)


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.3f}"


# ---- 记录字段兼容访问器 -------------------------------------------------
# 引擎返回的是 `metric_id` / `requirement_id` / `status` / `sample` /
# `confidence_interval`；早期 RUN 用的是 `mid` / `light` / `n` / `ci`。
# 渲染层两种都认，**读不到就留空**，不猜值。

def _mid(entry: dict) -> str:
    return str(entry.get("metric_id") or entry.get("mid") or "")


def _req(entry: dict) -> str:
    return str(entry.get("requirement_id") or "")


def _label(entry: dict) -> str:
    """指标列：``合同条目 · 计算项``。两者相同（老记录）时只写一次。"""
    req, code = _req(entry), _mid(entry)
    if req and code and req != code:
        return f"{req} · {code}"
    return req or code or "—"


def _status(entry: dict) -> str:
    return str(entry.get("status") or entry.get("light") or "")


def _status_text(entry: dict) -> str:
    state = _status(entry)
    return _LIGHT_TEXT.get(state, state)


def _reason(entry: dict) -> str:
    """判定/缺席原因。引擎把可读说明放 ``reason``，早期放 ``na_reason``。"""
    return str(entry.get("reason") or entry.get("na_reason") or entry.get("light_reason") or "")


def _n(entry: dict) -> object:
    sample = entry.get("sample")
    if isinstance(sample, dict):
        return sample.get("valid_count")
    return entry.get("n")


def _ci_of(entry: dict) -> dict:
    """区间统一成 ``{low, high, method}``；两种形状都没有就返回空 dict。"""
    raw = entry.get("confidence_interval") or entry.get("ci") or {}
    if not isinstance(raw, dict) or not raw:
        return {}
    return {"low": raw.get("lower", raw.get("low")), "high": raw.get("upper", raw.get("high")),
            "method": raw.get("method")}


def _ci(ci: dict) -> str:
    if not ci or ci.get("low") is None:
        return "—"
    return f"[{ci['low']:.3f}, {ci['high']:.3f}] {ci.get('method') or ''}".rstrip()


def _target_text(entry: dict) -> str:
    """目标列。引擎的 target 是 ``{operator, value, tolerance,...}``；
    早期是 ``target`` + ``direction``。没有来源的目标值本来就不该出现，一律「—」。"""
    target = entry.get("target")
    if target is None:
        return "—"
    if isinstance(target, dict):
        value = target.get("value")
        if value is None:
            return "—"
        operator = target.get("operator")
        if operator == "at_least":
            return f"≥{value:.2f}"
        if operator == "at_most":
            return f"≤{value:.2f}"
        if operator == "near":
            tolerance = target.get("tolerance")
            return f"≈{value:.2f}" + (f"±{tolerance}" if tolerance is not None else "")
        return f"{value:.2f}"
    direction = entry.get("direction", ">=")
    return f"{'≥' if direction == '>=' else '≤'}{target:.2f}"


def _ks(k_map: dict | None) -> str:
    if not k_map:
        return "—"
    return "/".join(str(v) for v in sorted(set(k_map.values())))


#: ``note`` 里只是"口径 XX"兜底值时，不值得占"依据"列
_NOTE_FILLER_PREFIX = "口径 "


def _basis(entry: dict) -> str:
    """台账「依据」列：判定理由 + 有价值的附注。

    单用 ``light_reason`` 会丢掉复核所需的关键统计（M1-15 的"扫描多少篇、
    过期多少篇"就写在这里）；单用 ``note`` 又会让每一行都显示"口径 XX"。
    所以：判定理由必留，附注只在**不是兜底文案**时追加。
    """
    reason = _reason(entry)
    note = str(entry.get("note") or "")
    if note and not note.startswith(_NOTE_FILLER_PREFIX):
        return f"{reason}；{note}" if reason else note
    return reason


def _components_section(record: dict) -> list[str]:
    """把带 ``components`` 的记录摊平成一张子项表（早期形状才有）。

    一行 = 一个计算项以后，一个编号背后不再堆 8 个口径（M1-06 拆成 8 个
    ``metric_id``），本表通常为空；保留它是为了让老 RUN 仍然能展开。
    """
    rows: list[tuple[str, str, dict]] = []
    for metric in record.get("metrics", []):
        for part in metric.get("components") or []:
            rows.append((_mid(metric), metric.get("name", ""), part))
    if not rows:
        return []
    out = ["", f"## 扩展指标全量（{len(rows)} 个计算项）", "",
           "同一编号下的多项拆解；值以台账为准，本表用于看口径细节。", "",
           "| 指标 | 子项 | 数值 | 95% CI | n | 状态 | 说明 |",
           "|---|---|---|---|---|---|---|"]
    for mid, parent, part in rows:
        value = part.get("value")
        state = "N/A" if value is None else _status_text(part)
        note = _basis(part)   # 与台账同一套规则：判定理由必留，"口径 XX" 兜底不重复
        out.append(
            f"| {mid} | {part.get('name') or parent} | {_fmt(value)} "
            f"| {_ci(_ci_of(part))} | {_n(part) or '—'} | {state} | {note} |")
    return out


def to_markdown(record: dict) -> str:
    ds = record.get("dataset") or {}
    kb = record.get("kb") or {}
    sysinfo = record.get("system") or {}
    ver = record.get("versions") or {}
    # 缺 audit 探针时 n_docs / n_chunks 是 None——**不能印成 None**，也不能填 0：
    # 前者像 bug，后者是假数据。显式标「未提供」并指向原因。
    def _count(value: object) -> str:
        return "未提供" if value is None else str(value)

    lines = [
        f"# {record['run_id']}",
        "",
        f"- 生成时间：{record.get('created_at', '')}",
        f"- 知识库：`{kb.get('name', '')}`（{_count(kb.get('n_docs'))} 篇 / "
        f"{_count(kb.get('n_chunks'))} 块，{kb.get('lang', '')}）",
        f"- 题集：`{ds.get('path', '')}`（{ds.get('n', '?')} 题，"
        f"sha256 `{(ds.get('sha256') or '')[:8]}`）",
        # 检索方式是被测方自述的，不是评测方探测出来的——不标来源会被当成实测值。
        f"- 系统：{sysinfo.get('name', 'in-process')}{_adapter_suffix(sysinfo)} · "
        f"检索 {_retriever_label(sysinfo)} · "
        f"答案 {sysinfo.get('answer_mode')} · K {_ks(sysinfo.get('k_map'))}",
        f"- 版本：{ver.get('embed_model')} / dim {_count(ver.get('dim'))} / "
        f"chunk {_count(ver.get('chunk_size'))} / probe {ver.get('probe_version')}",
        "",
        f"指标 {record['counts'].get('computed', 0)} 条可算、"
        f"{record['counts'].get('na', 0)} 条 N/A；状态分布 "
        f"{record['counts'].get('by_status') or record['counts'].get('by_light', {})}",
        "",
        "| 指标 | 名称 | 数值 | 95% CI | 目标 | 状态 | 依据 |",
        "|---|---|---|---|---|---|---|",
    ]
    for m in record.get("metrics", []):
        if m.get("value") is None:      # N/A 单列一张表，别在台账里刷两遍
            continue
        lines.append(
            f"| {_label(m)} | {m.get('name', '')} | {_fmt(m.get('value'))} "
            f"| {_ci(_ci_of(m))} | {_target_text(m)} | {_status_text(m)} | {_basis(m)} |")
    na = [m for m in record.get("metrics", []) if m.get("value") is None]
    if na:
        lines += ["", f"## N/A {len(na)} 条（禁止估计值）", "",
                  "| 指标 | 名称 | 原因 |", "|---|---|---|"]
        lines += [f"| {_label(m)} | {m.get('name')} | {_reason(m)} |" for m in na]
    lines += _components_section(record)
    obs = record.get("observations") or {}
    if obs:
        lines += ["", "## 观测量（不进指标、不着灯）", ""]
        lines += [f"- {k}：{v}" for k, v in obs.items()]
    return "\n".join(lines) + "\n"
