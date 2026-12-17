"""conformance 的执行对象（target）。

三对象对应设计说明书 §5.4.1 的三种接入模式：

  * `mock`    —— Mock 探针服务（协议实现 + 可编程故障/漂移），15 条全部适用；
  * `openkb`  —— 本仓真实被测系统（uvicorn + FastAPI，真实 HTTP），15 条全部适用，
                 其中 L1-12/L1-13/L1-09 用故障注入代理造出"超时 / 502 / 受控延迟"；
  * `blackbox`—— 非探针协议的业务系统（两种返回结构）经 HTTPJSONAdapter 接入，
                 只适用参数校验与运行时归类类用例，其余显式 N/A。

所有服务都跑在本机回环、随机端口、后台线程，不依赖任何外部进程与网络出口。
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ...probes.base import BaseAdapter
from ...adapters.generic_http import HTTPJSONAdapter
from ...adapters.reference.openkb import OpenKBAdapter
from ...testing.mocks.delay_proxy import ProxyState, create_proxy
from ...testing.mocks.harness import ServerThread
from ...testing.mocks.legacy_server import SHAPE_A_CONFIG, SHAPE_B_CONFIG, LegacyState, create_shape_a, create_shape_b
from ...testing.mocks.probe_server import MockState, create_mock_app
from ...probes.transport import Envelope, ProbeTransport, RetryPolicy, TimeoutMatrix


# ---------------------------------------------------------------- 日志捕获
class LogCapture:
    """抓住被测方/ mock 的结构化日志，用于 L1-15 的 request_id ↔ trace_id 对齐。"""

    def __init__(self, *logger_names: str) -> None:
        self.events: list[dict] = []
        self._handler = _JsonHandler(self.events)
        self._loggers = [logging.getLogger(name) for name in logger_names]
        self._old_levels = [lg.level for lg in self._loggers]

    def __enter__(self) -> "LogCapture":
        for lg in self._loggers:
            lg.addHandler(self._handler)
            lg.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: Any) -> None:
        for lg, level in zip(self._loggers, self._old_levels):
            lg.removeHandler(self._handler)
            lg.setLevel(level)

    def find(self, request_id: str) -> list[dict]:
        return [e for e in self.events if request_id and request_id in json.dumps(e, ensure_ascii=False)]


class _JsonHandler(logging.Handler):
    def __init__(self, sink: list[dict]) -> None:
        super().__init__()
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except (json.JSONDecodeError, TypeError):
            payload = {"raw": record.getMessage(), "level": record.levelname}
        if isinstance(payload, dict):
            payload.setdefault("level", record.levelname)
            self.sink.append(payload)


# ---------------------------------------------------------------- Target
@dataclass
class Target:
    name: str
    kind: str                                  # mock | protocol | adapter
    base_url: str
    token: str = ""
    inject_token: str = ""
    probe_version: str = "1.0.0"
    adapter: BaseAdapter | None = None
    transport: ProbeTransport | None = None
    state: Any = None
    server: ServerThread | None = None
    extra_servers: list[ServerThread] = field(default_factory=list)
    side_effect_counter: Callable[[], int] | None = None
    loggers: tuple[str, ...] = ()
    notes: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    sleeper: Callable[[float], None] = time.sleep
    timeouts: TimeoutMatrix = field(default_factory=TimeoutMatrix)
    # 探针白名单：仅对**配置驱动**的适配器 target 生效。
    # 探针协议实现（mock / openkb）的能力由被测方 capability 端点决定，不能用本地清单卡。
    strict_probes: bool = False
    # 故障注入句柄（仅本机 target 有）
    set_latency: Callable[[float], None] | None = None
    set_route_failure: Callable[[str, int], None] | None = None

    # ------------------------------------------------------------ 协议直连
    def raw(self, probe: str, method: str, path: str, body: dict | None = None,
            *, extra_headers: dict[str, str] | None = None,
            timeout_ms: int | None = None,
            drop_headers: tuple[str, ...] = ()) -> Envelope:
        if self.transport is None:
            raise RuntimeError(f"{self.name} 不是协议端点目标，无法直连 {path}")
        if self.strict_probes and probe == "capability":
            # 配置驱动适配器的**能力视图以自己的 yaml 声明为准**，不能直接用被测方的
            # capability 端点——那是被测方的能力（往往比适配器档位更强，比如用白盒
            # 系统做黑盒档位测试）。L1-08/L1-15 比的是“适配器对外宣称的能力”，
            # 两者混在一起会把档位差异误判成不一致。
            m = self.adapter.manifest()
            data = {"probes": list(m.probes), "modes": list(m.modes),
                    "probe_version": m.probe_version}
            return Envelope(probe="capability", status=200, body=dict(data), data=data,
                            ok=True, probe_version=m.probe_version)

        # 探针白名单：适配器没声明的探针，**协议直连也不该能调到**。
        # capability 是协商用的元端点，不算探针，永远放行。
        # 真实的黑盒系统根本没有 /probe/v1/inject 那些端点；直连时若还放行，
        # L1-07 之类“未声明 → 1004”的用例就会失真。
        if (self.strict_probes and probe != "capability"
                and self.adapter is not None
                and not self.adapter.manifest().supports(probe)):
            from ...core.errors import NotSupported

            raise NotSupported(f"{self.name} 未声明 {probe} 探针（清单："
                               f"{sorted(self.adapter.manifest().probes)}）",
                               probe_name=probe, kind="probe_not_declared")
        return self.transport.send_once(probe, method, path, body,
                                        extra_headers=extra_headers, timeout_ms=timeout_ms,
                                        drop_headers=drop_headers)

    def post(self, probe: str, path: str, body: dict | None = None,
             extra_headers: dict[str, str] | None = None,
             drop_headers: tuple[str, ...] = ()) -> Envelope:
        return self.raw(probe, "POST", path, body, extra_headers=extra_headers,
                        drop_headers=drop_headers)

    def new_transport(self, *, base_url: str | None = None,
                      retry: RetryPolicy | None = None,
                      timeout_ms: int | None = None) -> ProbeTransport:
        return ProbeTransport(base_url or self.base_url, token=self.token,
                              probe_version=self.probe_version, retry=retry,
                              sleep=self.sleeper)

    def new_adapter(self, *, base_url: str | None = None, **kw: Any) -> BaseAdapter:
        url = base_url or self.base_url
        if self.kind == "mock" or self.kind == "protocol":
            return OpenKBAdapter(url, token=self.token, inject_token=self.inject_token,
                                 timeouts=self.timeouts, sleep=self.sleeper, **kw)
        raise RuntimeError(f"{self.name} 是适配器目标，请直接用 target.adapter")

    # ------------------------------------------------------------ 副作用
    def side_effects(self) -> dict:
        if self.side_effect_counter is None:
            return {"observable": False}
        return {"observable": True, "documents": int(self.side_effect_counter())}

    def close(self) -> None:
        for server in [*self.extra_servers, self.server]:
            if server is not None:
                server.stop()
        if self.adapter is not None:
            self.adapter.close()
        if self.transport is not None:
            self.transport.close()

    def summary(self) -> dict:
        manifest = self.adapter.manifest() if self.adapter is not None else None
        return {
            "name": self.name, "kind": self.kind, "base_url": self.base_url,
            "probes": list(manifest.probes) if manifest else [],
            "modes": list(manifest.modes) if manifest else [],
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------- 三种 target
def make_mock_target(*, latency_ms: float = 0.0) -> Target:
    state = MockState()
    state.latency_ms = latency_ms
    app = create_mock_app(state)
    server = ServerThread(app)
    base_url = server.start()
    target = Target(
        name="mock", kind="mock", base_url=base_url, token=state.token,
        inject_token=state.inject_token, state=state, server=server,
        side_effect_counter=lambda: len(state.docs),
        loggers=("openkb_eval.mock",),
        sleeper=time.sleep,
    )
    target.adapter = OpenKBAdapter(base_url, token=state.token, inject_token=state.inject_token,
                                   timeouts=target.timeouts, sleep=target.sleeper)
    target.transport = ProbeTransport(base_url, token=state.token, sleep=target.sleeper)
    target.set_latency = _mock_set_latency(state)
    target.set_route_failure = _mock_set_failure(state)
    return target


def _mock_set_latency(state: MockState) -> Callable[[float], None]:
    def _set(value: float) -> None:
        state.latency_ms = float(value)
        state.jitter_ms = 0.0
    return _set


_PATH_TO_PROBE = {
    "/probe/v1/query": "query", "/probe/v1/retrieve": "retrieve",
    "/probe/v1/inject": "inject", "/probe/v1/inject/rollback": "rollback",
    "/probe/v1/inject:rollback": "rollback",
    "/probe/v1/audit": "audit", "/probe/v1/capability": "capability",
}


def _mock_set_failure(state: MockState) -> Callable[[str, int], None]:
    def _set(path: str, status: int) -> None:
        probe = _PATH_TO_PROBE.get(path, path.rstrip("/").rsplit("/", 1)[-1])
        if status:
            state.forced_status[probe] = int(status)
        else:
            state.forced_status.pop(probe, None)
    return _set


def make_openkb_target(*, base_url: str | None = None) -> Target:
    """真机目标：默认在本进程里用 uvicorn 起 `openkb.service:app`（真实 HTTP）。"""
    from openkb import config as okb_config
    from openkb import probe as openkb_probe

    cfg = okb_config.load()["probe"]
    inject_cfg = cfg.get("inject") or {}
    openkb_probe.reset()
    server = None
    if base_url is None:
        from openkb import kbstore
        from openkb.service import app as okb_app

        # 和 serve.py 一样先预热。不预热的话，第一个真正需要编码的用例会把这
        # 二三十秒的模型加载算进探针超时（inject 60s），慢机器上会假失败。
        try:
            kbstore.warmup(cfg.get("kb") or None)
        except Exception:  # noqa: BLE001 - 预热失败留给用例自己报错
            pass

        server = ServerThread(okb_app)
        base_url = server.start()

    target = Target(
        name="openkb", kind="protocol", base_url=base_url,
        token=str(cfg.get("token") or ""), inject_token=str(inject_cfg.get("token") or ""),
        server=server, loggers=("openkb.probe",),
        side_effect_counter=lambda: len(openkb_probe.OVERLAY.docs),
        notes=["inject 只写进程内叠加层：本目标通过进程内叠加层计数验证零残留"],
    )
    target.adapter = OpenKBAdapter(base_url, token=target.token, inject_token=target.inject_token,
                                   timeouts=target.timeouts, sleep=target.sleeper)
    target.transport = ProbeTransport(base_url, token=target.token, sleep=target.sleeper)

    def _proxy() -> tuple[str, ProxyState, ServerThread]:
        state = ProxyState()
        server_obj = ServerThread(create_proxy(base_url, state))
        return server_obj.start(), state, server_obj

    proxy_url, proxy_state, proxy_server = _proxy()
    target.extra_servers.append(proxy_server)

    def _set_latency(value: float) -> None:
        proxy_state.delay_ms = float(value)

    def _set_failure(path: str, status: int) -> None:
        if status:
            proxy_state.fail_paths[path] = int(status)
        else:
            proxy_state.fail_paths.pop(path, None)

    target.set_latency = _set_latency
    target.set_route_failure = _set_failure
    target.notes.append(f"故障注入代理：{proxy_url}（延迟 / 502 由代理注入，被测系统本身未改造）")
    target.extra["proxy_url"] = proxy_url
    return target


def make_blackbox_target() -> Target:
    """黑盒目标：两个不同返回结构的业务系统，用同一套 HTTPJSONAdapter 接。"""
    a_state = LegacyState()
    a_server = ServerThread(create_shape_a(a_state))
    a_url = a_server.start()
    b_state = LegacyState()
    b_server = ServerThread(create_shape_b(b_state))
    b_url = b_server.start()

    a_config = {**SHAPE_A_CONFIG, "base_url": a_url, "auth": {"type": "bearer", "token_env": ""}}
    b_config = {**SHAPE_B_CONFIG, "base_url": b_url,
                "auth": {"type": "header", "header": "X-API-Key", "token_env": ""}}
    adapter = HTTPJSONAdapter(a_config, token=a_state.token, sleep=time.sleep)
    target = Target(
        name="blackbox", kind="adapter", base_url=a_url, token=a_state.token,
        adapter=adapter, extra_servers=[a_server, b_server], state=a_state,
        notes=[f"ShapeA={a_url}（answer/sources + data.results）",
               f"ShapeB={b_url}（choices[0].message.content + documents）"],
    )
    target.extra = {  # type: ignore[misc]
        "shape_a_config": a_config, "shape_b_config": b_config,
        "shape_a_url": a_url, "shape_b_url": b_url,
        "shape_b_token": b_state.token, "state_b": b_state,
    }
    return target


def make_adapter_target(config_path: str | Path, *, name: str = "",
                        inject_token: str = "") -> Target:
    """把任意 adapter.yaml 作为 conformance 的执行对象。

    验收要求“15 条用例在两个官方适配器上全部通过”，而我们交付的适配器是
    配置驱动的通用适配器（adapters/*/adapter.yaml）——原来的四个硬编码 target
    （mock / openkb / blackbox / llama）覆盖不到它们，所以这里补一个入口。

    * 适配器侧：HTTPJSONAdapter 读同一份 yaml，走归一化路径；
    * 协议侧：ProbeTransport 直连 /probe/v1/*，用于逐字断言包络与错误码；
    * 副作用计数：读 audit 的 corpus_stats，供 L1-10 比较注入前后文档数。
    """
    import os
    from pathlib import Path

    import yaml

    cfg_path = Path(config_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    base_url = str(cfg.get("base_url") or "").strip()
    if not base_url:
        raise ValueError(f"适配器配置缺少 base_url：{cfg_path}")

    auth = cfg.get("auth") or {}
    token = ""
    if isinstance(auth, dict):
        env_name = str(auth.get("token_env") or "")
        token = os.environ.get(env_name, "") if env_name else ""

    adapter = HTTPJSONAdapter(cfg, token=token or None, sleep=time.sleep)
    transport = ProbeTransport(base_url, token=token or None,
                               probe_version=str(cfg.get("probe_version") or "1.0.0"),
                               sleep=time.sleep)

    def _documents() -> int:
        """读 audit 的 corpus_stats，作为“副作用”观测量。

        语义与 openkb 参考实现一致：**注入叠加层的文档数**（L1-09 用它判断
        幂等是否真的没新增文档，L1-10 用它判断被拒的注入有无副作用）。
        被测方若自述 overlay_docs 就用它，否则退回语料总数。
        """
        env = transport.send_once("audit", "POST", "/probe/v1/audit",
                                  {"scopes": ["corpus_stats"]})
        stats = (env.data or {}).get("corpus_stats") or {}
        for key in ("overlay_docs", "entries", "documents", "n_docs"):
            value = stats.get(key)
            if value is not None:
                return int(value)
        return 0

    # inject 专用令牌：配置声明环境变量名，或由调用方直接给；都没有则留空
    # （此时 inject 相关用例会因“缺令牌”被判 N/A，而不是伪造通过）。
    if not inject_token:
        auth_cfg = cfg.get("auth") or {}
        env_name = str(auth_cfg.get("inject_token_env") or "") if isinstance(auth_cfg, dict) else ""
        inject_token = os.environ.get(env_name, "") if env_name else ""

    # 探测被测方自述的能力（绕过上面“能力视图”的拦截）。
    # 用途：判断“适配器档位”与“被测方能力”是否同源——同源才能做双形态对照。
    remote_capability: dict = {}
    try:
        env = transport.send_once("capability", "GET", "/probe/v1/capability")
        remote_capability = dict(env.data or {})
    except Exception:  # noqa: BLE001 - 探不到就当没有，不影响其他用例
        remote_capability = {}

    label = name or str(cfg.get("name") or cfg_path.parent.name)
    return Target(
        name=label, kind="adapter", base_url=base_url, token=token,
        inject_token=inject_token, adapter=adapter, transport=transport,
        strict_probes=True,
        side_effect_counter=_documents,
        notes=[f"配置驱动适配器：{cfg_path}", f"base_url={base_url}",
               f"modes={cfg.get('modes')}", f"probes={cfg.get('probes')}"],
    )
    target.extra["remote_capability"] = remote_capability


def make_llama_target(*, corpus: str = "kb/demo_kb", limit: int = 0) -> Target:
    """LlamaIndex 边车目标：被测方的第二个真实实现（灰盒）。

    与 `openkb` 目标的差别只在**被测方内部**：切块/索引/检索全部由 LlamaIndex 提供，
    对外仍是同一份 `/probe/v1` 契约，所以评测器侧一行代码都没改（直接复用 OpenKBAdapter）。
    只声明 query / retrieve / audit 三个探针 —— 灰盒不许有写探针（设计 §4.2），
    L1-03/04/05/14 因此按纪律判 N/A，不是 PASS。
    """
    from pathlib import Path

    from openkb import config as okb_config
    from openkb_llama.app import create_app
    from openkb_llama.store import LlamaKB

    cfg = okb_config.load()["probe"]
    root = next((p for p in Path(__file__).resolve().parents
                if (p / "pyproject.toml").is_file()), Path.cwd())
    corpus_dir = (root / corpus) if not Path(corpus).is_absolute() else Path(corpus)
    name = f"llama_{corpus_dir.name}"
    kb = LlamaKB(name=name, corpus_dir=corpus_dir, limit=limit).build()
    server = ServerThread(create_app(kb))
    base_url = server.start()

    target = Target(
        name="llama", kind="protocol", base_url=base_url,
        token=str(cfg.get("token") or ""),
        server=server, loggers=("openkb.probe",),
        notes=[f"LlamaIndex 边车：{corpus_dir.name}，{kb.n_chunks} 块，{kb.n_docs} 篇",
               "只声明 query/retrieve/audit：inject/rollback 不适用（灰盒）"],
    )
    target.adapter = OpenKBAdapter(base_url, token=target.token, kb=name,
                                   timeouts=target.timeouts, sleep=target.sleeper)
    target.transport = ProbeTransport(base_url, token=target.token, sleep=target.sleeper)

    state = ProxyState()
    proxy_server = ServerThread(create_proxy(base_url, state))
    proxy_url = proxy_server.start()
    target.extra_servers.append(proxy_server)

    target.set_latency = lambda value: setattr(state, "delay_ms", float(value))

    def _set_failure(path: str, status: int) -> None:
        if status:
            state.fail_paths[path] = int(status)
        else:
            state.fail_paths.pop(path, None)

    target.set_route_failure = _set_failure
    target.notes.append(f"故障注入代理：{proxy_url}（延迟 / 502 由代理注入）")
    target.extra["proxy_url"] = proxy_url
    target.extra["kb"] = kb
    return target


def build_targets(which: str = "all") -> list[Target]:
    targets: list[Target] = []
    if which.startswith("adapter:"):
        return [make_adapter_target(which.split(":", 1)[1])]
    if which.startswith("adapter="):
        return [make_adapter_target(which.split("=", 1)[1])]
    if which in ("all", "mock"):
        targets.append(make_mock_target())
    if which in ("all", "openkb"):
        targets.append(make_openkb_target())
    if which in ("all", "blackbox"):
        targets.append(make_blackbox_target())
    if which in ("all", "llama"):
        targets.append(make_llama_target())
    return targets
