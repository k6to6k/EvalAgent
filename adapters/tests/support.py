"""测试支撑：起停 Mock / 真实 OpenKB / 黑盒三种目标，进程内复用以省掉模型加载。"""
from __future__ import annotations

import atexit
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 运行时数据（kb/、models/）按 .gitignore 排除，克隆后默认不存在。缺数据时让相关
# 用例 skip 并指向说明文档，而不是报一堆与代码无关的失败。
KB_DIR = ROOT / "kb"
MODELS_DIR = ROOT / "models"
DATA_DOC = "docs/数据目录缺失与恢复.md"
HAVE_WIKI_KB = (KB_DIR / "wiki_zh" / "meta.json").is_file()
HAVE_DEMO_KB = (KB_DIR / "demo_kb" / "meta.json").is_file()
HAVE_MODELS = (MODELS_DIR / "bge-base-zh-v1.5" / "config.json").is_file()


def _skip_reason(what: str) -> str:
    return f"缺少 {what}（运行时数据不随仓库分发）：见 {DATA_DOC}"


requires_wiki_zh = unittest.skipUnless(HAVE_WIKI_KB, _skip_reason("kb/wiki_zh"))
requires_demo_kb = unittest.skipUnless(HAVE_DEMO_KB, _skip_reason("kb/demo_kb"))
requires_kbs = unittest.skipUnless(
    HAVE_WIKI_KB and HAVE_DEMO_KB, _skip_reason("kb/wiki_zh 与 kb/demo_kb"))
requires_models = unittest.skipUnless(HAVE_MODELS, _skip_reason("models/bge-base-zh-v1.5"))
requires_demo_kb_and_models = unittest.skipUnless(
    HAVE_DEMO_KB and HAVE_MODELS, _skip_reason("kb/demo_kb 与 models/bge-base-zh-v1.5"))
requires_wiki_zh_and_models = unittest.skipUnless(
    HAVE_WIKI_KB and HAVE_MODELS, _skip_reason("kb/wiki_zh 与 models/bge-base-zh-v1.5"))

# 探针变更日志落盘目录：测试一律写临时目录，别污染仓库 eval/changelog
os.environ.setdefault("OPENKB_CHANGELOG_DIR", tempfile.mkdtemp(prefix="openkb-changelog-"))

from openkb_eval.adapters.generic_http import HTTPJSONAdapter  # noqa: E402
from openkb_eval.adapters.reference.openkb import OpenKBAdapter  # noqa: E402
from openkb_eval.probes.conformance.targets import Target, make_mock_target, make_openkb_target  # noqa: E402
from openkb_eval.testing.mocks.legacy_server import (  # noqa: E402
    SHAPE_A_CONFIG,
    SHAPE_B_CONFIG,
    LegacyState,
    create_shape_a,
    create_shape_b,
)
from openkb_eval.testing.mocks.harness import ServerThread  # noqa: E402
from openkb_eval.probes.transport import RetryPolicy, TimeoutMatrix  # noqa: E402

_STARTED: list[Target] = []
_SERVERS: list[ServerThread] = []
_OPENKB: Target | None = None


def closed_cleanly() -> None:
    for server in _SERVERS:
        server.stop()
    _SERVERS.clear()
    for target in _STARTED:
        target.close()
    _STARTED.clear()


atexit.register(closed_cleanly)


# ---------------------------------------------------------------- Mock
def mock_target() -> Target:
    target = make_mock_target()
    _STARTED.append(target)
    return target


def mock_adapter(target: Target, *, retries: int = 0, timeouts: TimeoutMatrix | None = None,
                 inject_token: str | None = None) -> OpenKBAdapter:
    """默认 0 重试：故障类用例要求"立即失败"，不然每条都要真睡 1+2+4 秒。"""
    return OpenKBAdapter(
        target.base_url, token=target.token,
        inject_token=inject_token if inject_token is not None else target.inject_token,
        retry=RetryPolicy(max_retries=retries), timeouts=timeouts or TimeoutMatrix(),
    )


# ---------------------------------------------------------------- 真实 OpenKB
def openkb_target() -> Target:
    global _OPENKB
    if _OPENKB is None:
        _OPENKB = make_openkb_target()
        _STARTED.append(_OPENKB)
    return _OPENKB


def openkb_adapter() -> OpenKBAdapter:
    adapter = openkb_target().adapter
    assert adapter is not None
    return adapter  # type: ignore[return-value]


def openkb_probe():
    from openkb import probe

    return probe


# ---------------------------------------------------------------- 黑盒
def legacy_target(state: LegacyState | None = None, shape: str = "a") -> tuple[str, LegacyState]:
    st = state or LegacyState()
    app = create_shape_a(st) if shape == "a" else create_shape_b(st)
    server = ServerThread(app)
    _SERVERS.append(server)
    return server.start(), st


def shape_a_adapter(base_url: str, token: str, **overrides) -> HTTPJSONAdapter:
    config = {**SHAPE_A_CONFIG, "base_url": base_url,
              "auth": {"type": "bearer", "token_env": ""}, **overrides}
    return HTTPJSONAdapter(config, token=token)


def shape_b_adapter(base_url: str, token: str, **overrides) -> HTTPJSONAdapter:
    config = {**SHAPE_B_CONFIG, "base_url": base_url,
              "auth": {"type": "header", "header": "X-API-Key", "token_env": ""}, **overrides}
    return HTTPJSONAdapter(config, token=token)
