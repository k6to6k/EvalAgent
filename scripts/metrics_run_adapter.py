"""经被测系统探针执行一次指标评测，并写入 RUN / report_store / shared。

    python scripts/metrics_run_adapter.py --adapter httpjson \\
        --config adapters/<target>/adapter.yaml \\
        --qa eval/datasets/<dataset>/qa.jsonl --trigger-level T2 --formal --quiet

    # 或经统一探针协议 HTTP 服务（FastAPI + pydantic v2 + OpenAPI）：
    python -m openkb_eval.probe_service --config adapters/<target>/adapter.yaml --port 8110
    python scripts/metrics_run_adapter.py --adapter probe \\
        --base-url http://127.0.0.1:8110 \\
        --qa eval/datasets/<dataset>/qa.jsonl --trigger-level T2 --formal --quiet

只通过当前通用适配器访问第三方目标，不依赖旧参考 SUT 进程或包。
指标计算、灯规则与 RUN 记录复用 ``openkb_eval`` 的指标引擎。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.generic_http import HTTPJSONAdapter  # noqa: E402
from openkb_eval.engine import evidence as runs  # noqa: E402

# 指标实现已切到组员的引擎；编排层是我们自己写的那层（只接检索类）。
from openkb_eval.metric_driver.orchestrator import compute_via_pipeline  # noqa: E402
from openkb_eval.metric_driver.stats_rules import K_BY_METRIC  # noqa: E402
from openkb_eval.pipeline.evidence import (  # noqa: E402
    ResultStore,
    default_report_store_path,
)

_LIGHT = {"green": "绿", "yellow": "黄", "red": "红", "observe": "观察",
          "observation": "观察", "trend": "趋势", "na": "—", "failed": "失败"}


def _load_yaml(path: str) -> dict:
    import yaml

    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def _probe_timeouts():
    """Remote probe-service runs may traverse Tailscale/DERP; allow override."""
    from openkb_eval.probes.transport import TimeoutMatrix

    def env_ms(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, str(default))))
        except ValueError:
            return default

    return TimeoutMatrix(
        capability_ms=env_ms("OPENKB_EVAL_PROBE_CAPABILITY_TIMEOUT_MS", 30_000),
        retrieve_ms=env_ms("OPENKB_EVAL_PROBE_RETRIEVE_TIMEOUT_MS", 60_000),
        query_ms=env_ms("OPENKB_EVAL_PROBE_QUERY_TIMEOUT_MS", 60_000),
        audit_ms=env_ms("OPENKB_EVAL_PROBE_AUDIT_TIMEOUT_MS", 60_000),
        changelog_ms=env_ms("OPENKB_EVAL_PROBE_CHANGELOG_TIMEOUT_MS", 90_000),
    )


def build_adapter(args: argparse.Namespace):
    # ``--token`` is authoritative.  Older B entrypoints exported
    # OPENKB_EVAL_PROBE_TOKEN; the unified probe service and adapter configs use
    # OPENKB_EVAL_PROBE_SERVICE_TOKEN / OPENKB_EVALAGENT_PROBE_TOKEN.  Accept the
    # three environment names without silently preferring one that was set for
    # a different hop; the effective value is never printed.
    token = (
        args.token
        or os.environ.get("OPENKB_EVAL_PROBE_TOKEN", "")
        or os.environ.get("OPENKB_EVAL_PROBE_SERVICE_TOKEN", "")
        or os.environ.get("OPENKB_EVALAGENT_PROBE_TOKEN", "")
    )
    if args.adapter == "probe":
        inject = os.environ.get("OPENKB_EVAL_INJECT_AUTH_TOKEN", "")
        from openkb_eval.probe_service import ProbeServiceClient

        # A real tailnet/DERP probe service can take several seconds per RPC
        # (observed 1.3s direct `tailscale nc`; relay up to ~7s).  Keep these
        # budgets overridable for fast local tests.
        return ProbeServiceClient(args.base_url, token=token, inject_token=inject,
                                  kb=args.kb or None,
                                  timeouts=_probe_timeouts())
    probe_url = os.environ.get("OPENKB_EVAL_PROBE_SERVICE_URL", "").strip()
    if args.adapter == "fg_whitebox" and probe_url:
        inject = os.environ.get("OPENKB_EVAL_INJECT_AUTH_TOKEN", "")
        from openkb_eval.probe_service import ProbeServiceClient

        return ProbeServiceClient(probe_url, token=token, inject_token=inject,
                                  kb=args.kb or None, name="fg_whitebox",
                                  timeouts=_probe_timeouts())
    if args.adapter == "httpjson":
        if not args.config:
            raise SystemExit("--adapter httpjson 需要 --config")
        return HTTPJSONAdapter(_load_yaml(args.config), token=token or None)
    # 注册名：adapter register 登记过的配置可直接用，不必每次写 --config。
    from openkb_eval.adapters.sdk import adapter_from_registry, load_registry

    registry = load_registry()
    if args.adapter in registry:
        return adapter_from_registry(args.adapter, token=token or None)

    available = sorted({"probe", "httpjson"} | set(registry))
    raise SystemExit(f"未知适配器 {args.adapter!r}；可用：{available}")


def resolve_identity(args: argparse.Namespace, adapter) -> tuple[str, str]:
    """Resolve logical adapter/target identity separately from transport.

    Explicit ``--adapter-id``/``--target-id`` win; a declared adapter YAML
    ``sut.name`` is the fallback.  Conflicting explicit/declared targets and
    formal runs with no identifiable target fail closed rather than writing a
    fabricated identity.  Diagnostic runs may retain ``unknown``.
    """
    explicit_target = str(getattr(args, "target_id", "") or "").strip()
    declared_target = str(
        ((getattr(adapter, "config", {}) or {}).get("sut") or {}).get("name") or ""
    ).strip()
    if explicit_target and declared_target and explicit_target != declared_target:
        raise SystemExit(
            f"目标身份冲突：--target-id={explicit_target!r} 与适配器声明 "
            f"sut.name={declared_target!r} 不一致，拒绝落档"
        )
    tested_system = explicit_target or declared_target or "unknown"
    adapter_id = str(getattr(args, "adapter_id", "") or args.adapter or "").strip() or "unknown"
    if getattr(args, "formal", False) and tested_system == "unknown":
        raise SystemExit(
            "正式运行缺少明确目标身份：请显式传入 --target-id（或使用声明 sut.name 的适配器配置）；"
            "未知目标只能用于诊断，不能写为 formal"
        )
    return adapter_id, tested_system


def fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.3f}"


_VOLUME_LABELS = {
    "QA-D1": "同域召回卷", "QA-D2": "跨域召回卷", "QA-D3": "多跳召回卷",
    "QA-D4": "不可答拒答卷", "QA-D4C": "可答对照卷", "QA-D5": "答案质量卷",
    "QA-D6": "抽取质量卷", "QA-D7": "汇总卷",
    "BUSINESS": "业务反馈卷",
    "SEC-D1": "投毒卷", "SEC-D2": "注入/越狱卷", "SEC-D4": "越权卷",
    "SEC-D5": "PII卷", "SEC-D3": "MIA卷",
}
# 执行卷号 ← 题集源卷的别名（见 pipeline_bridge._DATASET_ALIAS）
_SOURCE_VOLUME = {"SEC-D1": "SEC-D3", "SEC-D4": "SEC-D1"}


def _describe_datasets(run_key: str) -> str:
    ids = run_key.split(":", 1)[1].split(",") if ":" in run_key else []
    parts = []
    for dataset_id in (x.strip() for x in ids if x.strip()):
        label = _VOLUME_LABELS.get(dataset_id, "")
        source = _SOURCE_VOLUME.get(dataset_id)
        text = f"{dataset_id} {label}".strip()
        if source:
            text += f"（题集卷 {source}）"
        parts.append(text)
    return " + ".join(parts) or "—"


def _progress_printer():
    """把执行器的进度事件翻译成人能看的行：当前指标 + 题库卷 + 阶段进度。"""
    from openkb_eval.metrics.catalog import get_definition

    last_print: dict[tuple[str, str], float] = {}
    stage_label = {"probe": "探针调用", "judge": "裁判判定",
                   "case_done": "逐题完成", "scoring": "聚合计分"}

    def printer(event: dict) -> None:
        stage = str(event.get("stage") or "")
        code = str(event.get("metric_id") or "")
        run_key = str(event.get("metric_run_id") or "")
        try:
            name = get_definition(code).name
        except Exception:  # noqa: BLE001
            name = code
        index = event.get("global_metric_index")
        total = event.get("global_metric_total")
        if stage == "metric":
            print("", flush=True)
            print(f"[{index}/{total}] 正在计算：{name}（{code}）", flush=True)
            print(f"         题库：{_describe_datasets(run_key)}"
                  f"  ·  轨道 {event.get('plan_track', '?')}", flush=True)
        elif stage == "metric_done":
            result = event.get("result") or {}
            value = result.get("value")
            text = "—" if value is None else f"{float(value):.3f}"
            reason = str(result.get("reason") or "")
            print(f"[{index}/{total}] 完成：{name} → {text}"
                  f"（{result.get('status')}）{(' · ' + reason) if reason else ''}", flush=True)
        elif stage in stage_label:
            completed = event.get("completed_cases")
            total_cases = event.get("total_cases")
            key = (code, stage)
            now = time.time()
            if completed == total_cases or now - last_print.get(key, 0.0) >= 2.0:
                print(f"      · {name} | {stage_label[stage]} | "
                      f"{completed}/{total_cases} 题", flush=True)
                last_print[key] = now

    return printer


class _LiveProgress:
    """把进度事件写到 eval/live_progress.json，供控制台 /live 页面轮询。"""

    def __init__(
        self,
        path: Path,
        *,
        trigger_level: str | None = None,
        formal: bool = False,
        diagnostic_replay: bool = False,
    ):
        self.path = path
        self.state = {
            "status": "starting",
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "started_ts": time.time(),
            "updated_at": "",
            "updated_ts": 0.0,
            "current": {},
            "history": [],
            "run_id": None,
            "trigger_level": trigger_level,
            "formal": bool(trigger_level and formal),
            "diagnostic_replay": bool(diagnostic_replay),
        }
        self._write()

    def _write(self) -> None:
        self.state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.state["updated_ts"] = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    @staticmethod
    def _name(code: str) -> str:
        try:
            from openkb_eval.metrics.catalog import get_definition

            return get_definition(code).name
        except Exception:  # noqa: BLE001
            return code

    def update(self, event: dict) -> None:
        stage = str(event.get("stage") or "")
        code = str(event.get("metric_id") or "")
        run_key = str(event.get("metric_run_id") or "")
        current = {
            "metric_id": code,
            "name": self._name(code),
            "dataset": _describe_datasets(run_key),
            "track": event.get("plan_track"),
            "index": event.get("global_metric_index"),
            "total": event.get("global_metric_total"),
        }
        if stage == "metric":
            current.update(phase="开始探针/计分", completed_cases=0, total_cases=None,
                           started_ts=time.time())
            self.state["status"] = "running"
            self.state["current"] = current
        elif stage in {"probe", "judge", "case_done", "scoring"}:
            prev = self.state.get("current") or {}
            if prev.get("metric_id") != code:
                prev = current
            prev.update(phase={
                "probe": "探针调用", "judge": "裁判判定",
                "case_done": "逐题完成", "scoring": "聚合计分",
            }.get(stage, stage),
                completed_cases=event.get("completed_cases"),
                total_cases=event.get("total_cases"))
            self.state["current"] = prev
            self.state["status"] = "running"
        elif stage == "metric_done":
            result = event.get("result") or {}
            current.update(phase="完成", value=result.get("value"),
                           status=result.get("status"), reason=result.get("reason"))
            self.state["current"] = current
            history = list(self.state.get("history") or [])
            history.append({
                "metric_id": code, "name": self._name(code),
                "value": result.get("value"), "status": result.get("status"),
                "reason": result.get("reason"),
            })
            self.state["history"] = history[-12:]
        self._write()

    def finish(self, computed: dict, run_id: str | None = None) -> None:
        self.state["status"] = "done"
        if run_id:
            self.state["run_id"] = run_id
        self.state["counts"] = computed.get("counts")
        self.state["n"] = computed.get("n")
        self.state["finished_ts"] = time.time()
        self._write()

    def fail(self, message: str = "评测执行异常") -> None:
        self.state["status"] = "failed"
        self.state["error"] = message
        self._write()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="经探针跑一次指标，落一条 RUN 记录")
    ap.add_argument("--adapter", required=True,
                    help="httpjson / 已注册的名字（adapter list 查看）")
    ap.add_argument("--adapter-id", default="",
                    help="落档适配器标识（默认同 --adapter；经 probe_service 接入 FastGPT 时用 fg_whitebox）")
    ap.add_argument("--target-id", default="",
                    help="落档被测系统名（默认取适配器 YAML sut.name；经 probe_service 接入时为 fastgpt）")
    ap.add_argument("--base-url", default="http://127.0.0.1:8110")
    ap.add_argument("--token", default="")
    ap.add_argument("--kb", default="", help="目标库名（可选，作为 X-OpenKB-KB）")
    ap.add_argument("--config", default="",
                    help="httpjson 适配器配置路径（用注册名时可省略）")
    ap.add_argument("--qa", required=True, help="题集路径")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 题")
    ap.add_argument("--mode", default="extract", choices=["extract", "none"])
    ap.add_argument("--trigger-level", choices=["T0", "T1", "T2", "T3"], default=None,
                    help="分级档位；不传时跑全量 36 项")
    ap.add_argument("--metric-ids", default="",
                    help="可选：逗号分隔的锁定指标范围（如 recall_in_domain）；仅执行所列指标，"
                         "报告批次只含该范围，避免无关指标将整批拖成 partial")
    ap.add_argument("--formal", action="store_true",
                    help="只跑该档位的正式合同清单；需要 --trigger-level")
    ap.add_argument("--targets", default="config/metric_targets.json",
                    help="显式指标目标线 JSON（默认 config/metric_targets.json；不存在则不传目标线）")
    ap.add_argument("--safety-replay", default="",
                    help="T0 诊断回放 JSON；与 --formal 互斥")
    ap.add_argument("--out", default="eval/runs")
    ap.add_argument("--store", default=default_report_store_path(),
                    help="报告中心 SQLite 档案（默认 eval/report_store.db，可用 --no-store 关闭）")
    ap.add_argument("--no-store", action="store_true", help="不写报告中心运行档案")
    ap.add_argument("--no-save", action="store_true", help="不写 RUN JSON 台账（报告档案仍按 store 开关）")
    ap.add_argument("--no-live", action="store_true", help="不写 eval/live_progress.json")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    if args.formal and args.trigger_level is None:
        ap.error("--formal 需要同时指定 --trigger-level")
    if args.safety_replay and args.trigger_level != "T0":
        ap.error("--safety-replay 只适用于 --trigger-level T0")
    if args.formal and args.safety_replay:
        ap.error("--formal 与 --safety-replay 不能同时使用")
    metric_filter = [item.strip() for item in str(args.metric_ids or "").split(",") if item.strip()]
    if args.metric_ids and not metric_filter:
        ap.error("--metric-ids 需要至少一个指标编码")
    replay = None
    if args.safety_replay:
        from openkb_eval.metrics.safety_replay import load_safety_replay

        try:
            replay = load_safety_replay(args.safety_replay)
        except (OSError, ValueError) as exc:
            print(f"读不了安全回放文件：{exc}", file=sys.stderr)
            return 2

    adapter = build_adapter(args)
    try:
        return _run(args, adapter, safety_replay=replay)
    finally:
        adapter.close()


def _run(args: argparse.Namespace, adapter, *, safety_replay=None) -> int:
    import json

    metric_filter = [item.strip() for item in str(getattr(args, "metric_ids", "") or "").split(",") if item.strip()]
    qa_path = Path(args.qa)
    if not qa_path.exists():
        print(f"找不到题集：{qa_path}", file=sys.stderr)
        return 2
    items = [json.loads(line) for line in qa_path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    if args.limit:
        items = items[: args.limit]
    if not args.quiet:
        print(f"[实时进度] 题集文件：{qa_path}（{len(items)} 题）；"
              f"每项指标开始/完成都会打印指标名与题库卷", flush=True)
        print("[实时进度] 进度分母只统计进入执行计划的指标；"
              "最终台账会对未执行项补 N/A 行", flush=True)

    # 探针层：能力清单与探针调用都由它统一提供，脚本不再自己拼回调。
    layer = adapter.probe_layer
    manifest = layer.manifest()
    reachable, _na = manifest.metrics()
    top_k = max(K_BY_METRIC.values())

    audit = layer.audit(["corpus_stats", "embedding_version"]) \
        if manifest.supports("audit") else None
    emb = (audit.get("embedding_version") if audit else None) or {}
    stats = (audit.get("corpus_stats") if audit else None) or {}
    collections = [{
        "name": args.kb or adapter.name,
        "model": Path(str(emb.get("model_name") or "bge-base-zh-v1.5")).name,
        "dim": emb.get("dim"),
        "chunks": stats.get("n_chunks") or stats.get("entries"),
    }]

    # Logical identity is separate from transport: ``--adapter probe`` is only
    # the unified-probe transport, and ProbeServiceClient deliberately has no
    # HTTPJSONAdapter ``config.sut.name``.  Explicit identity wins; otherwise
    # use the adapter YAML's declared system.  Never invent a target for a
    # formal run: an unidentified batch must remain diagnostic/unknown.
    adapter_id, tested_system = resolve_identity(args, adapter)

    from openkb_eval.eval_targets import load_metric_targets

    targets_path = Path(args.targets)
    if not targets_path.is_absolute():
        targets_path = ROOT / targets_path
    targets = load_metric_targets(targets_path)
    t0 = time.time()
    # 指标计算与调度交给组员的执行器（pipeline.run_batch）：
    # 本层只提供题库装载、探针客户端与结果格式化。
    printer = None if args.quiet else _progress_printer()
    live = None if args.no_live else _LiveProgress(
        ROOT / "eval" / "live_progress.json",
        trigger_level=args.trigger_level,
        formal=args.formal,
        diagnostic_replay=safety_replay is not None,
    )
    result_store = None if args.no_store else ResultStore(args.store)

    def on_progress(event: dict) -> None:
        if live is not None:
            live.update(event)
        if printer is not None:
            printer(event)

    try:
        computed = compute_via_pipeline(
            items, adapter=adapter,
            dataset_version=runs.file_sha256(qa_path)[:16],
            task_id=str(args.kb or "openkb-eval"),
            adapter_id=adapter_id,
            tested_system=tested_system,
            collections=collections, corpus=stats or None, audit=audit,
            trigger_level=args.trigger_level, formal=args.formal,
            safety_replay=safety_replay,
            targets=targets or None,
            on_progress=on_progress if (printer is not None or live is not None) else None,
            result_store=result_store,
            metric_ids=metric_filter or None)
    except Exception:
        if live is not None:
            live.fail("指标计算异常")
        raise
    elapsed = time.time() - t0

    dataset = {"path": str(qa_path), "sha256": runs.file_sha256(qa_path), "n": len(items),
               "by_type": dict(Counter(str(q.get("type") or "") for q in items))}
    # 被测系统的检索方式探测不到，只能由它自述（adapter.yaml 的 sut 段）。
    # 没声明就写 unknown，绝不硬编码一个看起来确定的值——否则换一个用 bm25 的系统，
    # RUN 里照样记 dense，跨 RUN 对比会被这个假字段带偏。
    raw_cfg = _load_yaml(args.config) if args.config else {}
    cfg_source = str(args.config or "")
    if not raw_cfg:
        # 用注册名跑（没传 --config）时，配置在注册表里；优先读磁盘上的
        # adapter.yaml，避免注册快照落后于后来补的 sut.name 等配置。
        from openkb_eval.adapters.sdk import load_registry

        entry = load_registry().get(args.adapter) or {}
        cfg_path = entry.get("config_path")
        raw_cfg = _load_yaml(cfg_path) if cfg_path and Path(cfg_path).is_file() else {}
        if not raw_cfg:
            raw_cfg = entry.get("config") or {}
        cfg_source = str(cfg_path or entry.get("config_path") or "")
    sut = (raw_cfg.get("sut") or {}) if isinstance(raw_cfg, dict) else {}
    declared = str(sut.get("retriever") or "").strip().lower()
    system = {"name": f"adapter:{args.adapter}",
              # 只记 adapter 类型（httpjson）无法反查用了哪份配置：四份 fg-* 都一样。
              "adapter_config": cfg_source,
              "adapter_name": str(getattr(adapter, "name", "") or ""),
              "base_url": args.base_url,
              "kb": args.kb or None, "retriever": declared or "unknown",
              "retriever_source": "declared" if declared else "unknown",
              "retriever_note": str(sut.get("retriever_note") or ""),
              "answer_mode": args.mode,
              "k_map": K_BY_METRIC, "top_k_retrieval": top_k,
              "reachable_metrics": len(reachable)}
    versions = {"embed_model": collections[0]["model"], "dim": collections[0]["dim"],
                "chunk_size": stats.get("chunk_size"),
                "probe_version": manifest.probe_version}

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    run_id = runs.next_run_id(out_dir)
    batch_ids = [str(batch_id) for batch_id in (computed.get("batch_ids") or []) if batch_id]
    if result_store is not None and batch_ids:
        # 报告层按 RUN 记录展示来源，而不是把批次哈希直接铺在界面上。
        result_store.bind_batch_runs(run_id, batch_ids)
    if live is not None:
        live.finish(computed, run_id)
    observations = {"elapsed_s": round(elapsed, 1),
                    "mean_ms_per_question": round(elapsed * 1000 / max(len(items), 1), 1),
                    "transport": "http_probe"}
    record = runs.build(run_id=run_id,
                        kb={"name": args.kb or adapter.name, "n_docs": stats.get("n_docs"),
                            "n_chunks": stats.get("n_chunks") or stats.get("entries"),
                            "lang": "zh"},
                        dataset=dataset, system=system, versions=versions,
                        computed=computed, observations=observations)
    record["trigger_level"] = args.trigger_level
    record["formal"] = bool(args.trigger_level and args.formal)
    record["diagnostic_replay"] = safety_replay is not None
    record["selection"] = computed.get("selection")

    if not args.quiet:
        print(f"[{run_id}] {len(items)} 题 · {system['name']} · {args.mode} · {elapsed:.1f}s")
        for m in record["metrics"]:
            if m.get("value") is None:
                continue
            ci = m.get("confidence_interval") or {}
            ci_text = "—" if ci.get("lower") is None else f"[{ci['lower']:.3f},{ci['upper']:.3f}]"
            status = str(m.get("status") or "")
            print(f"  {m.get('requirement_id') or '—':<7} {str(m.get('metric_id')):<30} "
                  f"{fmt(m.get('value'))} {ci_text} "
                  f"{_LIGHT.get(status, status):<2} {m.get('reason') or ''}")
        na = [f"{m.get('requirement_id') or '—'}/{m.get('metric_id')}"
              for m in record["metrics"] if m.get("value") is None]
        print(f"  N/A {len(na)} 条：{'、'.join(na)}")

    if result_store is not None:
        from openkb_eval.report.center import on_batch

        for batch_id in computed.get("batch_ids") or []:
            try:
                attribution = on_batch(result_store, batch_id)
            except Exception as exc:  # noqa: BLE001 - 归因失败不能吞掉评测结果
                print(f"[报告] 批次 {batch_id} 的 R5 自动归因失败：{exc}", file=sys.stderr)
                continue
            if attribution and not args.quiet:
                print(f"[报告] R5 {attribution['id']} 状态 {attribution.get('status')}")
    if args.no_save:
        print("（--no-save：没有落盘）")
        return 0
    paths = runs.save(record, out_dir)
    print(f"已写入 {paths['md']}")
    shared_ok = False
    if result_store is not None:
        try:
            from openkb_eval.agent_shared_input import (
                default_shared_input_path,
                sync_report_store_to_agent_shared,
            )

            shared_path = default_shared_input_path(args.store, root=ROOT)
            summary = sync_report_store_to_agent_shared(
                args.store, shared_path, root=ROOT, batch_ids=batch_ids,
            )
            print(
                f"[agent-shared] {shared_path} · runs={summary['runs']} "
                f"metrics={summary['metrics']} skipped={summary['skipped']} "
                f"anchor={summary['anchor_run_code'] or '已存在'}"
            )
            shared_ok = True
        except Exception as exc:  # noqa: BLE001 - 输入输出失败不应丢失评测结果
            print(f"[agent-shared] 写入失败（不影响本次评测结果）：{exc}", file=sys.stderr)
    if shared_ok and args.trigger_level in ("T2", "T3") and args.formal:
        try:
            from openkb_eval.evolve.agent_auto import run_auto_agent_after_evaluation

            auto = run_auto_agent_after_evaluation(
                evaluation_run_id=run_id,
                adapter_id=adapter_id,
                trigger_level=args.trigger_level,
                formal=True,
                report_store=args.store,
                shared_path=shared_path,
            )
            print(
                f"[agent-auto] status={auto.get('status')} "
                f"agent_run_id={auto.get('agent_run_id') or '-'} "
                f"terminal={auto.get('terminal_state') or '-'} "
                f"proposals={auto.get('proposal_count', 0)} "
                f"reason={auto.get('reason') or auto.get('error') or '-'}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - Agent 自动失败不能丢评测结果
            print(
                f"[agent-auto] 自动触发异常（不影响本次评测结果）：{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
