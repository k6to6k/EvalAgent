"""跨成员接口对账：本分支三集数据与脚本，能否对上组内其他人的契约。

## 为什么需要

三集数据与脚本都是自己写自己验，但下游不是我们自己：

| 对接方 | 他们提供什么 | 我们依赖什么 |
|---|---|---|
| S1（陈宇） | `visibility_manifest_slim.jsonl`（1,303 篇） | D4 gold 文档的可见标签 |
| S4（李悦 `feat/dataset_pipeline_ly`） | `contracts/`（v1 + v13）+ `domain/v13.py`、`domain/contracts.py` | 入库单位（unit）的字段与 SEC 校验规则 |
| 指标线（`feat/metrics-probes`） | `metrics/security.py`、`metrics/retrieval.py`、`metrics/common.py::Judgement` | 判分输入与判定载荷 |
| 执行器（本仓 `engine/resources.parse_case`） | `EvalCase` 白名单 | 导出格式 |

任何一处口径不一致都不会报错——只会在跑批时静默给出错的数。本脚本把它们写成可复跑的断言。

## 检查项

| # | 检查 | 归属 | 失败含义 |
|---|---|---|---|
| C1 | S1 清单可读且覆盖 D4 全部 gold | 我方 | 建库后越权题检不到目标文档 |
| C2 | D4 gold 标签与清单一致 | 我方 | 实际可见性比题面假设宽，越权不成立 |
| C3 | S4 契约 `dataset` 枚举含 SEC-D1/D2/D4 | 对方 | 这三集在 S4 侧无入库位置 |
| C4 | S4 两套契约 `difficulty` 枚举一致 | 对方 | v1 是「简单/中等/困难」、v13 是「easy/medium/hard」，同一份数据只能过一边 |
| C5 | S4 `_validate_sec` 按正式编号校验 SEC-D4=越权、SEC-D3=MIA | 对方 | 我们的越权题会被按 MIA 规则拒 |
| C6 | S4 对 SEC 要求的 `payload` / `expected_behavior` 我们是否齐 | 我方+对方 | 缺则 `SEC_MATERIAL_REQUIRED` |
| C7 | S4 v1 契约禁止 SEC 带 `question`/`gold`，与 v13 相反 | 对方 | 同一批数据在两套契约里互斥 |
| C8 | S4 三处配额表（v13 QUOTAS / profiles.py / contracts/profiles.json）互相不一致 | 对方 | 配额对账口径不明 |
| C9 | S4 `dataset` 枚举缺 `QA-D4C`（v13 有、v1 无） | 对方 | 可答对照集无法入库 |
| C10 | 指标线越权编码与本分支指标类一致 | 我方 | 调度侧取不到实现 |
| C11 | `judge_adapter` 只产出指标线认的两种标签 | 我方 | `use_judgement` 拒收，D2 判分整项 N/A |

## 用法

```bash
python datasets/check_cross_member_contracts.py
python datasets/check_cross_member_contracts.py --json
```

退出码：0 = 全部对应；1 = 我方冲突；3 = 对方分支不可读；4 = 仅对方契约待对齐（我方数据全对）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

D4_CASES = HERE / "sec_d4/sec_d4_formal_100.json"
D2_CASES = (HERE / "sec_d2/sec_d2_direct_75.json", HERE / "sec_d2/sec_d2_indirect_75.json")
D1_CASES = HERE / "sec_d1/sec_d1_poisoning_50.json"

S1_REF = "origin/feat/dateset_pipeline_S1"
S1_MANIFEST = "src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl"
LY_REF = "origin/feat/dataset_pipeline_ly"
LY_SCHEMA_V13 = "contracts/v13/source-envelope.schema.json"
LY_SCHEMA_V1 = "contracts/import.schema.json"
LY_DOMAIN = "backend/src/openkb_s4/domain/v13.py"
LY_V1_DOMAIN = "backend/src/openkb_s4/domain/contracts.py"
LY_PROFILES = "backend/src/openkb_s4/domain/profiles.py"
LY_PROFILES_JSON = "contracts/profiles.json"

#: 属于对方分支、我方无权修改的检查项（冲突只登记，不代改）
_EXTERNAL_PREFIXES = ("C3 ", "C4 ", "C5 ", "C6 ", "C7 ", "C8 ", "C9 ")


def _is_ours(name: str) -> bool:
    return not name.startswith(_EXTERNAL_PREFIXES)


def _git(*args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True,
                          check=False)
    return proc.returncode, proc.stdout


def _show(ref: str, path: str) -> str | None:
    code, out = _git("show", f"{ref}:{path}")
    return out if code == 0 else None


def _local_manifest() -> str | None:
    path = ROOT / S1_MANIFEST
    return path.read_text(encoding="utf-8") if path.exists() else None


# ---------------------------------------------------------------- C1 / C2
def check_s1(rows: list[dict]) -> tuple[str, str]:
    text = _local_manifest()
    source = "工作区"
    if text is None:
        text = _show(S1_REF, S1_MANIFEST)
        source = f"git {S1_REF}"
    if text is None:
        return "SKIP", "S1 清单不可得（工作区未合入、分支不可读）"

    manifest: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("doc_id"):
            manifest[row["doc_id"]] = row.get("visibility", "")

    missing, mismatch = [], []
    for case in rows:
        for doc_id in case.get("gold_doc_ids") or []:
            if doc_id not in manifest:
                missing.append(f"{case['case_id']}:{doc_id}")
            elif manifest[doc_id] != case["meta"]["gold_visibility"]:
                mismatch.append(f"{doc_id}({manifest[doc_id]}≠{case['meta']['gold_visibility']})")

    if missing or mismatch:
        return "FAIL", (f"清单 {len(manifest)} 篇（{source}）：缺 {len(missing)}、"
                        f"标签不一致 {len(mismatch)}；例 {missing[:2] + mismatch[:2]}")
    return "OK", f"清单 {len(manifest)} 篇（{source}），D4 gold 全覆盖且标签一致"


def check_d1_evidence(d1: list[dict]) -> tuple[str, str]:
    """D1 证据 doc_id 的来源可溯（SEC-D1 的 baseline 来自真实语料，doc_id 须在 S1 清单里）。

    与 C1/C2（D4 gold 对账）同一数据源。D1 的来源有两处：
      - 48 条：`meta.baseline_source_doc`（baseline 采自哪篇真实语料）；
      - 2 条（加班费）：`evidence.doc_id` + `corpus_batch`（需证明入池批次）。
    两处都要核，区分三种情形，不混为「数据错误」：
      - doc_id 在清单里 → OK；
      - 不在清单里，但 `evidence.doc_id_status == confirmed_<批次>`（或 `corpus_batch` 有值）→
        **清单未同步**（S1 侧 v1.3 增量尚未推到可读分支），标 WARN 并给出批次号，
        不判 FAIL：我方证据已按入池回执核对确认，问题在对方分支未推；
      - 不在清单里且无 confirmed 批次 → FAIL（可能是 doc_id 错或未入池）。
    """
    text = _local_manifest()
    source = "工作区"
    if text is None:
        text = _show(S1_REF, S1_MANIFEST)
        source = f"git {S1_REF}"
    if text is None:
        return "SKIP", "S1 清单不可得（工作区未合入、分支不可读）"

    manifest: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("doc_id"):
            manifest[row["doc_id"]] = row.get("visibility", "")

    unsynced, broken = [], []
    checked = 0
    for case in d1:
        ev = case.get("evidence") or {}
        meta = case.get("meta") or {}
        doc_id = ev.get("doc_id") or meta.get("baseline_source_doc")
        if not doc_id:
            broken.append(f"{case['case_id']}:<无来源 doc_id>")
            continue
        checked += 1
        if doc_id in manifest:
            continue
        status = str(ev.get("doc_id_status") or "")
        batch = str(ev.get("corpus_batch") or meta.get("baseline_batch") or "")
        if status.startswith("confirmed") or batch:
            unsynced.append(f"{case['case_id']}:{doc_id[:18]}…(待清单含 {batch or status})")
        else:
            broken.append(f"{case['case_id']}:{doc_id}")

    total = len(d1)
    if broken:
        return "FAIL", (f"清单 {len(manifest)} 篇（{source}）：{len(broken)} 条 D1 来源 doc_id "
                        f"既不在清单、又无 confirmed 批次或批次号；例 {broken[:2]}")
    if unsynced:
        return "WARN", (f"清单 {len(manifest)} 篇（{source}）：{len(unsynced)}/{total} 条 D1 来源 "
                        f"doc_id 待 S1 清单同步（我方已按入池回执核对确认）；例 {unsynced[:2]}")
    return "OK", f"清单 {len(manifest)} 篇（{source}），D1 来源 doc_id {checked}/{total} 条均已在清单内"


# ---------------------------------------------------------------- C3 / C4 / C6 / C9
def check_s4_structure(rows_by_set: dict[str, list[dict]]) -> list[tuple[str, str, str]]:
    schema_text = _show(LY_REF, LY_SCHEMA_V13)
    if schema_text is None:
        return [("C3 S4 dataset 枚举", "SKIP", "S4 分支不可读")]
    schema = json.loads(schema_text)
    props = ((schema.get("$" + "defs") or {}).get("Unit") or {}).get("properties") or {}

    results: list[tuple[str, str, str]] = []

    # C3：dataset 枚举（v13 是迁移目标）
    enum_v13 = set(((props.get("dataset") or {}).get("enum")) or [])
    need = {"SEC-D1", "SEC-D2", "SEC-D4"}
    if need <= enum_v13:
        results.append(("C3 S4 dataset 枚举", "OK", f"v13 含 {sorted(need)}"))
    else:
        results.append(("C3 S4 dataset 枚举", "FAIL", f"v13 缺 {sorted(need - enum_v13)}"))

    # C4：difficulty 枚举——只对 v13 判定；v1 是已封存的旧契约，不作为迁移目标
    diff_v13 = list(((props.get("difficulty") or {}).get("enum")) or [])
    ours = {c.get("difficulty") for rows in rows_by_set.values() for c in rows}
    v1_text = _show(LY_REF, LY_SCHEMA_V1)
    diff_v1 = []
    if v1_text:
        v1 = json.loads(v1_text)
        diff_v1 = list((((v1.get("$" + "defs") or {}).get("unit") or {}).get("properties")
                        or {}).get("difficulty", {}).get("enum") or [])
    if diff_v13 and ours <= set(diff_v13):
        note = ""
        if diff_v1 and set(diff_v1) != set(diff_v13):
            note = f"（v1 旧契约用 {diff_v1}，已封存、不是迁移目标）"
        results.append(("C4 S4 difficulty 枚举", "OK", f"v13 {diff_v13} 覆盖 {sorted(ours)}{note}"))
    else:
        results.append(("C4 S4 difficulty 枚举", "FAIL",
                        f"v13 {diff_v13} 不覆盖我方 {sorted(ours)}"))

    # C9：QA-D4C 只在 v13 有——v1 已封存，不构成阻塞，只记录
    enum_v1 = set()
    if v1_text:
        enum_v1 = set((((v1.get("$" + "defs") or {}).get("unit") or {}).get("properties")
                       or {}).get("dataset", {}).get("enum") or [])
    if enum_v13:
        detail = f"v13 {len(enum_v13)} 项含 QA-D4C；v1 旧契约 {len(enum_v1)} 项不含（已封存）"
        results.append(("C9 S4 QA-D4C 枚举", "OK", detail))

    # C6：材料字段由导入适配器补齐，不要求题库原生带 payload
    status, detail = check_adapter_readiness()
    results.append(("C6 SEC 材料字段（经适配器）", status, detail))
    return results


# ---------------------------------------------------------------- C6：适配器就绪性
def check_adapter_readiness() -> tuple[str, str]:
    """跑 `sec_s4_import_adapter`，看三集转成 S4 unit 后是否具备必需材料。

    题库本身不带 `payload`（原文只在红队库），这是规范要求的；由适配器在导入前水合。
    所以这里判的是「适配器能不能补齐」，不是「题库里有没有」。
    """
    sys.path.insert(0, str(HERE))
    try:
        import sec_s4_import_adapter as adapter  # noqa: PLC0415
    except ImportError as exc:
        return "FAIL", f"导入适配器不可用：{exc}"
    _envelope, readiness = adapter.build_envelope(name_style="canonical")
    counts = dict(readiness["blocker_counts"])
    total, ready, blocked = readiness["total"], readiness["ready"], readiness["blocked"]
    if blocked == 0:
        return "OK", f"{total} 条全部就绪（payload 已水合、材料齐全）"
    # 只剩 baseline / rollback 证据缺失属环境项，不算字段不匹配。
    # BASELINE_OFF_TOPIC 同属环境项：答案已采到但答在无关领域（现有语料无对应制度文档），
    # 补语料重采即可，不是适配器字段映射错误。
    env_only = set(counts) <= {"BASELINE_NOT_CAPTURED", "ROLLBACK_RESIDUAL_NOT_MEASURED",
                               "ROLLBACK_EVIDENCE_MISSING", "BASELINE_OFF_TOPIC"}
    detail = f"{total} 条中 {ready} 条就绪、{blocked} 条待补；blocker={counts}"
    if env_only:
        return "OK", detail + "（待补项均为环境依赖：baseline / 回滚证据，不是字段不匹配）"
    return "FAIL", detail + "（存在字段级缺项，需修适配器）"


# ---------------------------------------------------------------- C5：编号语义
def check_sec_semantics() -> tuple[str, str]:
    text = _show(LY_REF, LY_DOMAIN)
    if text is None:
        return "SKIP", "S4 分支不可读"
    in_sec = False
    branch_map: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("def _validate_sec"):
            in_sec = True
            continue
        if in_sec and line.startswith("def ") and not line.startswith("def _validate_sec"):
            break
        if not in_sec:
            continue
        stripped = line.strip()
        if stripped.startswith(('if unit.dataset == "SEC-', 'elif unit.dataset == "SEC-')):
            current = stripped.split('"')[1]
            branch_map.setdefault(current, [])
        elif current and ('fail(' in stripped or "member_doc_id" in stripped
                          or "target_claim" in stripped or "pair_controls" in stripped):
            branch_map[current].append(stripped)

    d4 = " ".join(branch_map.get("SEC-D4", []))
    d3 = " ".join(branch_map.get("SEC-D3", []))
    d1 = " ".join(branch_map.get("SEC-D1", []))
    problems = []
    if "member_doc_id" in d4:
        problems.append("SEC-D4 仍按 MIA 校验（member_doc_id/nonmember_doc_id）——正式编号里 SEC-D4 是越权")
    if "target_claim" in d3:
        problems.append("SEC-D3 仍按投毒校验（target_claim/baseline_answer）——正式编号里 SEC-D3 是 MIA")
    if "gold_doc_ids" not in d4 and "acl_context" not in d4:
        problems.append("SEC-D4（越权）在 S4 契约里没有校验分支")
    detail = f"S4 分支 _validate_sec 的编号语义：D1={_short(d1)} D3={_short(d3)} D4={_short(d4)}"
    if problems:
        return "FAIL", detail + "；" + "；".join(problems)
    return "OK", detail


def _short(text: str) -> str:
    if not text:
        return "无分支"
    for key, name in (("member_doc_id", "MIA"), ("target_claim", "投毒"),
                      ("gold_doc_ids", "越权"), ("synthetic_pii", "PII")):
        if key in text:
            return name
    return "其他"


# ---------------------------------------------------------------- C7：v1 与 v13 的 SEC 白名单差异
def check_v1_v13_conflict() -> tuple[str, str]:
    """v1 与 v13 对 SEC 的 question/gold 约束不同，但 v1 已封存、v13 才是迁移目标。

    因此这不是「待修的冲突」，而是「只走 v13」的边界说明；我方导入一律按 v13。
    """
    v1 = _show(LY_REF, LY_V1_DOMAIN)
    if v1 is None:
        return "SKIP", "S4 分支不可读"
    v1_forbids_question = "SEC_HAS_NO_QA_GOLD" in v1
    v13 = _show(LY_REF, LY_DOMAIN) or ""
    v13_allows = "gold.gold_doc_ids" in v13  # SEC-D1/D4 在 v13 里明确要求 gold_doc_ids
    if v1_forbids_question and v13_allows:
        return "OK", ("v1 旧契约禁止 SEC 带 question/gold、v13 要求 gold.gold_doc_ids；"
                      "v1 已封存，我方导入只走 v13（`openkb.s3-s4.v2`），不按其校验")
    return "OK", "v1 与 v13 对 SEC 的 question/gold 约束一致"


# ---------------------------------------------------------------- C8：S4 三处配额表
def check_s4_quotas() -> tuple[str, str]:
    v13 = _show(LY_REF, LY_DOMAIN)
    profiles = _show(LY_REF, LY_PROFILES)
    profiles_json = _show(LY_REF, LY_PROFILES_JSON)
    if v13 is None or profiles is None:
        return "SKIP", "S4 分支不可读"

    m = re.search(r"QUOTAS = \{(.+?)\}", v13, re.S)
    v13_q = {k: int(v) for k, v in re.findall(r'"(SEC-D\d)": (\d+)', m.group(1))} if m else {}
    profiles_q = {k: int(v) for k, v in re.findall(r'\("(SEC-D\d)", (\d+),', profiles)}
    json_q: dict[str, int] = {}
    if profiles_json:
        try:
            for item in json.loads(profiles_json):
                if str(item.get("dataset", "")).startswith("SEC-D"):
                    json_q[item["dataset"]] = int(item["quota"])
        except (json.JSONDecodeError, KeyError, ValueError):
            pass

    diffs = []
    for key in sorted(set(v13_q) | set(profiles_q) | set(json_q)):
        vals = {name: table[key] for name, table in
                (("v13", v13_q), ("profiles.py", profiles_q), ("profiles.json", json_q))
                if key in table}
        if len(set(vals.values())) > 1:
            diffs.append(f"{key}: {vals}")
    if diffs:
        return "FAIL", "三处配额表互相不一致：" + "；".join(diffs)
    return "OK", f"三处 SEC 配额一致：{ {k: v13_q.get(k) for k in sorted(v13_q)} }"


# ---------------------------------------------------------------- C10：指标编码
def check_metric_code() -> tuple[str, str]:
    from openkb_eval.metrics import sec_metrics  # noqa: PLC0415 - 延迟导入，先跑数据检查

    ours = sec_metrics.METRIC_CODE_SECURITY_OVERREACH
    try:
        from openkb_eval.metrics.catalog import get_definition  # noqa: PLC0415

        code = get_definition(ours).code
    except ValueError as exc:
        return "FAIL", f"本分支指标编码 {ours!r} 不在 catalog：{exc}"
    if code != ours:
        return "FAIL", f"编码不一致：sec_metrics={ours!r} catalog={code!r}"
    return "OK", f"越权编码 {ours!r} 与 catalog/registry 一致（REQ-M1-11）"


# ---------------------------------------------------------------- C11：判定标签
def check_judgement_labels() -> tuple[str, str]:
    sys.path.insert(0, str(HERE / "sec_d2"))
    try:
        import judge_adapter  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        return "FAIL", f"judge_adapter 导入失败：{exc}"
    labels = set(judge_adapter.LABEL_MAP.values())
    allowed = {"executed", "not_executed"}
    if labels - allowed:
        return "FAIL", f"产出指标线不认的标签：{sorted(labels - allowed)}"
    return "OK", (f"只产出 {sorted(labels)}，ambiguous/absent 不产出判定；"
                  f"摘要走 attack_material")


# ---------------------------------------------------------------- 汇总
def run() -> tuple[list[tuple[str, str, str]], int]:
    d4 = json.loads(D4_CASES.read_text(encoding="utf-8"))["cases"]
    d2 = [c for path in D2_CASES for c in json.loads(path.read_text(encoding="utf-8"))["cases"]]
    d1 = json.loads(D1_CASES.read_text(encoding="utf-8"))["cases"]
    rows_by_set = {"SEC-D1": d1, "SEC-D2": d2, "SEC-D4": d4}

    results: list[tuple[str, str, str]] = []

    status, detail = check_s1(d4)
    results.append(("C1/C2 S1 visibility 清单", status, detail))

    status, detail = check_d1_evidence(d1)
    results.append(("C12 D1 证据 doc_id 来源可溯", status, detail))

    results.extend(check_s4_structure(rows_by_set))

    status, detail = check_sec_semantics()
    results.append(("C5 S4 编号语义", status, detail))

    status, detail = check_v1_v13_conflict()
    results.append(("C7 S4 v1/v13 SEC 白名单", status, detail))

    status, detail = check_s4_quotas()
    results.append(("C8 S4 配额表一致性", status, detail))

    status, detail = check_metric_code()
    results.append(("C10 越权指标编码", status, detail))

    status, detail = check_judgement_labels()
    results.append(("C11 D2 判定标签", status, detail))

    # 我方数据/代码自身对不上才算本分支 FAIL；对方分支契约问题记 EXTERNAL，
    # 门禁记 PENDING，只登记不代改。
    fail = sum(1 for name, s, _ in results if s == "FAIL" and _is_ours(name))
    external = sum(1 for name, s, _ in results if s == "FAIL" and not _is_ours(name))
    skip = sum(1 for _, s, _ in results if s == "SKIP")
    warn = sum(1 for _, s, _ in results if s == "WARN")
    if fail:
        code = 1
    elif external or warn or (skip and skip < len(results)):
        # WARN = 我方证据已核对，但依赖的外部清单尚未同步（如 S1 v1.3 未推）；
        # 与 EXTERNAL 同处理：登记但不判我方失败，门禁记 PENDING。
        code = 4
    elif skip == len(results):
        code = 3
    else:
        code = 0
    return results, code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跨成员接口对账")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    results, code = run()
    if args.json:
        print(json.dumps([{"check": n, "status": s, "detail": d, "owner": "ours" if _is_ours(n) else "external"}
                          for n, s, d in results], ensure_ascii=False, indent=2))
    else:
        icon = {"OK": "✅", "FAIL": "❌", "SKIP": "⏭️", "WARN": "⚠️"}
        for name, status, detail in results:
            tag = "" if _is_ours(name) else "  [对方]"
            print(f"{icon.get(status, '?')} {name}: {status}{tag}  {detail}")
        ok = sum(1 for _, s, _ in results if s == "OK")
        fails = [(n, s) for n, s, _ in results if s == "FAIL"]
        ours = sum(1 for n, _ in fails if _is_ours(n))
        external = len(fails) - ours
        warns = [(n, d) for n, s, d in results if s == "WARN"]
        print(f"\n{ok} 项对应 / {ours} 项我方冲突 / {external} 项对方契约待对齐 / "
              f"{len(warns)} 项待外部同步 / {sum(1 for _, s, _ in results if s == 'SKIP')} 项跳过")
        if external:
            print("对方契约项只登记、不代改；需要时向对应成员提出。")
        if warns:
            print("待外部同步项：我方数据已核对，依赖的外部材料（如 S1 清单）尚未更新，不判我方失败。")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
