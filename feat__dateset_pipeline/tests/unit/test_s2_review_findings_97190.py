"""97190：技术审查发现修复回归——①协议统一 ②证据身份贯穿 ③grade 留待审 ④重试口径。

- ①prompt 输出协议（0.2.2 两处内联"必须是原文连续子串"）与 backfill"允许正确
  概括"冲突——0.2.3 起统一为唯一常量 ANSWER_POINT_PROTOCOL（允许正确概括、
  须受引用证据支持、span 程序回填）；回归覆盖概括与逐字两类要点。
- ②EvidenceDraft/AnswerPointDraft 丢失 unit_id + theme_hits 按 text 字典反查
  （同文异角色覆盖）——证据身份以稳定 unit_id 贯穿解析/回填/目标检查；同文本
  不同 chunk/角色正反例验证。
- ③单元级 grade 保守记 2（3 级"直接含答案"不可确定性映射、不采模型自评），
  PENDING_ITEMS 登记留待审；历史候选不批量改分。
- ④授权执行路径已强制 SDK 重试 0：trial 常量断言 + run_batch 路径由
  test_s2_model_binding_96230.py 离线捕获覆盖（不重复开发 HTTP 计数框架）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    ANSWER_POINT_PROTOCOL,
    EVIDENCE_UNIT_TEMPLATE_VERSION,
    backfill_from_units,
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.generate import (  # noqa: E402
    PENDING_ITEMS,
    _parse_units_output,
    _render_units_prompt,
    render_units_prompt_with_map,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    _make_context,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.parsing import ParsedGeneration  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.trial import TRIAL_SDK_MAX_RETRIES  # noqa: E402

_SHARE_TEXT = "免现金住院服务 不限次数使用 申请须提前五个工作日提交 服务覆盖三十一省"


def _rewrite_chunk_text(row: dict, text: str) -> None:
    """替换 chunk 文本并同步重算指纹与 token 坐标（邻接校验需要一致）。"""
    import hashlib

    toks = text.split()
    start = int(row.get("token_start") or 0)
    row["text"] = text
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    row["text_sha256"] = sha
    row["content_sha256"] = sha
    row["token_start"] = start
    row["token_end"] = start + len(toks)
    row["token_len"] = len(toks)


def _dual_chunk_batch(tmp_path: Path) -> tuple[Path, str, str]:
    """双 chunk 同文本批次：返回 (batch, c1, c2)——为 SEED-000001 增补一个文本
    逐字一致的同 doc chunk（同 seed 作用域内的同文异单元，复现审查发现场景）。"""
    batch = _make_private_batch(tmp_path / "pc", batch_id="B-2026-11-25")
    corpus = batch / "corpus.jsonl"
    rows = [
        json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    c1 = "ins-prodA-terms-v1#c1"
    src = next(r for r in rows if r["chunk_id"] == c1)
    c2 = "ins-prodA-terms-v1#c2"
    _rewrite_chunk_text(src, _SHARE_TEXT)
    dup = dict(src)
    dup["chunk_id"] = c2
    dup["token_start"] = int(src["token_end"])  # 与 c1 无缝相邻（无重叠）
    dup["token_end"] = int(src["token_end"]) + len(_SHARE_TEXT.split())
    dup["token_len"] = len(_SHARE_TEXT.split())
    rows.append(dup)
    corpus.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )
    sq = batch / "seed_queue.jsonl"
    seeds = [
        json.loads(line) for line in sq.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    for s in seeds:
        if s["seed_id"] == "SEED-000001":
            s["chunk_ids"] = [c1, c2]
    sq.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in seeds) + "\n", encoding="utf-8"
    )
    return batch, c1, c2


def _spec(batch: Path, run_id: str, keep: list[str], ctx: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T-97190",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        contextual_chunks=ctx,
        est_input_tokens=15,
        knowledge_point="免现金住院服务的使用规则",
        angle="单一服务要点",
        target_unit_ids=[],
    )


def _unit_ids_by_chunk(batch: Path, keep: list[str], ctx: list[str]) -> dict[str, list[str]]:
    idx = build_evidence_unit_index(_make_context(_spec(batch, "run-idx", keep, ctx)))
    by_chunk: dict[str, list[str]] = {}
    for i in idx.values():
        for u in i.units:
            by_chunk.setdefault(u.chunk_id, []).append(u.unit_id)
    return by_chunk


# ---------------------------------------------------------------------------
# ①：协议统一 + 0.2.3 + backfill 概括/逐字双通过
# ---------------------------------------------------------------------------


def test_answer_point_protocol_unified_and_version_bumped(tmp_path) -> None:
    """两处渲染入口共用唯一协议常量；旧子串措辞移除；模板版本升 0.2.3。"""
    assert EVIDENCE_UNIT_TEMPLATE_VERSION == "0.2.6"
    assert "连续子串" not in ANSWER_POINT_PROTOCOL
    assert "允许正确概括" in ANSWER_POINT_PROTOCOL
    assert "span 由程序" in ANSWER_POINT_PROTOCOL
    batch, c1, c2 = _dual_chunk_batch(tmp_path)
    pctx = _make_context(_spec(batch, "run-proto", [c1, c2], []))
    idx = build_evidence_unit_index(pctx)
    # 97660：_render_units_prompt 第二形参是 restriction_chunk_ids——旧写法把索引
    # 误传进去曾被静默忽略；可见性预检启用后不再放行，改回无配置调用。
    p1, _ = _render_units_prompt(pctx)
    p2 = render_units_prompt_with_map(pctx, idx)
    for p in (p1, p2):
        assert "必须是所引单元原文的连续子串" not in p
        assert ANSWER_POINT_PROTOCOL in p, "两处渲染必须引用同一协议常量"
        assert "answer_points(1-4 条" in p
        assert "直接保留一条完整原句" in p
        assert "不单列无主体的通用期限" in p


def test_backfill_accepts_summary_and_verbatim_points(tmp_path) -> None:
    """回填对"正确概括"与"逐字子串"两类要点同等通过；span 一律程序回填。"""
    batch, c1, c2 = _dual_chunk_batch(tmp_path)
    idx = build_evidence_unit_index(_make_context(_spec(batch, "run-bf", [c1, c2], [])))
    uid = next(iter(idx[next(iter(idx))].units)).unit_id
    payload = {
        "status": "generated",
        "question": "免现金住院服务的申请有什么要求？",
        "evidence_unit_ids": [uid],
        "answer_points": [
            {"point": "申请须提前五个工作日提交（概括表述）", "unit_id": uid},
            {"point": "申请须提前五个工作日提交", "unit_id": uid},
        ],
    }
    filled = backfill_from_units(payload, idx)
    pts = filled["answer_points"]
    assert [p["point"] for p in pts] == [
        "申请须提前五个工作日提交（概括表述）",
        "申请须提前五个工作日提交",
    ], "概括与逐字要点均按原样保留，子串关系不参与任何判定"
    # span 一律程序按 unit_id 回填（同一 uid → 同一原文切片，且确属该 chunk 原文）
    assert len({p["span"] for p in pts}) == 1 and pts[0]["span"] in _SHARE_TEXT


# ---------------------------------------------------------------------------
# ②：证据身份贯穿（unit_id 保留 + 同文异角色不覆盖）
# ---------------------------------------------------------------------------


def test_drafts_keep_unit_id_and_identity_survives_parse(tmp_path) -> None:
    """EvidenceDraft/AnswerPointDraft 保留 unit_id——同文两单元身份在解析后仍可区分。"""
    batch, c1, c2 = _dual_chunk_batch(tmp_path)
    by_chunk = _unit_ids_by_chunk(batch, [c1, c2], [c2])
    theme_uid, ctx_uid = by_chunk[c1][0], by_chunk[c2][0]
    assert theme_uid != ctx_uid, "同文本不同 chunk 必须是两个不同证据身份"
    idx = build_evidence_unit_index(_make_context(_spec(batch, "run-draft", [c1, c2], [c2])))
    raw = json.dumps(
        {
            "status": "generated",
            "question": "免现金住院服务的使用有什么要求？",
            "evidence_unit_ids": [theme_uid],
            "answer_points": [
                {"point": "申请须提前五个工作日提交（概括表述）", "unit_id": theme_uid},
                {"point": "服务覆盖三十一省", "unit_id": theme_uid},
            ],
        },
        ensure_ascii=False,
    )
    outcome = _parse_units_output(raw, idx, seed_id="SEED-000001")
    assert isinstance(outcome, ParsedGeneration), getattr(outcome, "message", None)
    ev = outcome.evidence or []
    assert ev and ev[0].unit_id == theme_uid, "证据草案必须保留稳定 unit_id"
    assert all(p.unit_id == theme_uid for p in (outcome.answer_points or []))


def test_theme_check_by_identity_not_text(tmp_path, monkeypatch) -> None:
    """同文异角色正反例：unit_id 直查——keep 单元命中（正例 accepted），
    contextual 单元另起题目被拒（反例 THEME_VALIDATION_FAILED）。
    修复前 unit_by_text 按 text 建字典互相覆盖，两个用例不可能同时正确。"""
    batch, c1, c2 = _dual_chunk_batch(tmp_path)
    by_chunk = _unit_ids_by_chunk(batch, [c1, c2], [c2])
    theme_uid, ctx_uid = by_chunk[c1][0], by_chunk[c2][0]
    assert theme_uid != ctx_uid

    def _resp(uid: str) -> str:
        return json.dumps(
            {
                "status": "generated",
                "question": "免现金住院服务的使用有什么要求？",
                "paraphrases": [
                    "免现金住院服务使用规则的问法变体一",
                    "免现金住院服务使用规则的问法变体二",
                ],
                "difficulty": "easy",
                "evidence_unit_ids": [uid],
                "answer_points": [
                    {"point": "申请须提前五个工作日提交（概括表述）", "unit_id": uid},
                    {"point": "服务覆盖三十一省", "unit_id": uid},
                ],
            },
            ensure_ascii=False,
        )

    class _Replay:
        def __init__(self, raw: str) -> None:
            self.raw = raw

        def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
            return self.raw

    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "stub-model-97190")
    out_ok = tmp_path / "out-ok"
    with _trial_env():
        led = run_batch(
            [_spec(batch, "run-idcheck-ok", [c1, c2], [c2])],
            output_root=out_ok,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Replay(_resp(theme_uid)),
            pre_call_cap=99_999,
            est_verify=False,
        )
    entry_ok = led["tasks"]["T-97190"]
    assert entry_ok["status"] == "DONE" and entry_ok["accepted"] == 1, entry_ok
    assert not entry_ok["failures_by_code"].get("THEME_VALIDATION_FAILED")

    out_bad = tmp_path / "out-bad"
    with _trial_env():
        led_bad = run_batch(
            [_spec(batch, "run-idcheck-bad", [c1, c2], [c2])],
            output_root=out_bad,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Replay(_resp(ctx_uid)),
            pre_call_cap=99_999,
            est_verify=False,
        )
    entry_bad = led_bad["tasks"]["T-97190"]
    assert entry_bad["accepted"] == 0, entry_bad
    assert entry_bad["failures_by_code"].get("THEME_VALIDATION_FAILED") == 1, entry_bad


# ---------------------------------------------------------------------------
# ③：grade 保守 2 + 留待审登记
# ---------------------------------------------------------------------------


def test_unit_grade_conservative_and_pending_registered(tmp_path) -> None:
    """单元级 grade=2 是生成草稿占位/保守标注（97195）；summary 显式登记
    relevance_grade_review=pending；PENDING_ITEMS 留待审口径；历史候选不批量改分。"""
    assert any("relevance_grades" in item and "留待人工/S3 审核" in item for item in PENDING_ITEMS)
    # 自动产物绑定：真实编排 run 落盘的 summary 必须携带显式 pending 状态
    from test_s2_insurance_d1_private_e2e_93161 import _trial_env

    batch, c1, _ = _dual_chunk_batch(tmp_path)
    spec = _spec(batch, "run-gradereview", [c1], [])
    with _trial_env():
        run_batch(
            [spec],
            output_root=tmp_path / "out-gr",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_NoopProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    summary = json.loads(
        (tmp_path / "out-gr" / "run-gradereview" / "generation_summary.json").read_text(
            encoding="utf-8"
        )
    )
    assert summary["relevance_grade_review"] == "pending", summary.get("relevance_grade_review")
    assert any("relevance_grades" in item for item in summary["pending_items"])


class _NoopProvider:
    """离线替身：返回 cannot_generate（结构拒绝路径即可产出 summary）。"""

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        return json.dumps(
            {"status": "cannot_generate", "reason": "offline-grade-review-check"},
            ensure_ascii=False,
        )


# ---------------------------------------------------------------------------
# ④：授权执行路径 SDK 重试 = 0（常量证据；run_batch 行为由 96230 离线捕获覆盖）
# ---------------------------------------------------------------------------


def test_retry_zero_on_authorized_paths() -> None:
    from openkb_eval.datasets.builder.s2_generate.provider import (
        MAX_RETRIES,
        OpenAICompatProvider,
    )

    assert TRIAL_SDK_MAX_RETRIES == 0, "trial 入口必须强制关闭 SDK 自动重试"
    assert OpenAICompatProvider(max_retries=0).max_retries == 0
    assert MAX_RETRIES == 1, "直接构造默认值保留（口径已在注释修正：编排/trial 路径不受默认值影响）"
