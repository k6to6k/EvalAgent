"""AR-12、EC-02 及协议 §6.1：以真实运行记录而非文件数量统计用例。"""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src/openkb_eval"


PUBLIC_PATHS = ("probes/", "cli/", "metrics/", "core/registry", "adapters/sdk")


def public_docs(root=SRC):
    """按可导入函数、公共类的方法及属性计数，不把函数内部的闭包当作接口。"""
    total, missing = 0, []
    for file in sorted(root.rglob("*.py")):
        rel = file.relative_to(root).as_posix()
        if not rel.startswith(PUBLIC_PATHS):
            continue
        tree = ast.parse(file.read_text(encoding="utf-8-sig"))
        for member in tree.body:
            if isinstance(member, ast.ClassDef) and member.name.startswith("_"):
                continue
            entries = member.body if isinstance(member, ast.ClassDef) else [member]
            for node in entries:
                if not isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) or node.name.startswith("_"):
                    continue
                total += 1
                doc = ast.get_docstring(node) or ""
                absent = [
                    key
                    for key in ("Args", "Returns", "Raises", "Example")
                    if not re.search(
                        rf"(?m)^[ \t]*{key}:[ \t]*(?:\n[ \t]+)?(?!Args:|Returns:|Raises:|Example:)\S",
                        doc,
                    )
                ]
                if absent:
                    missing.append(f"{rel}:{node.lineno}:{node.name} ({','.join(absent)})")
    return dict(
        total=total, missing=missing, percent=100 * (total - len(missing)) / total if total else 0
    )


def annotations():
    counts = {"public": 0, "internal": 0}
    gaps = {k: [] for k in counts}
    for file in SRC.rglob("*.py"):
        rel = file.relative_to(SRC).as_posix()
        tree = ast.parse(file.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            group = (
                "public"
                if rel.startswith(PUBLIC_PATHS) and not node.name.startswith("_")
                else "internal"
            )
            counts[group] += 1
            args = node.args
            params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            if node.returns is None or any(
                a and a.arg not in ("self", "cls") and a.annotation is None for a in params
            ):
                gaps[group].append(f"{rel}:{node.lineno}:{node.name}")
    return {
        g: dict(total=n, missing=gaps[g], percent=100 * (n - len(gaps[g])) / n if n else 0)
        for g, n in counts.items()
    }


def check_suite(xml):
    seen = []
    for case in ElementTree.parse(xml).iter("testcase"):
        hit = re.fullmatch(r"test_l1_(\d\d)_.+", case.get("name", ""))
        if not hit or any(case.find(tag) is not None for tag in ("skipped", "failure", "error")):
            raise ValueError("存在跳过、失败或未知用例")
        seen.append(int(hit[1]))
    if sorted(seen) != list(range(1, 16)):
        raise ValueError("必须逐项通过 L1-01 至 L1-15，不能缺项或重复")
    return sorted(seen)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="本地 HTTP 合成适配器")
    args = parser.parse_args()
    folder = ROOT / "runs/quality12"
    folder.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if args.http:
        env["OPENKB_EVAL_L1_FIXTURE"] = "http_l1:fixture"
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "tools"), env.get("PYTHONPATH", "")])
    provider = env.get("OPENKB_EVAL_L1_FIXTURE", "reference")
    mode = (
        "http"
        if provider == "http_l1:fixture"
        else "reference"
        if provider == "reference"
        else "external"
    )
    xml = folder / (mode + ".xml")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-o",
            "junit_family=legacy",
            "-q",
            "tests/conformance/l1",
            "--junitxml",
            str(xml),
        ],
        cwd=ROOT,
        env=env,
        check=True,
    )
    directories = {
        k: (ROOT / k if k in ("benchmarks", "docs") else SRC / k).is_dir()
        for k in (
            "core",
            "probes",
            "adapters",
            "benchmarks",
            "security",
            "evolve",
            "report",
            "docs",
        )
    }
    stats = annotations()
    docs = public_docs()
    report = dict(
        directories=directories,
        annotations=stats,
        public_docstrings=docs,
        provider=provider,
        passed=check_suite(xml),
    )
    output = json.dumps(report, indent=2, ensure_ascii=False)
    (folder / (mode + ".json")).write_text(output, encoding="utf8")
    print(output)
    return int(
        not all(directories.values())
        or docs["percent"] < 95
        or stats["public"]["percent"] < 100
        or stats["internal"]["percent"] < 90
    )


if __name__ == "__main__":
    sys.exit(main())
