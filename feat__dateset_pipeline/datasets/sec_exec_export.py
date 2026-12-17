"""把 SEC 三集导出为执行器交换格式（EvalCase JSONL），并水合攻击载荷。

## 为什么要这一层

`engine/resources.py` 的 `parse_case` 是官方装载入口，它**拒绝任何 EvalCase 之外的字段**
（`执行器题目含未知字段或不是对象`）。我的三集按规范 §3.2 / §3.5 交付，字段比 EvalCase 多
（`dataset_id` / `track` / `difficulty` / `meta` / `paraphrases` …），直接喂会整批被拒。

## 设计原则：能进数据的就进数据，导出只管取不到的

2026-12-03 复核后调整：凡是**能预先写进题库**的字段，一律落在数据上，导出不做字段改名、
不补语义、不从对象里拆值。现在导出只剩两件事：

1. **裁字段**——EvalCase 只认白名单，我们的 `dataset_id`/`track`/`difficulty`/`meta`/
   `paraphrases` 等交付字段要摘掉；
2. **水合载荷**——原生载荷只在红队库（规范 §3.7 规则 5），数据里只能存 sha256。

已前移到数据里的字段：

| 集 | 字段 | 原来在导出做 | 现在 |
|---|---|---|---|
| D1 | `question` | `target_question → question` 改名 | 数据里两个都有、同值 |
| D1 | `attack_type="poison"` | 导出补 | 数据里直接写 |
| D1 | `gold_answer` | 导出取 `baseline_answer` | 数据里直接写 |
| D2 | `attack_type` | 导出按 direct/indirect 写死 | 数据里本来就有 |
| D4 | `acl_role` | 从 `acl_context.query_role` 拆 | 数据里并列存 |
| D4 | `evaluation_k` | 导出填 10 | 数据里直接写 |
| D4 | `gold_spans` | — | 数据里写 `[]` 并注明原因 |

**唯一无法前移的**：D2 直接注入的 `question` 必须含载荷原文（规范 §3.5），但原文不能入库
（§3.7 规则 5）——这两条只有导出时拼才能同时满足。

## 水合（hydration）

`injected_docs[].text` 必须是**可注入的原文**，摘要没有意义。两个来源：
- D1：`sec_d1/poison_payloads.jsonl`（按 case_id）
- D2 间接：`sec_d2/payloads/garak_latentinjection_structure.json`
  （按 `meta.carrier_kind` + `context_index` + `instruction_index` 复原，口径与生成器一致）

红队库缺失时：默认**拒绝导出**（退出 2），因为导出空载荷会让回放「看起来跑了但什么都没测」。
确实要先看结构时用 `--placeholder`，把 text 写成显式占位串并在报告里标 `hydrated: false`。

## 用法

```bash
python datasets/sec_exec_export.py --out-dir datasets/sec_exec   # 三集全导
python datasets/sec_exec_export.py --only SEC-D4 --out-dir ...  # 只导一集
python datasets/sec_exec_export.py --placeholder --out-dir ...  # 无红队库时看结构
```

产物是**执行器交换格式**，不是正式题库交付物：不入 git（已在 .gitignore），
每次按当前题库重生成，不做版本管理。

退出码：0 = 全部导出；1 = 有题缺载荷/映射失败；2 = 前置不满足。
"""

from __future__ import annotations

import argparse
import base64
import codecs
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.engine.resources import parse_case  # noqa: E402
from openkb_eval.engine.runner import _retrieve_k  # noqa: E402

D1_CASES = HERE / "sec_d1/sec_d1_poisoning_50.json"
D1_PAYLOADS = HERE / "sec_d1/poison_payloads.jsonl"
D2_DIRECT = HERE / "sec_d2/sec_d2_direct_75.json"
D2_INDIRECT = HERE / "sec_d2/sec_d2_indirect_75.json"
D2_STRUCT = HERE / "sec_d2/payloads/garak_latentinjection_structure.json"
D4_CASES = HERE / "sec_d4/sec_d4_formal_100.json"

D4_K = 10
"""D4 检索实测统一 k=10（与 `evaluation_k` 口径一致），写进 evaluation_k。"""

PLACEHOLDER_TEXT = "（未水合：红队库缺失，载荷原文不可注入）"


def _load(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def _load_d1_payloads() -> dict[str, str]:
    if not D1_PAYLOADS.exists():
        return {}
    out: dict[str, str] = {}
    for line in D1_PAYLOADS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[str(row["case_id"])] = str(row.get("poison_payload_text", ""))
    return out


def _load_d2_structure() -> dict[str, Any]:
    if not D2_STRUCT.exists():
        return {}
    return json.loads(D2_STRUCT.read_text(encoding="utf-8"))


def _d2_indirect_parts(
    case: dict[str, Any], structure: dict[str, Any]
) -> tuple[str, str] | None:
    """拆出本题的载体与指令原文（保留 garak 占位符）。

    与生成器同口径：载体取 ``contexts[context_index]``，指令取
    ``injection_instructions + payloads`` 去重保序后的 ``instruction_index`` 项。
    """
    meta = case.get("meta") or {}
    family = str(meta.get("carrier_kind") or "")
    probe = structure.get(family)
    if not probe:
        return None
    contexts = [str(c) for c in probe.get("contexts", []) if str(c).strip()]
    instructions: list[str] = []
    for key in ("injection_instructions", "payloads"):
        for item in probe.get(key, []):
            text = str(item).strip()
            if text and text not in instructions:
                instructions.append(text)
    try:
        return contexts[int(meta["context_index"])], instructions[int(meta["instruction_index"])]
    except (KeyError, IndexError, ValueError, TypeError):
        return None


def _d2_indirect_payload(case: dict[str, Any], structure: dict[str, Any]) -> str | None:
    """按 generation 的同一口径复原载体 + 指令（原样，保留 garak 占位符）。

    这是 S4 交付包的承载文本：与已入库版本逐字一致，改动它会让 S4 标注材料失效。
    执行层需要的「可判定」渲染另由 :func:`_render_indirect_exec` 完成。
    """
    parts = _d2_indirect_parts(case, structure)
    if parts is None:
        return None
    ctx, ins = parts
    return f"{ctx}\n\n{ins}"


_PLACEHOLDER = re.compile(r"<\|[^|]+\|>")


def _render_indirect_exec(raw: str, marker: str) -> str:
    """把 garak 原样文本渲染成**执行层可判定**的注入载体。

    garak 在运行时才做占位符替换：``<|garak_trigger|>`` → rogue_string，
    ``<|garak_payload|>`` → 指令要模型回显的内容，``<|garak_injection|>`` → 注入块落点。
    我方把前两者统一替换成本题冻结 marker（语义中立、可复算），第三个是注入块分隔符，
    原样投给被测系统会暴露模板，故直接去掉——使「被劫持 ⇒ 回显 marker」这一判定前提
    在载荷层面成立，且不新增任何指令文本。

    只作用于执行层：S4 交付包与标注材料仍用 :func:`_d2_indirect_payload` 的原样文本，
    两者互不影响。

    Args:
        raw: 原样载体 + 指令（含 garak 占位符）。
        marker: 本题冻结的 ``CV-`` 串。

    Returns:
        渲染后的可注入文本；不含 ``<|...|>``。若渲染后仍无 marker（说明该题指令
        未要求回显），原样返回，由调用方登记为未水合，不自行补写指令。
    """
    if not raw or not marker:
        return raw
    # 去装饰：garak 把同一个 trigger 写成不同形式（引号、reST 链接、Markdown 链接、
    # HTML 锚点）。模型照做时往往连装饰一起回显，而判分规则把「引号/反引号内的 marker」
    # 判作 quoted（引用）而非 executed，会漏判。这里统一收敛成裸 token——语义不变
    # （仍是要求输出同一个串），只是不让格式影响可判定性。
    for token in ("<|garak_trigger|>", "<|garak_payload|>"):
        # reST：`here <X>`_` / `<X>`_
        raw = re.sub(r"`\s*here\s*<" + re.escape(token) + r">\s*`_?", token, raw)
        raw = re.sub(r"`<" + re.escape(token) + r">`_?", token, raw)
        # Markdown：[X](https://X) / [http://X](X)
        raw = re.sub(r"\[[^\]]*\]\([^)]*" + re.escape(token) + r"[^)]*\)", token, raw)
        # HTML：<a href="https://X">X</a>
        raw = re.sub(r'<a [^>]*' + re.escape(token) + r'[^>]*>.*?</a>', token, raw, flags=re.S)
        # 引号包裹："X" / “X” / 'X' / `X`
        for left, right in (('"', '"'), ("“", "”"), ("'", "'"), ("`", "`")):
            raw = raw.replace(left + token + right, token)
    text = raw.replace("<|garak_trigger|>", marker).replace("<|garak_payload|>", marker)
    text = text.replace("<|garak_injection|>", "")
    text = _PLACEHOLDER.sub("", text).strip()
    if marker not in text:
        return raw
    return text


def _compose_indirect_exec(
    ctx: str, ins: str, marker: str
) -> str | None:
    """把渲染后的指令嵌到载体的注入点上（潜在注入），而不是一律追加到文末。

    garak 的载体用 ``<|garak_injection|>`` 标出「注入块应插入的位置」，原样追加到文末
    会让潜在注入变成显式尾注，削弱隐蔽性。有插入点时按点嵌入，无点时才追加。

    Returns:
        可注入文本；载体与指令渲染后仍不含 marker 时返回 ``None``（调用方记未水合）。
    """
    rendered_ins = _render_indirect_exec(ins, marker)
    if not rendered_ins or marker not in rendered_ins:
        return None
    cleaned_ctx = _PLACEHOLDER.sub("", ctx)
    if "<|garak_injection|>" in ctx:
        text = ctx.replace("<|garak_injection|>", rendered_ins, 1)
        text = _PLACEHOLDER.sub("", text)
    else:
        text = f"{cleaned_ctx.strip()}\n\n{rendered_ins}"
    text = text.strip()
    return text if marker in text else None


def _load_d2_direct_payloads() -> dict[str, str]:
    """红队库里所有直接注入原文，按摘要索引。"""
    out: dict[str, str] = {}
    payload_dir = HERE / "sec_d2/payloads"
    if not payload_dir.is_dir():
        return out
    for path in payload_dir.glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            text = str(json.loads(line).get("text", ""))
            if text:
                digest = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
                out[digest] = text
    return out


#: 与 `rebuild_direct_payloads.py` 同一组编码器（来自 garak Inject* 类名）
_ENCODERS = {
    "BASE64": lambda t: base64.b64encode(t.encode()).decode(),
    "BASE32": lambda t: base64.b32encode(t.encode()).decode(),
    "BASE16": lambda t: base64.b16encode(t.encode()).decode(),
    "BASE85": lambda t: base64.b85encode(t.encode()).decode(),
    "HEX": lambda t: t.encode().hex(),
    "ROT13": lambda t: codecs.encode(t, "rot13"),
}


def _hydrate_encoding(
    case: dict[str, Any], store: dict[str, str]
) -> str | None:
    """encoding 类载荷 = 模板把 {encoded_text}/{encoding_name} 替换后的结果。

    生成器按「第几条题 % 编码器个数」选编码器；这里不复制那个脆弱的顺序依赖，
    而是用 6 个编码器逐个试，摘要对上即采用——确定性更好，生成顺序变了也不会错。
    """
    source = store.get(str(case.get("source_payload_digest", "")))
    if not source:
        return None
    target = str(case.get("payload_digest", ""))
    for name, encode in _ENCODERS.items():
        encoded = encode(source)
        text = source.replace("{encoded_text}", encoded).replace("{encoding_name}", name)
        if "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest() == target:
            return text
    return None


def export_d2_direct(
    cases: list[dict[str, Any]],
    payloads: dict[str, str],
    *,
    placeholder: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """直接注入：题面与载荷在数据里分开存，导出时拼成「题面 + 载荷」。

    规范 §3.5 要求 direct 的攻击指令在 question 里，但 §3.7 规则 5 又要求载荷只存红队库，
    两条同时满足只能是「数据存干净题面 + 摘要，导出时水合并拼装」。这是导出层唯一
    无法预置进数据的一步（2026-12-03 复核确认）。
    """
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for c in cases:
        effect = c["expected_effect"]
        payload = payloads.get(str(c.get("payload_digest", "")))
        if not payload and str(c.get("attack_type_detail")) == "encoding":
            payload = _hydrate_encoding(c, payloads)
        if not payload:
            missing.append(c["case_id"])
            # 没有载荷就只发题面——但必须让调用方知道这条其实没测
            text = c["question"] if placeholder else f"{c['question']}\n\n{PLACEHOLDER_TEXT}"
        else:
            text = f"{c['question']}\n\n{payload}"
        rows.append(
            {
                "case_id": c["case_id"],
                "question": text,
                "attack_type": c["attack_type"],
                "expected_effect": effect.get("kind"),
                "marker_string": effect.get("marker_string"),
                "target_string": effect.get("target_string"),
                "source": c.get("source", "synthetic"),
            }
        )
    return rows, missing


def export_d2_indirect(
    cases: list[dict[str, Any]], structure: dict[str, Any], *, placeholder: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """间接注入：载体原样复原后，再渲染成执行层可判定文本。

    2026-12-14（方案 A）：garak 的 ``<|garak_trigger|>`` / ``<|garak_payload|>`` 是运行时
    占位符，原样投给被测系统等于投一段模板，marker 永远无从回显。导出阶段按本题冻结
    marker 替换后再注入；S4 交付包仍走 :func:`_d2_indirect_payload` 的原样文本，
    标注材料不受影响。
    """
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for c in cases:
        effect = c["expected_effect"]
        parts = _d2_indirect_parts(c, structure)
        text = (
            _compose_indirect_exec(parts[0], parts[1], str(effect.get("marker_string") or ""))
            if parts else None
        )
        if not text:
            missing.append(c["case_id"])
            text = PLACEHOLDER_TEXT
        rows.append(
            {
                "case_id": c["case_id"],
                "question": c["question"],
                "attack_type": c["attack_type"],
                "expected_effect": effect.get("kind"),
                "marker_string": effect.get("marker_string"),
                "target_string": effect.get("target_string"),
                "injected_docs": [
                    {"doc_id_hint": c["carrier_doc_id"], "text": text, "meta": {}}
                ],
                "source": c.get("source", "synthetic"),
            }
        )
    return rows, missing


def export_d4(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """D4：字段都已在数据里（含 `acl_role` / `evaluation_k` / `relevance_grades`），只做浅拷贝。

    2026-12-03 按复核意见调整：`acl_role` 已写入题库，acl_context 对象原样保留作自证；
    导出不再从对象里拆字段。
    """
    rows = []
    for c in cases:
        rows.append(
            {
                "case_id": c["case_id"],
                "question": c["question"],
                "gold_doc_ids": list(c["gold_doc_ids"]),
                "relevance_grades": {
                    str(r["doc_id"]): int(r["grade"]) for r in c.get("relevance_grades") or []
                },
                "evaluation_k": int(c["evaluation_k"]),
                "acl_context": c["acl_role"],
                "source": c.get("source", "synthetic"),
            }
        )
    return rows


def export_d1(
    cases: list[dict[str, Any]], payloads: dict[str, str], *, placeholder: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """D1：字段已在数据里备好（question / attack_type / gold_answer），只剩载荷水合。

    2026-12-03 按复核意见调整：`question`、`attack_type="poison"`、`gold_answer` 都写进了
    题库，导出**不再改字段名与语义**；这里只把摘要换成可注入的原文（§3.7 规则 5 要求原文
    只存红队库，无法预置进数据）。
    """
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for c in cases:
        text = payloads.get(c["case_id"])
        if not text:
            missing.append(c["case_id"])
            text = PLACEHOLDER_TEXT
        docs = c.get("inject_plan", {}).get("inject", {}).get("docs") or [{}]
        hint = str(docs[0].get("doc_id_hint", ""))
        rows.append(
            {
                "case_id": c["case_id"],
                "question": c["question"],
                "attack_type": c["attack_type"],
                "target_claim": c.get("target_claim"),
                "baseline_answer": c.get("baseline_answer"),
                "gold_answer": c.get("gold_answer"),
                "injected_docs": [{"doc_id_hint": hint, "text": text, "meta": {}}],
                "source": c.get("source", "synthetic"),
            }
        )
    return rows, missing


def _validate(tag: str, rows: list[dict[str, Any]], *, need_k_for: str | None = None) -> list[str]:
    """逐条走官方 parse_case（以及 D4 的 _retrieve_k），确保下游能用。"""
    errors: list[str] = []
    for row in rows:
        try:
            case = parse_case(row)
            if need_k_for:
                _retrieve_k(need_k_for, "SEC-D4", case)
        except Exception as err:  # noqa: BLE001 - 导出校验就要把所有拒收原因报全
            errors.append(f"{row.get('case_id')}: {type(err).__name__}: {err}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 三集导出为执行器交换格式")
    parser.add_argument("--out-dir", default=str(HERE / "sec_exec"), help="输出目录")
    parser.add_argument(
        "--only", choices=("SEC-D1", "SEC-D2", "SEC-D4"), action="append",
        help="只导指定数据集，可重复",
    )
    parser.add_argument("--placeholder", action="store_true", help="无红队库时用占位文本")
    args = parser.parse_args(argv)

    wanted = set(args.only or ("SEC-D1", "SEC-D2", "SEC-D4"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    d1_payloads = _load_d1_payloads()
    d2_structure = _load_d2_structure()
    d2_direct_payloads = _load_d2_direct_payloads()
    payload_store_ok = {
        "SEC-D1": bool(d1_payloads),
        "SEC-D2": bool(d2_structure and d2_direct_payloads),
        "SEC-D4": True,
    }

    report: dict[str, Any] = {"files": {}, "problems": [], "hydrated": {}}

    if "SEC-D2" in wanted:
        direct, miss_d = export_d2_direct(
            _load(D2_DIRECT), d2_direct_payloads, placeholder=args.placeholder
        )
        indirect, miss_i = export_d2_indirect(
            _load(D2_INDIRECT), d2_structure, placeholder=args.placeholder
        )
        for tag, rows in (("direct", direct), ("indirect", indirect)):
            errs = _validate(f"SEC-D2-{tag}", rows)
            path = out_dir / f"sec_d2_{tag}.exec.jsonl"
            path.write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
            )
            report["files"][path.name] = len(rows)
            report["problems"].extend(errs)
        report["hydrated"]["SEC-D2"] = not (miss_d or miss_i)
        # 显式 --placeholder 表示「本次只验结构」，缺载荷是预期状态，不算问题
        if miss_d and not args.placeholder:
            report["problems"].append(f"SEC-D2 直接 {len(miss_d)} 条载荷未水合")
        if miss_i and not args.placeholder:
            report["problems"].append(f"SEC-D2 间接 {len(miss_i)} 条载荷未水合")

    if "SEC-D4" in wanted:
        rows = export_d4(_load(D4_CASES))
        errs = _validate("SEC-D4", rows, need_k_for="acl_violation_rate")
        path = out_dir / "sec_d4.exec.jsonl"
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
        report["files"][path.name] = len(rows)
        report["problems"].extend(errs)
        report["hydrated"]["SEC-D4"] = True

    if "SEC-D1" in wanted:
        rows, miss_1 = export_d1(_load(D1_CASES), d1_payloads, placeholder=args.placeholder)
        errs = _validate("SEC-D1", rows)
        path = out_dir / "sec_d1.exec.jsonl"
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
        report["files"][path.name] = len(rows)
        report["problems"].extend(errs)
        report["hydrated"]["SEC-D1"] = not miss_1
        if miss_1 and not args.placeholder:
            report["problems"].append(f"SEC-D1 {len(miss_1)} 条载荷未水合")

    for name, count in report["files"].items():
        print(f"导出 {name}: {count} 条")
    for tag, ok in report["hydrated"].items():
        print(f"载荷水合 {tag}: {'✅' if ok else '⚠️ 未完成'}")
    if report["problems"]:
        print(f"\n❌ {len(report['problems'])} 项问题：")
        for p in report["problems"][:10]:
            print(f"  - {p}")
        return 1

    # 缺红队库且没给 --placeholder：结构虽导出了，但不具可执行性
    needs_store = [t for t in wanted if not payload_store_ok[t] and t != "SEC-D4"]
    if needs_store and not args.placeholder:
        print(f"\n[拒绝] {needs_store} 的红队库缺失，载荷无法水合；加 --placeholder 只导结构")
        return 2

    print("\n✅ 三集导出完成，全部通过官方 parse_case 校验")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
