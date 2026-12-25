"""子命令共用：适配器构造、通用参数、默认值。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from ..adapters.generic_http import HTTPJSONAdapter
from ..adapters.reference.openkb import OpenKBAdapter
from ..adapters.sdk import builtin_names

DEFAULT_BASE_URL = "http://127.0.0.1:8100"
DEFAULT_RESULT_DIR = Path("eval") / "conformance"


def build_adapter(args: argparse.Namespace) -> Any:
    if args.adapter == "openkb":
        token = args.token or os.environ.get("OPENKB_EVAL_PROBE_TOKEN", "")
        inject = args.inject_token or os.environ.get("OPENKB_EVAL_INJECT_AUTH_TOKEN", "")
        return OpenKBAdapter(args.base_url, token=token, inject_token=inject,
                             kb=args.kb or None, probe_version=args.probe_version)
    if args.adapter == "httpjson":
        if not args.config:
            raise SystemExit("--adapter httpjson 需要 --config <adapter.yaml|json>")
        return HTTPJSONAdapter(load_config(Path(args.config)), token=args.token or None,
                               inject_token=args.inject_token or None)
    # 注册表里的名字：adapter register 登记过的配置，可直接按名字用，不必每次写 --config。
    # 放在最后：内置的两个优先，避免同名覆盖引起困惑。
    from ..adapters.sdk import adapter_from_registry, load_registry

    registry = load_registry()
    if args.adapter in registry:
        return adapter_from_registry(args.adapter, token=args.token or None)

    available = sorted(set(builtin_names()) | set(registry))
    raise SystemExit(f"未知适配器 {args.adapter!r}；可用：{available}"
                     f"（注册：openkb-eval adapter register --config <adapter.yaml>）")


def load_config(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise SystemExit(f"适配器配置必须是对象：{path}")
    return data


def add_adapter_args(parser: argparse.ArgumentParser) -> None:
    # 不写死 choices：除内置的 openkb / httpjson，还允许 adapter register 登记过的名字。
    # 校验放到 build_adapter，报错时才能同时列出“内置 + 已注册”两组可选值。
    parser.add_argument("--adapter", default="openkb",
                        help="适配器：openkb / httpjson，或已注册的名字（adapter list 查看）")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--config", default="", help="httpjson 适配器配置路径")
    parser.add_argument("--token", default="", help="访问令牌（优先取环境变量）")
    parser.add_argument("--inject-token", default="", help="inject 专用令牌")
    parser.add_argument("--probe-version", default="1.0.0")
    parser.add_argument("--kb", default="", help="目标知识库名（X-OpenKB-KB，默认走服务端配置）")
