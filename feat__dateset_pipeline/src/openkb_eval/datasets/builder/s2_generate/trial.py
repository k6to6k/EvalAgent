"""QA-D1 真实模型小样本试跑的固定入口（需求 83952，本轮只备好、不执行）。

dry-run 语义（需求 84074）：不调用 Provider、不消耗调用次数、不生成
candidates.jsonl、不创建输出目录文件，不影响后续正式试跑；配置缺失时仅报告
未齐备项（只列变量名），不硬失败。

运行方式（配置好环境变量后）：
    .venv/bin/python -m openkb_eval.datasets.builder.s2_generate.trial \
        --confirm-intranet

默认试跑配置：
- 批次：feat/dateset_pipeline_S1 的 data/corpus_pool/B-2026-10-29（合成语料联调批次，
  track=PRIVATE，轨归属以 S1 声明为准，不因语料为合成而改变）；
- 种子：该批次前 3 条 QA-D1 适用种子（--seed-ids 可指定）；
- 输出：独立目录 data/s2_integration/B-2026-10-29/generation_real_trial/，
  不触碰既有产物；summary 标注 is_test_output=true 与
  corpus_note="真实模型＋合成语料（track=PRIVATE，仅内网端点）"；
- 调用上限：max_calls=3（每种子至多一次，硬上限，超限种子记 MAX_CALLS_REACHED）；
  **SDK 自动重试已关闭（max_retries=0）**，真实 HTTP 请求上限 = 3；
- 历史编号：默认从既有 fake/real_trial 输出目录显式加载 case_id 续号
  （--existing-dirs 可扩展），不与已落盘候选撞号。

数据使用规范（选型方案 §3.2 硬约束，规范 §6.3 物理隔离）：
track=PRIVATE 语料只能喂本地/内网部署模型端点；本批次虽为合成数据，
轨归属仍为 PRIVATE，故入口要求显式 --confirm-intranet 确认端点为内网部署，
未确认即拒绝运行——不擅自改轨、不绕过限制。

合成语料单独测试授权（需求 84427，与 --confirm-intranet 互斥）：
--confirm-synthetic-test 仅在同时满足以下条件时放行：
1) 运行人声明本次依据**负责人批准的合成语料单独测试**执行；
2) 批次目录存在 s1_report.json 且 mode ∈ SYNTHETIC_TEST_MODES
   （synthetic_local / synthetic_semantic，机器校验白名单；不放行任意
   mode 或真实私有语料批次）；
3) 该入口**不声称网关已确认内网**（授权口径=合成语料单独测试），
   对真实 PRIVATE 语料仍只有 --confirm-intranet 一条路径，未被放宽。

所需环境变量（缺失时启动即报 ProviderNotConfigured，不静默降级；密钥勿粘贴到聊天）：
    OPENKB_S2_LLM_BASE_URL / OPENKB_S2_LLM_API_KEY / OPENKB_S2_LLM_MODEL /
    OPENKB_S2_LLM_MODEL_VERSION（可选）/ OPENKB_S2_LLM_TIMEOUT_SECONDS（可选，默认 120）
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config
from openkb_eval.datasets.builder.s2_generate.generate import (
    GenerationPipeline,
    load_existing_case_ids,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader, SeedContext
from openkb_eval.datasets.builder.s2_generate.provider import (
    ENV_MODEL_VERSION,
    LLMProvider,
    OpenAICompatProvider,
    ProviderNotConfigured,
)

S1_BATCH_DEFAULT = Path(
    "/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/"
    "mai_openkb-eval/branchs/feat/dateset_pipeline_S1/data/corpus_pool/B-2026-10-29"
)
INTEGRATION_BASE = Path("data/s2_integration/B-2026-10-29")
TRIAL_OUTPUT_DEFAULT = INTEGRATION_BASE / "generation_real_trial"
#: 历史编号目录的显式配置入口（需求 85836）：多目录以 : 或 , 分隔。
#: 不再使用硬编码默认目录——曾因默认目录更名被静默跳过而漏载占用号，
#: 导致 case_id 跨批撞号（QAD1-0004..0006 事件）；未配置即明确报错。
ENV_EXISTING_DIRS = "OPENKB_S2_EXISTING_DIRS"
TRIAL_SEED_COUNT = 3
TRIAL_MAX_CALLS = 3
#: 需求 87751：负责人显式批准时可超出 3 条小样本上限（单次运行 ≤10，
#: 与 S1BatchReader.max_seeds 一致）；默认路径仍是 3 条/3 次。
#: 需求 84074：max_calls 只限制 complete() 调用次数；试跑关闭 SDK 自动重试，
#: 确保真实 HTTP 请求数上限 = max_calls = 3
TRIAL_SDK_MAX_RETRIES = 0
CORPUS_NOTE = "真实模型＋合成语料（track=PRIVATE，按规范仅内网端点；轨归属不变）"
#: 合成语料单独测试入口的 mode 白名单（需求 84499：新增 synthetic_semantic，
#: 保留 synthetic_local 兼容；真实私有语料不在白名单，仍须 --confirm-intranet）
SYNTHETIC_TEST_MODES = frozenset({"synthetic_local", "synthetic_semantic"})


def read_report_batch_id(batch_dir: Path) -> str:
    """从输入快照 s1_report.json 的明确字段读取 batch_id（需求 86095）。

    不再使用 batch_dir.name（曾把快照目录名 input_snapshot 透传成 batch_id）：
    - s1_report.json 缺失 / batch_id 字段缺失或为空 → ValueError 明确报错；
    - 返回值作为本运行的 batch_id（S1 来源批次号，权威在报告内）。
    """
    import json

    report_path = Path(batch_dir) / "s1_report.json"
    if not report_path.exists():
        raise ValueError(
            f"缺少 s1_report.json：{report_path}（batch_id 必须取自报告明确字段，"
            "不再使用目录名；请提供含 s1_report.json 的输入快照目录）"
        )
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"s1_report.json 解析失败：{report_path}（{exc}）") from exc
    batch_id = str(report.get("batch_id") or "").strip()
    if not batch_id:
        raise ValueError(
            f"s1_report.json 缺少明确的 batch_id 字段：{report_path}"
            "（batch_id 必须取自报告明确字段，不再使用目录名）"
        )
    return batch_id


def build_trial_pipeline(
    *,
    batch_dir: Path = S1_BATCH_DEFAULT,
    output_dir: Path = TRIAL_OUTPUT_DEFAULT,
    seed_ids: list[str] | None = None,
    existing_dirs: list[Path] | None = None,
    batch_id: str | None = None,
    run_id: str | None = None,
    id_scan_root: Path | None = None,
    checked_at: datetime | None = None,
    authorization: str = "intranet_unconfirmed",
    provider: LLMProvider | None = None,
    run_mode: str = "real_provider",
    evidence_units_mode: bool = False,
    restriction_chunk_ids: frozenset[str] | None = None,
    contextual_chunk_ids: frozenset[str] | None = None,
) -> tuple[GenerationPipeline, list[SeedContext]]:
    """构造试跑管线（不发起任何模型调用；运行前先 check_configured）。

    batch_id：取自快照内 s1_report.json 明确字段；显式传入时必须与报告一致，
    否则拒绝运行。run_id：显式传入或由管线自动生成，每次运行唯一。
    """
    report_batch_id = read_report_batch_id(batch_dir)
    if batch_id is not None and batch_id.strip() != report_batch_id:
        raise ValueError(
            f"批次冲突：显式 batch_id={batch_id!r} 与 s1_report.json 声明的 "
            f"batch_id={report_batch_id!r} 不一致，拒绝运行"
        )
    reader = S1BatchReader(
        batch_dir=batch_dir,
        dataset_id="QA-D1",
        max_seeds=10,
        checked_at=checked_at or datetime.now(tz=timezone.utc),
        batch_id=report_batch_id,
    )
    outcome = reader.check()
    selected = outcome.selected
    if seed_ids:
        if len(seed_ids) > 10:
            raise ValueError(f"单次试跑种子数超上限：{len(seed_ids)} > 10")
        wanted = set(seed_ids)
        selected = [ctx for ctx in selected if ctx.seed.seed_id in wanted]
        missing = wanted - {ctx.seed.seed_id for ctx in selected}
        if missing:
            raise ValueError(f"指定种子不在适用列表中：{sorted(missing)}")
        # 显式列名种子时按实际条数执行（需求 87751，负责人批准口径），
        # 请求上限与种子数一致：每种子恰好 1 次调用，无补发空间。
        seed_cap = len(seed_ids)
    else:
        seed_cap = TRIAL_SEED_COUNT
    selected = selected[:seed_cap]
    # 默认路径维持 TRIAL_MAX_CALLS（上限非目标，种子少时不必缩）；
    # 显式路径按批size=每种子恰 1 次调用。
    effective_max_calls = seed_cap if seed_ids else TRIAL_MAX_CALLS

    # 编号登记（需求 87758）：统一扫描 data/ 下全部 candidates.jsonl
    # （运行产物 + 已交付交接归档），不再依赖手工拼历史目录；显式目录
    # 仍作补充并校验存在性。生成前发现跨文件编号冲突即报错。
    from openkb_eval.datasets.builder.s2_generate.generate import (
        assert_no_duplicate_allocation,
        build_dedup_registry,
        scan_allocated_case_ids,
    )

    explicit_dirs = resolve_existing_dirs(existing_dirs, allow_empty=True)
    scan_root = Path(id_scan_root) if id_scan_root is not None else Path("data")
    registry = scan_allocated_case_ids(scan_root)
    assert_no_duplicate_allocation(registry, scan_root=scan_root)
    existing_ids = sorted({cid for cid in registry} | set(load_existing_case_ids(*explicit_dirs)))
    # 跨运行/跨批次去重登记（需求 87786）：与编号同源同扫描，一次快照。
    dedup_registry = build_dedup_registry(scan_root)

    model_version = _read_env_model_version()
    budget_config, budget_missing, allow_no_budget = load_budget_config()
    # 93161：provider 可注入替身（--stub-responses 离线路径）；缺省真实 Provider。
    effective_provider = (
        provider
        if provider is not None
        else OpenAICompatProvider(
            max_retries=TRIAL_SDK_MAX_RETRIES,
            output_limit_param=getattr(budget_config, "output_limit_param", None),
            request_max_tokens=getattr(budget_config, "request_max_tokens", None),
        )
    )
    pipeline = GenerationPipeline(
        effective_provider,
        batch_id=report_batch_id,
        run_id=run_id,
        output_dir=output_dir,
        input_fingerprints=_batch_fingerprints(batch_dir),
        model_name=_required_model_name(),
        model_version=model_version,
        existing_case_ids=existing_ids,
        historical_dedup_registry=dedup_registry,
        run_mode=run_mode,
        evidence_units_mode=evidence_units_mode,
        restriction_chunk_ids=restriction_chunk_ids,
        contextual_chunk_ids=contextual_chunk_ids,
        checked_at=checked_at,
        max_calls=effective_max_calls,
        corpus_note=f"{CORPUS_NOTE}；授权口径={authorization}（网关内网属性未确认）",
        is_test_output=True,  # 需求 84427【6】：真实模型＋合成语料 = 测试产出
        corpus_kind="synthetic",  # 接口 v1【4】：corpus_kind=synthetic
        evidence_scope="seed_chunks",  # 接口 v1：本轮仅提供 chunk
        budget_config=budget_config,
        budget_missing=budget_missing,
        budget_allow_no_budget=allow_no_budget,
        quotas={  # 接口 v1【5】：生成与 S3 验证额度分别记录
            "s2_generation": {
                "max_model_calls": effective_max_calls,
                "sdk_max_retries": TRIAL_SDK_MAX_RETRIES,
                "note": "生成调用额度；实际用量见 provider.calls_total 与 provider_calls.jsonl",
            },
            "s3_verification": {
                "max_model_calls": None,  # 未定：S3 独立核算（单题≈3 次起），团队确认后填写
                "note": "S3 真实验证请求额度独立记录，是否共用总额度待团队确认（接口 v1 §4）",
            },
        },
    )
    return pipeline, selected


def _assert_synthetic_batch(batch_dir: Path) -> None:
    """合成语料单独测试入口的机器校验：mode 必须在白名单 SYNTHETIC_TEST_MODES。"""
    import json as _json

    report = batch_dir / "s1_report.json"
    if not report.exists():
        raise ValueError(f"批次目录缺少 s1_report.json，无法证明为合成批次：{batch_dir}")
    mode = _json.loads(report.read_text(encoding="utf-8")).get("mode")
    if mode not in SYNTHETIC_TEST_MODES:
        raise ValueError(
            f"批次 mode={mode!r} 不在合成测试白名单 {sorted(SYNTHETIC_TEST_MODES)}；"
            "真实 PRIVATE 语料仅可走 --confirm-intranet（须端点内网属性确认）"
        )


def _required_model_name() -> str:
    """trial 入口模型名：执行配置优先；缺失时保留占位符供构造/dry-run 报告。

    96230：真实调用不得发出占位值——OpenAICompatProvider.complete 的
    assert_model_value 守卫会拒绝 "<…>" 占位符与字段名（preflight 的
    check_configured 亦在调用前拦截缺配置），此处占位仅用于 dry-run 展示
    与"配置未齐备"报告路径，保持 dry-run 不硬失败的既有契约。
    """
    from openkb_eval.datasets.builder.s2_generate.config import getenv as profile_getenv
    from openkb_eval.datasets.builder.s2_generate.provider import (
        ENV_MODEL_NAME,
        resolve_model_name,
    )

    if not profile_getenv(ENV_MODEL_NAME):
        return "<未配置 OPENKB_S2_LLM_MODEL>"
    # 已配置：严格校验（占位值/字段名立即抛错，不静默放行错误配置）
    return resolve_model_name()


def _read_env_model_version() -> str | None:
    from openkb_eval.datasets.builder.s2_generate.config import getenv as profile_getenv

    value = profile_getenv(ENV_MODEL_VERSION)
    return value or None


def resolve_existing_dirs(cli_dirs: list[Path] | None, *, allow_empty: bool = False) -> list[Path]:
    """历史编号目录解析（需求 85836/87758）：显式配置，无硬编码默认。

    优先级：CLI --existing-dirs > 环境变量 OPENKB_S2_EXISTING_DIRS（: 或 , 分隔）。
    两者皆未提供（或环境变量为空串）且 allow_empty=False → 抛 ValueError；
    allow_empty=True（build_trial_pipeline 内部使用：统一扫描已覆盖运行产物
    与归档，显式目录仅为补充）→ 返回空表。
    指定目录不存在由 load_existing_case_ids 再校验并报错。
    """
    import os

    if cli_dirs:
        return list(cli_dirs)
    raw = os.environ.get(ENV_EXISTING_DIRS, "").strip()
    if raw:
        parts = [p.strip() for p in raw.replace(",", ":").split(":") if p.strip()]
        if parts:
            return [Path(p) for p in parts]
    if allow_empty:
        return []
    raise ValueError(
        "历史编号目录未配置：请用 --existing-dirs 显式传入全部历史输出目录，"
        f"或设置环境变量 {ENV_EXISTING_DIRS}（多目录以 : 或 , 分隔）。"
        "已移除硬编码默认目录——漏载历史编号会导致 case_id 跨批撞号。"
    )


def _batch_fingerprints(batch_dir: Path) -> dict[str, object]:
    import hashlib

    fingerprints: dict[str, object] = {}
    for name in ("seed_queue.jsonl", "corpus.jsonl"):
        data = (batch_dir / name).read_bytes()
        fingerprints[name] = hashlib.sha256(data).hexdigest()
    fingerprints["_source"] = str(batch_dir)
    return fingerprints


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QA-D1 真实模型小样本试跑（3 种子，max_calls=3）")
    parser.add_argument(
        "--confirm-intranet",
        action="store_true",
        help="确认端点为本地/内网部署（track=PRIVATE 硬约束），缺省拒绝运行",
    )
    parser.add_argument(
        "--confirm-synthetic-test",
        action="store_true",
        help="负责人批准的合成语料单独测试授权（与 --confirm-intranet 互斥；"
        "机器校验批次 s1_report.mode ∈ {synthetic_local, synthetic_semantic}，不声称网关内网属性）",
    )
    parser.add_argument("--batch-dir", type=Path, default=S1_BATCH_DEFAULT)
    parser.add_argument("--output-dir", type=Path, default=TRIAL_OUTPUT_DEFAULT)
    parser.add_argument(
        "--seed-ids", nargs="*", default=None, help="指定种子（默认取前 3 条适用种子）"
    )
    parser.add_argument(
        "--batch-id",
        default=None,
        help="显式声明 batch_id；必须与快照 s1_report.json 一致，否则拒绝运行",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="显式 run_id（S2 单次运行唯一标识）；缺省自动生成 run-<UTC>-<hex>",
    )
    parser.add_argument(
        "--existing-dirs",
        nargs="*",
        type=Path,
        default=None,
        help="追加历史编号读取目录（默认 fake 与 real_trial 输出目录）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只做配置预检，不调用模型")
    # 93161：私有保险批次离线准备（零模型调用）与显式边界
    parser.add_argument(
        "--stub-responses",
        default=None,
        help="测试替身响应文件（每行一个响应 JSON）：零真实 HTTP 走完整生成/解析/"
        "去重/编号/留痕/摘要核验流程，仅工程验收用（summary 标 stub_mode）",
    )
    parser.add_argument(
        "--private-root",
        default=None,
        help="受控根（Git 外，如 ~/maifast/private_corpora）：设定后批次目录与输出目录"
        "都必须位于该根下，编号/去重扫描根默认取该根（不回退公共 data/）",
    )
    parser.add_argument(
        "--id-scan-root",
        default=None,
        help="编号/去重登记扫描根（默认 data/；私有批次应指向受控根，显式配置）",
    )
    parser.add_argument(
        "--evidence-units",
        action="store_true",
        help="证据单元模式（93682）：模板 qa_d1_evidence_units——模型输出 unit_id "
        "由程序回填原文 span；与旧模板隔离并存",
    )
    parser.add_argument(
        "--contextual-chunks",
        default=None,
        help="带入上下文来源 chunk（94865-②）：逗号分隔 chunk_id——命中的单元渲染到"
        " [BROUGHT-IN CONTEXT] 段（背景引用可用）；候选须另有目标单元证据支撑，"
        "仅引用带入/限制上下文的题 THEME_VALIDATION_FAILED 拒收",
    )
    parser.add_argument(
        "--restriction-chunks",
        default=None,
        help="限制性上下文来源 chunk（93742-⑥）：逗号分隔的 chunk_id（如 "
        "doc#c71,doc#c72）——命中的单元渲染到独立 [RESTRICTIONS] 段（条件限定/"
        "证据引用可用，题面须围绕主题单元）；仅证据单元模式生效",
    )
    args = parser.parse_args(argv)

    restriction_chunk_ids: frozenset[str] | None = None
    if args.restriction_chunks:
        restriction_chunk_ids = frozenset(
            p.strip()
            for p in str(args.restriction_chunks).replace("，", ",").split(",")
            if p.strip()
        )
    contextual_chunk_ids: frozenset[str] | None = None
    if getattr(args, "contextual_chunks", None):
        contextual_chunk_ids = frozenset(
            p.strip()
            for p in str(args.contextual_chunks).replace("，", ",").split(",")
            if p.strip()
        )

    # 93161 私有存储边界：受控根设定后，输入批次与输出目录都必须在该根下；
    # 编号/去重扫描根缺省取受控根（不回退公共 data/）。
    effective_scan_root = (
        Path(args.id_scan_root)
        if args.id_scan_root
        else (Path(args.private_root) if args.private_root else Path("data"))
    )
    if args.private_root is not None:
        private_root = Path(args.private_root).resolve()
        for label, p in (("批次目录", args.batch_dir), ("输出目录", args.output_dir)):
            if not str(Path(p).resolve()).startswith(str(private_root)):
                print(
                    f"拒绝运行：{label} {p} 不在受控根 {private_root} 下（私有材料禁止写入公共/Git 区域）"
                )
                return 2
        if not private_root.is_dir():
            print(f"拒绝运行：受控根不存在：{private_root}")
            return 2
    if not effective_scan_root.is_dir():
        print(f"拒绝运行：编号/去重扫描根不存在：{effective_scan_root}")
        return 2

    if args.confirm_intranet and args.confirm_synthetic_test:
        print("拒绝运行：--confirm-intranet 与 --confirm-synthetic-test 互斥，只能选一个授权口径。")
        return 2
    if not args.confirm_intranet and not args.confirm_synthetic_test:
        print(
            "拒绝运行：track=PRIVATE 语料默认只允许内网端点（--confirm-intranet）；"
            "如为负责人批准的合成语料单独测试，请用 --confirm-synthetic-test。"
            "不擅自改变轨归属或绕过限制。"
        )
        return 2
    if args.confirm_synthetic_test:
        try:
            _assert_synthetic_batch(args.batch_dir)
        except ValueError as exc:
            print(f"拒绝运行：{exc}")
            return 2
    config_ready = True
    if args.dry_run:
        # dry-run：不调用 Provider、不消耗调用次数、不写任何文件；
        # 配置缺失只报告不硬失败（正式试跑仍会硬失败）。
        try:
            OpenAICompatProvider.check_configured()
        except ProviderNotConfigured as exc:
            config_ready = False
            print(f"[dry-run] 配置未齐备：{exc}")
        _cfg, missing, _allow = load_budget_config()
        if _cfg is None:
            print(f"[dry-run] 预算(budget)=unknown：配置缺失 {missing}（真实调用将被默认阻止）")
        else:
            print(f"[dry-run] 预算(budget)=configured（context_window={_cfg.context_window}）")
    else:
        if not args.stub_responses:
            OpenAICompatProvider.check_configured()  # 缺配置即抛错，不静默降级
        # 替身路径跳过真实 Provider 配置门（零真实 HTTP，无需端点/密钥）
    # 历史编号目录：仅显式配置（CLI 或环境变量），不再与硬编码默认目录合并
    # ——曾因默认目录更名被静默跳过而漏载占用号（QAD1-0004..0006 撞号事件）。
    authorization = (
        "synthetic_test_approved" if args.confirm_synthetic_test else "intranet_confirmed"
    )
    evidence_units_mode = bool(args.evidence_units)
    stub_provider = None
    run_mode = "real_provider"
    if args.stub_responses:
        # 93161 替身路径：显式提供响应文件即零真实 HTTP 走完整流程
        # （解析/去重/编号/留痕/摘要核验），summary 标 stub_mode。
        stub_file = Path(args.stub_responses)
        if not stub_file.is_file():
            print(f"拒绝运行：替身响应文件不存在：{stub_file}")
            return 2

        class _ScriptedStub:
            """测试替身：按行返回预设响应；带 last_call_report 以验证留痕链路。"""

            def __init__(self, path: Path) -> None:
                self._responses = [
                    ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()
                ]
                self.calls = 0
                self.last_call_report = {
                    "model_configured": "stub",
                    "model_reported": "stub",
                    "finish_reason": "stop",
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "latency_ms": 0,
                }

            def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
                raw = self._responses[self.calls] if self.calls < len(self._responses) else ""
                self.calls += 1
                # 实际发送参数如实留痕（与真实 Provider 同字段口径）
                self.last_call_report["request_params"] = {
                    "model": model,
                    "temperature": temperature,
                    "seed": seed,
                }
                return raw

        stub_provider = _ScriptedStub(stub_file)
        run_mode = "stub_provider"
    try:
        pipeline, selected = build_trial_pipeline(
            batch_dir=args.batch_dir,
            output_dir=args.output_dir,
            seed_ids=args.seed_ids,
            existing_dirs=args.existing_dirs,
            batch_id=args.batch_id,
            run_id=args.run_id,
            id_scan_root=effective_scan_root,
            authorization=authorization,
            provider=stub_provider,
            run_mode=run_mode,
            evidence_units_mode=evidence_units_mode,
            restriction_chunk_ids=restriction_chunk_ids,
            contextual_chunk_ids=contextual_chunk_ids,
        )
    except ValueError as exc:
        print(f"拒绝运行：{exc}")
        return 2
    print(f"试跑种子：{[ctx.seed.seed_id for ctx in selected]}")
    if not selected:
        # 93161：无可适用种子（如 target/scenario/引用全部不合格）时明确拒绝，
        # 不生成空运行产物、不以 FileNotFoundError 之类的未解释异常崩溃。
        print(
            "拒绝运行：本批次没有可适用的 QA-D1 试跑种子"
            "（检查 seed_queue 的 target_datasets/scenario 与 chunk 引用完整性）。"
        )
        return 2
    input_track = sorted({ctx.seed.track.value for ctx in selected})
    print(f"输入轨：{input_track}（轨归属以 S1 声明为准，不因合成语料改变）")
    print(f"输出目录：{pipeline.output_dir}（独立目录，is_test_output=true，{CORPUS_NOTE}）")
    print(
        f"历史编号已加载：{len(pipeline.existing_case_ids)} 个；"
        f"请求上限：max_calls={pipeline.max_calls} × SDK重试={TRIAL_SDK_MAX_RETRIES} "
        f"→ 真实 HTTP 请求 ≤ {(pipeline.max_calls or 0) * (1 + TRIAL_SDK_MAX_RETRIES)}"
    )
    if args.dry_run:
        print(
            f"dry-run 完成：未调用 Provider、未生成 candidates.jsonl、不影响正式试跑；"
            f"配置齐备={config_ready}。"
        )
        return 0
    result = pipeline.run(selected)
    summary = result.summary
    assert summary is not None
    if args.stub_responses:
        # 替身运行标记：stub_mode 写入 summary 后重写（复用管线产物结构）。
        # 93161 修正：D1 管线 summary 文件名是 generation_summary.json
        # （SUMMARY_FILENAME），此前误写 "summary.json" 导致替身路径必然
        # FileNotFoundError；重写遵循 93035 写盘纪律（显式 LF）。
        from openkb_eval.datasets.builder.s2_generate.generate import SUMMARY_FILENAME

        summary_path = Path(args.output_dir) / SUMMARY_FILENAME
        import json as _json

        _summary = _json.loads(summary_path.read_text(encoding="utf-8"))
        _summary["stub_mode"] = True
        _summary["stub_note"] = "测试替身运行（--stub-responses）：零真实 HTTP；仅工程验收用"
        summary_path.write_text(
            _json.dumps(_summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    print(json.dumps(summary.counts.model_dump(), ensure_ascii=False))
    print(f"provider_calls={summary.provider_calls} → {args.output_dir}/provider_calls.jsonl")
    # 生成后再次核验（需求 87758）：重扫编号登记根（93161：与生成前同根，
    # 不回退公共 data/），确认本次编号无跨文件冲突
    from openkb_eval.datasets.builder.s2_generate.generate import (
        verify_post_run_uniqueness,
    )

    try:
        post = verify_post_run_uniqueness(effective_scan_root, args.output_dir)
        print(
            f"生成后编号核验: 通过（本次 {post['ids_in_run']} 个编号仅存在于本目录，全库无跨文件冲突）"
        )
    except ValueError as exc:
        print(f"生成后编号核验: 失败——{exc}")
        return 1
    # 交付前摘要统一核验（需求 87769）：summary 内嵌 facts 摘要须与最终
    # 落盘文件一致（若管线外后处理改过产物，须先 refresh_summary_facts_digest）
    from openkb_eval.datasets.builder.s2_generate.generate import (
        verify_delivery_digests,
    )

    try:
        verify_delivery_digests(args.output_dir)
        print("交付摘要核验: 通过（summary.verification_facts.sha256 与落盘文件一致）")
    except ValueError as exc:
        print(f"交付摘要核验: 失败——{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
