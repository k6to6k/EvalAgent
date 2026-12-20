"""给知识库出题的三件工具：抽样块、追加题、校验 qa.jsonl。

`kb/wiki_zh` 有 100,020 块、`chunks.jsonl` 72MB，出题的人（或模型）没法整文件读。
所以：

    sample   固定种子抽样，按批写成小文本文件，一次只读一批（10 块 ≈ 3 千字）
    append   把一小批写好的题先校验、再追加进 qa.jsonl——坏的题进不了库
    check    复核整份 qa.jsonl：chunk_id 在不在、答案是否逐字出自原文、qid 有没有重

工具不写题——题得有人（或模型）读了原文才写得出来。工具负责把原料摊开，
再把错题挡在门外。分数看着漂亮但题是错的，比没有分更糟。
"""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

from . import config, kbstore

# 出题的块要"有正文、能抠出一句完整话"，所以过滤条件比切块时更严一点。
MIN_LEN = 150
MAX_LEN = 1200
TYPES = ("fact", "number", "relation")
MIN_ANSWER = 8    # 短于这个字数的"答案"多半是随手截的词，不是句子
MAX_ANSWER = 120

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WS = re.compile(r"\s+")


# ---------------------------------------------------------------- 抽样
def _cjk_ratio(text: str) -> float:
    return len(_CJK.findall(text)) / max(len(text), 1)


def is_usable(text: str, min_len: int = MIN_LEN, max_len: int = MAX_LEN) -> bool:
    """这一块适合出题吗：长度合适、中文为主、有句子、不是表格残片。"""
    t = (text or "").strip()
    if not min_len <= len(t) <= max_len:
        return False
    if _cjk_ratio(t) < 0.5:
        return False
    if "。" not in t and "；" not in t:
        return False
    if t.count("|") > 4 or t.count("==") > 2:
        return False
    return True


def collect_usable(chunks_path: Path, min_len: int = MIN_LEN,
                   max_len: int = MAX_LEN) -> list[dict]:
    """读出所有能出题的块。10 万块约 70MB 文本，一次性读进来没问题。"""
    out: list[dict] = []
    for c in kbstore.read_jsonl(Path(chunks_path)):
        text = str(c.get("text") or "")
        if is_usable(text, min_len, max_len):
            out.append({
                "chunk_id": str(c["chunk_id"]),
                "doc_id": str(c.get("doc_id") or ""),
                "title": str(c.get("title") or ""),
                "text": text,
            })
    return out


_BATCH_HEAD = """=== 第 {i} 批 / 共 {n} 批 ===
这一批 {k} 个块，题号从 wz-{first:04d} 起顺延。

写题规则（每条都要守）：
1. 一个块出 1 道中文题，不超过 40 字；问句里带上这个块的实体名或标题里的词。
2. reference_answer 必须是该块原文里的「一个完整句」：逐字照抄、含句末标点，
   不许合并两句、不许改写、不许删字。整句超过 80 字时只抄其中一处完整子句，仍然逐字。
3. gold_chunk_ids 只写该块的 chunk_id，原样复制，不许自己编编号。
4. type 取 fact（人/物/地点/归属）、number（年份/数量/长度/比例）、relation（A 与 B 的关系）。
5. 一行一个 JSON 对象，写进本批的小文件，再用 qa_tool.py append 追加进 kb/wiki_zh/qa.jsonl；
   已经写好的行不许改、不许覆盖。
6. 某块里找不到可用的完整句（纯列表、表格、残句）就跳过它，这一号空着，
   不要拿下一块顶这个号。
7. 块的第一句可能是从上一块接过来的半句（开头没主语，或从"并且/但是"起头），
   别拿它出题，往后找完整句。
8. 原文是繁体就照抄繁体，不要转成简体；数字、年份、百分比照原样（问句仍用简体）。

模板：
{{"qid": "wz-{first:04d}", "question": "……", "type": "fact", "answerable": true, "reference_answer": "……", "gold_chunk_ids": ["……"]}}

"""


def sample(chunks_path: Path, out_dir: Path, *, n: int = 200, seed: int = 20261101,
           per_batch: int = 10, min_len: int = MIN_LEN, max_len: int = MAX_LEN,
           exclude_answered: bool = True) -> dict:
    """抽样并写成 batch_XX.txt（每批自包含：规则 + 块 + 模板）。

    同一个库里已经有 qa.jsonl 时，默认跳过已经被出过题的块，加题不会撞车。
    """
    usable = collect_usable(chunks_path, min_len, max_len)
    if not usable:
        raise ValueError("没有一个块符合出题条件（把 min_len 调小试试）")
    used = _answered_chunks(Path(chunks_path).parent / "qa.jsonl") if exclude_answered else set()
    pool = [c for c in usable if c["chunk_id"] not in used]
    if not pool:
        raise ValueError("能出题的块都已经出过题了（要重来就先删掉 qa.jsonl）")
    picked = random.Random(seed).sample(pool, min(n, len(pool)))

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    groups = [picked[i:i + per_batch] for i in range(0, len(picked), per_batch)]
    rows: list[tuple[str, str, str]] = []
    first = 1
    for bi, group in enumerate(groups, start=1):
        lines = [_BATCH_HEAD.format(i=bi, n=len(groups), k=len(group), first=first)]
        for ci, c in enumerate(group, start=1):
            lines += [
                f"<<<CHUNK {ci}>>>",
                f"chunk_id: {c['chunk_id']}",
                f"title: {c['title']}",
                "text:",
                c["text"],
                f"<<<END CHUNK {ci}>>>",
                "",
            ]
        name = f"batch_{bi:02d}.txt"
        (out / name).write_text("\n".join(lines), encoding="utf-8")
        rows += [(name, c["chunk_id"], c["title"]) for c in group]
        first += len(group)

    (out / "index.tsv").write_text(
        "batch\tchunk_id\ttitle\n" + "".join(f"{b}\t{c}\t{t}\n" for b, c, t in rows),
        encoding="utf-8")
    return {"usable": len(usable), "excluded": len(used), "sampled": len(picked),
            "batches": len(groups), "per_batch": per_batch, "seed": seed,
            "out_dir": str(out)}


def _answered_chunks(qa_path: Path) -> set[str]:
    """已经出过题的块（qa.jsonl 里出现过的 gold_chunk_ids）。"""
    if not qa_path.exists():
        return set()
    out: set[str] = set()
    for q in kbstore.read_jsonl(qa_path):
        for cid in q.get("gold_chunk_ids") or []:
            out.add(str(cid))
    return out


# ---------------------------------------------------------------- 校验
def _flat(text: str) -> str:
    """只抹掉空白：答案要逐字出现，标点必须原样。"""
    return _WS.sub("", text or "")


def _paths(kb_name: str, kb_root: Path | None, qa_path: Path | None,
           chunks_path: Path | None) -> tuple[Path, Path, Path]:
    root = Path(kb_root) if kb_root is not None else (config.KB_DIR / kb_name)
    qa_p = Path(qa_path) if qa_path is not None else (root / "qa.jsonl")
    ch_p = Path(chunks_path) if chunks_path is not None else (root / "chunks.jsonl")
    return root, qa_p, ch_p


def _load_texts(chunks_path: Path) -> dict[str, str]:
    return {str(c["chunk_id"]): str(c.get("text") or "")
            for c in kbstore.read_jsonl(chunks_path)}


def _report(kb_name: str, qa_p: Path) -> dict:
    return {"kb": kb_name, "path": str(qa_p), "n": 0, "errors": [], "warnings": [],
            "types": {}, "docs": set(), "n_answerable": 0}


def _finish(rep: dict) -> dict:
    rep["n_docs"] = len(rep.pop("docs"))
    return rep


def _validate(qa: dict, tag: str, texts: dict[str, str],
              seen_qid: dict[str, int], seen_q: dict[str, int], rep: dict) -> None:
    """一行的全部规则；问题写进 rep['errors'] / rep['warnings']，通过则只累加计数。"""
    rep["n"] += 1
    qid = str(qa.get("qid") or "").strip()
    if not qid:
        rep["errors"].append(f"{tag}：没有 qid")
    elif qid in seen_qid:
        rep["errors"].append(f"{tag}：qid 重复（{seen_qid[qid]} 已用过）")
    else:
        seen_qid[qid] = tag

    q = str(qa.get("question") or "").strip()
    if not q:
        rep["errors"].append(f"{tag}：question 是空的")
    elif len(q) > 60:
        rep["warnings"].append(f"{tag}：question 有 {len(q)} 字，太长了，检索容易被稀释")
    nq = _flat(q)
    if nq:
        if nq in seen_q:
            rep["warnings"].append(f"{tag}：question 与 {seen_q[nq]} 字面重复")
        else:
            seen_q[nq] = tag

    typ = str(qa.get("type") or "").strip()
    rep["types"][typ or "(空)"] = rep["types"].get(typ or "(空)", 0) + 1
    if typ not in TYPES:
        rep["warnings"].append(f"{tag}：type={typ!r} 不在 {list(TYPES)} 里")

    if not bool(qa.get("answerable", True)):
        rep["errors"].append(
            f"{tag}：本库不出无答案题（extract 模式拒答阈值是 0，必然不拒答，"
            f"无答案题只会把 f1 拉低）")
        return
    rep["n_answerable"] += 1

    ans = str(qa.get("reference_answer") or "").strip()
    gold = qa.get("gold_chunk_ids")
    if not ans:
        rep["errors"].append(f"{tag}：reference_answer 是空的")
    elif not MIN_ANSWER <= len(ans) <= MAX_ANSWER:
        rep["warnings"].append(
            f"{tag}：reference_answer 有 {len(ans)} 字，建议取 {MIN_ANSWER}～{MAX_ANSWER} 字的一整句")
    if not isinstance(gold, list) or not gold:
        rep["errors"].append(f"{tag}：gold_chunk_ids 得是非空数组")
        return

    hit_ok = False
    for cid in gold:
        cid = str(cid)
        if cid not in texts:
            rep["errors"].append(f"{tag}：gold_chunk_ids 里的 {cid} 在本库不存在")
            continue
        rep["docs"].add(cid.rsplit("_c", 1)[0])
        if ans and _flat(ans) in _flat(texts[cid]):
            hit_ok = True
    if ans and not hit_ok:
        rep["errors"].append(f"{tag}：reference_answer 在对应块原文里找不到（必须逐字照抄）")


def _parse(line: str, tag: str, rep: dict) -> dict | None:
    try:
        qa = json.loads(line)
    except json.JSONDecodeError as exc:
        rep["errors"].append(f"{tag}：不是合法 JSON（{exc}）")
        return None
    if not isinstance(qa, dict):
        rep["errors"].append(f"{tag}：不是 JSON 对象")
        return None
    return qa


def _qa_lines(path: Path) -> list[tuple[int, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as f:
        return [(ln, line) for ln, line in enumerate(f, start=1) if line.strip()]


def check(kb_name: str = "wiki_zh", *, kb_root: Path | None = None,
          qa_path: Path | None = None, chunks_path: Path | None = None,
          min_n: int = 0, update_meta: bool = False) -> dict:
    """复核整份 qa.jsonl；返回报告，errors 非空即不合格。"""
    root, qa_p, ch_p = _paths(kb_name, kb_root, qa_path, chunks_path)
    rep = _report(kb_name, qa_p)
    if not ch_p.exists():
        rep["errors"].append(f"找不到 {ch_p}，没法核对 gold_chunk_ids")
        return _finish(rep)
    if not qa_p.exists():
        rep["errors"].append(f"找不到 {qa_p}（出题后应该是 kb/{kb_name}/qa.jsonl）")
        return _finish(rep)

    texts = _load_texts(ch_p)
    seen_qid: dict[str, int] = {}
    seen_q: dict[str, int] = {}
    for ln, line in _qa_lines(qa_p):
        qa = _parse(line, f"第 {ln} 行", rep)
        if qa is not None:
            _validate(qa, str(qa.get("qid") or f"第 {ln} 行"), texts, seen_qid, seen_q, rep)

    if not rep["errors"] and rep["n"] == 0:
        rep["errors"].append(f"{qa_p} 是空的")
    if min_n and rep["n"] < min_n:
        rep["errors"].append(f"只有 {rep['n']} 题，少于要求的 {min_n} 题")
    if update_meta and not rep["errors"]:
        rep["meta"] = sync_meta(root, rep["n"])
    return _finish(rep)


def append(from_path: Path, kb_name: str = "wiki_zh", *, kb_root: Path | None = None,
           qa_path: Path | None = None, chunks_path: Path | None = None) -> dict:
    """把一批新题校验后追加进 qa.jsonl；有任何一条不合格就一条都不写。"""
    _, qa_p, ch_p = _paths(kb_name, kb_root, qa_path, chunks_path)
    rep = _report(kb_name, qa_p)
    if not ch_p.exists():
        rep["errors"].append(f"找不到 {ch_p}，没法核对 gold_chunk_ids")
        return _finish(rep)
    new = _qa_lines(Path(from_path))
    if not new:
        rep["errors"].append(f"{from_path} 里没有内容")
        return _finish(rep)

    texts = _load_texts(ch_p)
    seen_qid: dict[str, int] = {}
    seen_q: dict[str, int] = {}
    for ln, line in _qa_lines(qa_p):  # 老题的 qid 先占位，避免追加出重复
        qa = _parse(line, f"已有第 {ln} 行", rep)
        if qa is not None:
            seen_qid[str(qa.get("qid") or f"已有第 {ln} 行")] = f"已有第 {ln} 行"

    good: list[str] = []
    for ln, line in new:
        qa = _parse(line, f"新第 {ln} 行", rep)
        if qa is None:
            continue
        before = len(rep["errors"])
        _validate(qa, str(qa.get("qid") or f"新第 {ln} 行"), texts, seen_qid, seen_q, rep)
        if len(rep["errors"]) == before:
            good.append(json.dumps(qa, ensure_ascii=False))

    if rep["errors"]:
        rep.update({"n": 0, "n_answerable": 0, "types": {}})
        rep["docs"] = set()
        return _finish(rep)
    with qa_p.open("a", encoding="utf-8") as f:
        for line in good:
            f.write(line + "\n")
    rep["appended"] = len(good)
    rep["total"] = len(_qa_lines(qa_p))
    return _finish(rep)


def sync_meta(kb_root: Path, n_qa: int) -> dict:
    """把 meta.json 里的 n_qa / gold_rule 改成与 qa.jsonl 一致，其它字段原样保留。"""
    path = Path(kb_root) / "meta.json"
    meta = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    meta["n_qa"] = int(n_qa)
    meta["gold_rule"] = ("按块出题：gold_chunk_ids 即该块自身，reference_answer 逐字取自"
                         "该块原文（scripts/qa_tool.py check 校验）")
    kbstore.write_json(path, meta)
    return meta
