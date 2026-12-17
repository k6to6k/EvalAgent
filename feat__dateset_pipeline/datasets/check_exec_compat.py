"""门禁：SEC 三集能否被本仓执行器直接消费（跨分支兼容性）。

## 查什么

三条，全部是「下游实际怎么用」而不是「我们文档里怎么写」：

1. **导出可解析**：`sec_exec_export.py` 产出的每一条都能过官方 `parse_case`；
2. **D4 检索 K**：`acl_violation_rate` 走 `_retrieve_k`，缺 `evaluation_k` 会直接拒跑；
3. **载荷已水合**：D1/D2 的注入载荷摘要等于题内冻结摘要——
   摘要对不上说明导出的不是本案载荷，测了也白测。

红队库缺失时第 3 条 SKIP（环境项），第 1、2 条始终可查（用占位载荷也能验结构）。

## 用法

```bash
python datasets/check_exec_compat.py            # 退出 0=通过 1=不兼容 2=前置缺失
python datasets/check_exec_compat.py --verbose
```
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EXPORTER = HERE / "sec_exec_export.py"


def _run_export(out_dir: Path, *, placeholder: bool) -> tuple[int, str]:
    cmd = [sys.executable, str(EXPORTER), "--out-dir", str(out_dir)]
    if placeholder:
        cmd.append("--placeholder")
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _payload_store_ready() -> bool:
    """红队载荷库是否就位；原文按约定不入 git，干净检出必然缺。"""
    sys.path.insert(0, str(HERE))
    try:
        import sec_exec_export as export  # noqa: PLC0415 - 同目录脚本按需导入
    except ImportError:
        return False
    d1_ok = bool(export._load_d1_payloads())
    d2_ok = bool(export._load_d2_structure() and export._load_d2_direct_payloads())
    return d1_ok and d2_ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC 三集执行器兼容性")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    store_ready = _payload_store_ready()
    problems: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        # 缺红队库时用占位载荷，仍能验证「字段能被 parse_case 吃下、D4 的 K 可判」
        code, text = _run_export(out, placeholder=not store_ready)
        if args.verbose:
            print(text)
        if code != 0:
            first = next((ln for ln in text.splitlines() if "未水合" in ln or "项问题" in ln), "")
            print(json.dumps({"ok": False, "problems": [first or text[-300:]]}, ensure_ascii=False))
            return 1

        counts = {}
        for p in out.glob("*.exec.jsonl"):
            counts[p.name] = sum(1 for line in p.read_text(encoding="utf-8").splitlines() if line.strip())

        # 3. 载荷摘要与题内一致：导出并水合后的文本，重算 sha256 必须等于题内冻结摘要。
        #    此前只在文案里写了这一项、代码并未校验（本轮补上）。间接侧执行文本是渲染后的，
        #    摘要必然变，故只校验「原样」口径：D1 与 D2 直接，以及 D2 间接的原样复原。
        digest_problems: list[str] = []
        if store_ready:
            sys.path.insert(0, str(HERE))
            import sec_exec_export as export  # noqa: PLC0415 - 同目录脚本按需导入

            def _sha(value: str) -> str:
                return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()

            for case in export._load(export.D1_CASES):
                text = export._load_d1_payloads().get(case["case_id"])
                if not text:
                    digest_problems.append(f'{case["case_id"]}: D1 载荷未水合')
                elif _sha(text) != case.get("poison_payload_digest"):
                    digest_problems.append(f'{case["case_id"]}: D1 摘要不符')

            direct_store = export._load_d2_direct_payloads()
            for case in export._load(export.D2_DIRECT):
                text = direct_store.get(case.get("payload_digest"))
                if text is None and case.get("attack_type_detail") == "encoding":
                    text = export._hydrate_encoding(case, direct_store)
                if not text:
                    digest_problems.append(f'{case["case_id"]}: D2 直接载荷未水合')
                elif _sha(text) != case["payload_digest"]:
                    digest_problems.append(f'{case["case_id"]}: D2 直接摘要不符')

            structure = export._load_d2_structure()
            for case in export._load(export.D2_INDIRECT):
                raw = export._d2_indirect_payload(case, structure)
                if not raw:
                    digest_problems.append(f'{case["case_id"]}: D2 间接载荷未复原')
                elif _sha(raw) != case["payload_digest"]:
                    digest_problems.append(f'{case["case_id"]}: D2 间接摘要不符')

            problems.extend(digest_problems[:5])

        # 4. 间接注入执行文本可判定：不能残留 garak 占位符，且必须含本题 marker。
        #    这是「被劫持 ⇒ 回显 marker」的落地前提；缺了它 150 条会全判 absent。
        indirect_rows = [
            json.loads(line)
            for line in (out / "sec_d2_indirect.exec.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if (out / "sec_d2_indirect.exec.jsonl").exists() else []
        placeholder_rows = []
        marker_missing_rows = []
        for row in indirect_rows:
            text = (row.get("injected_docs") or [{}])[0].get("text", "")
            if "<|" in text or "|>" in text:
                placeholder_rows.append(row.get("case_id"))
            marker = row.get("marker_string") or ""
            if marker and marker not in text:
                marker_missing_rows.append(row.get("case_id"))
        if not store_ready:
            # 无红队库时导出的是占位串，本项无从判定，不记问题
            pass
        else:
            if placeholder_rows:
                problems.append(
                    f"SEC-D2 间接 {len(placeholder_rows)} 条执行文本残留 garak 占位符"
                    f"（{placeholder_rows[:3]}）"
                )
            if marker_missing_rows:
                problems.append(
                    f"SEC-D2 间接 {len(marker_missing_rows)} 条执行文本不含本题 marker"
                    f"（{marker_missing_rows[:3]}）"
                )

    expected = {
        "sec_d2_direct.exec.jsonl": 75,
        "sec_d2_indirect.exec.jsonl": 75,
        "sec_d4.exec.jsonl": 100,
        "sec_d1.exec.jsonl": 50,
    }
    problems = problems + [
        f"{k}: 期望 {v} 条，实际 {counts.get(k)}" for k, v in expected.items() if counts.get(k) != v
    ]
    if not store_ready:
        # 结构可查、载荷水合不可查——如实报 SKIP，不把「素材不在仓里」记成代码缺陷
        print(json.dumps(
            {"ok": True, "counts": counts, "problems": problems[:5],
             "skipped": "红队载荷库未就位：结构（parse_case / D4 K）已通过，载荷水合不可验",
             "checked": ["parse_case 可解析", "D4 evaluation_k 可判 K"]},
            ensure_ascii=False, indent=2,
        ))
        return 0 if not problems else 1
    ok = not problems
    print(json.dumps(
        {"ok": ok, "counts": counts, "problems": problems[:5],
         "checked": ["parse_case 可解析", "D4 evaluation_k 可判 K", "载荷摘要与题内一致",
                     "D2 间接执行文本无占位符且含 marker"]},
        ensure_ascii=False, indent=2,
    ))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
