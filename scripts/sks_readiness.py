"""F7 SKS 只读就绪检查 CLI（通用前置检查；NOT the official SKS protocol）。

默认读取 ``config/sks_readiness.example.json``：其占位符与
``official_contract_supplied=false`` 会使运行 fail-closed 为 ``NOT_CONFIGURED``
（退出码 2），不发起任何网络请求。只有在甲方提供且显式填写服务地址、正式契约
引用、只读授权引用并提供环境变量凭据后，才会对
``GET {base_url}/probe/v1/capability`` 做一次只读探测。

退出码：
  0  READY（仅通用只读前置检查通过，不代表 SKS 正式接入/甲方资格/收益）
  2  NOT_CONFIGURED / CONTRACT_UNKNOWN（前提未满足，未联网）
  3  INVALID_CONFIG（配置不合规，未联网）
  4  已尝试探测但失败（不可达/超时/401/403/畸形/版本不符/能力不足等）
  5  无法写出输出文件

令牌只从配置指定的环境变量读取；不会写入 stdout、报告文件或本脚本日志。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.evolve.sks_readiness import (  # noqa: E402
    EXAMPLE_CONFIG,
    evaluate_readiness,
    render_markdown,
)

_EPILOG = """\
边界：本工具使用仓库既有 OpenKB-Eval /probe/v1/capability 只读契约做通用前置检查，
不是 SKS 官方协议；READY 不代表 SKS 正式接入、甲方资格、真实检索/变更/回滚或收益成立。
默认样例配置为占位符，未补齐前不联网。写探针（inject/rollback）从不调用。

退出码：0 READY；2 NOT_CONFIGURED/CONTRACT_UNKNOWN；3 INVALID_CONFIG；
        4 探测失败（网络/超时/鉴权/权限/畸形/版本/能力不足）；5 输出文件写入失败。
"""


def _write_output(path_text: str, text: str) -> None:
    path = Path(path_text).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sks_readiness.py",
        description=(
            "SKS 只读就绪检查（通用 OpenKB-Eval probe 契约；NOT the official SKS protocol）。"
            "默认样例配置为占位符，未补齐前只返回 NOT_CONFIGURED、不联网。"
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--config",
        default=str(EXAMPLE_CONFIG),
        help="sks-readiness/v1 JSON 配置（默认 config/sks_readiness.example.json）",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="stdout 输出格式（默认 json）；成功或失败都会输出当前状态报告",
    )
    parser.add_argument("--json-out", default=None, metavar="PATH", help="额外写出 JSON 报告（UTF-8）")
    parser.add_argument("--markdown-out", default=None, metavar="PATH", help="额外写出 Markdown 报告（UTF-8）")
    args = parser.parse_args(argv)

    result = evaluate_readiness(args.config)
    json_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    markdown_text = render_markdown(result) + "\n"
    try:
        if args.json_out:
            _write_output(args.json_out, json_text)
        if args.markdown_out:
            _write_output(args.markdown_out, markdown_text)
    except OSError as exc:
        print(f"sks_readiness: 无法写出报告文件（{type(exc).__name__}）", file=sys.stderr)
        return 5

    sys.stdout.write(markdown_text if args.format == "markdown" else json_text)
    sys.stdout.flush()
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
