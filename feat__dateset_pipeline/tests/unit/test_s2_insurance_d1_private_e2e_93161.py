"""保险 D1 小批·私有受控流离线回归（需求 93161）：零模型调用；合成夹具（无真实保险正文）。

覆盖：
① D1 入口组件盘点结论（本测试即证据）：配置与预算、失败编号登记（QAD1 连续无撞号）、
   跨批精确去重、完整响应及 finish_reason 留痕、batch_id/run_id、最终落盘字节摘要、
   交付前检查（verify_delivery_digests + verify_post_run_uniqueness）——统一入口
   trial.main(--stub-responses --private-root) 全链路；
② 合成夹具多产品/多版本/相似条款：上下文不混批（候选 gold 只含本产品文档）、
   原文不丢失（gold spans 逐字命中 corpus）、来源可追溯（trace.chunk_ids/doc_ids/
   batch_id/run_id + provenance_snapshot）；
③ 私有存储边界：输入/输出/编号去重登记均在受控根；批次或输出在受控根外拒绝；
   扫描根缺省取受控根不回退公共 data/；仓库本测试文件不含任何真实保险正文。
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main

REPO = Path(__file__).resolve().parents[2]
BATCH_ID = "B-INS-2026-11-18"
#: 替身路径的预算环境（非密钥，仅数值配置；profile 模式须关闭以走扁平变量）
BUDGET_ENV = {
    "OPENKB_S2_LLM_MODEL": "stub-model",
    "OPENKB_S2_LLM_CONTEXT_WINDOW": "8192",
    "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "2048",
    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "2048",
    "OPENKB_S2_LLM_CHARS_PER_TOKEN": "1.0",
    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.1",
    "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
}
CLEAN_ENV = ("OPENKB_S2_LLM_PROFILE", "OPENKB_S2_LLM_ALLOW_NO_BUDGET")


@contextmanager
def _trial_env():
    """注入替身运行所需非密钥环境变量，退出时恢复。"""
    old = {k: os.environ.get(k) for k in list(BUDGET_ENV) + list(CLEAN_ENV)}
    os.environ.update(BUDGET_ENV)
    for k in CLEAN_ENV:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _chunk(doc_id: str, suffix: str, text: str, *, ts=0, te=6, quality=0.9) -> dict:
    return {
        "chunk_id": f"{doc_id}#{suffix}",
        "doc_id": doc_id,
        "domain": "insurance",
        "track": "PRIVATE",
        "lang": "zh",
        "scenario": "same_domain",
        "target_datasets": ["QA-D1"],
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "token_start": ts,
        "token_end": te,
        "token_len": te - ts,
        "entity_list": [],
        "quality_score": quality,
        "provenance": {
            "kind": "authorized_private",
            "source_url": "internal://insurance-corpus/synthetic-fixture",
            "license": "INTERNAL",
            "license_verified": False,
            "authorization_ref": "TEAM-LEAD-APPROVED",
            "classification": "synthetic",
            "snapshot_at": "2026-11-18T00:00:00Z",
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        },
    }


def _make_private_batch(root: Path, batch_id: str = BATCH_ID) -> Path:
    """合成保险夹具：两个产品、各含两个版本 + 相似条款（不同数值）。非真实正文。

    scenario 必须取 s1_contract.KNOWN_S1_SCENARIOS 白名单值（same_domain），
    provenance 必须含非空 source_url（PROVENANCE_REQUIRED_FIELDS）。
    """
    d = root / batch_id
    d.mkdir(parents=True, exist_ok=True)
    docs = [
        # 产品 A v1 条款 + v2 条款（版本差异：额度/比例）
        _chunk(
            "ins-prodA-terms-v1",
            "c1",
            "产品A重疾险条款（v1 版）。等待期九十天。基本保额上限五十万元。轻症赔付比例百分之二十。",
            te=8,
        ),
        _chunk(
            "ins-prodA-terms-v2",
            "c1",
            "产品A重疾险条款（v2 版）。等待期九十天。基本保额上限六十万元。轻症赔付比例百分之二十五。",
            te=8,
        ),
        # 产品 B 相似条款（同结构不同数值）
        _chunk(
            "ins-prodB-terms-v1",
            "c1",
            "产品B重疾险条款。等待期一百八十天。基本保额上限四十万元。轻症赔付比例百分之十五。",
            te=7,
        ),
    ]
    with open(d / "corpus.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for c in docs:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")
    seeds = [
        {
            "seed_id": "SEED-000001",
            "chunk_ids": ["ins-prodA-terms-v1#c1"],
            "domain": "insurance",
            "track": "PRIVATE",
            "scenario": "same_domain",
            "target_datasets": ["QA-D1"],
            "quality_score": 0.9,
            "sampled_at": "2026-11-18T00:00:00Z",
        },
        {
            "seed_id": "SEED-000002",
            "chunk_ids": ["ins-prodA-terms-v2#c1"],
            "domain": "insurance",
            "track": "PRIVATE",
            "scenario": "same_domain",
            "target_datasets": ["QA-D1"],
            "quality_score": 0.9,
            "sampled_at": "2026-11-18T00:00:00Z",
        },
        {
            "seed_id": "SEED-000003",
            "chunk_ids": ["ins-prodB-terms-v1#c1"],
            "domain": "insurance",
            "track": "PRIVATE",
            "scenario": "same_domain",
            "target_datasets": ["QA-D1"],
            "quality_score": 0.9,
            "sampled_at": "2026-11-18T00:00:00Z",
        },
    ]
    with open(d / "seed_queue.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for s in seeds:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    (d / "s1_report.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "batch_id": batch_id,
                "generated_at": "2026-11-18T00:00:00Z",
                "status": "completed",
                "mode": "synthetic_local",
                "counts": {"corpus_chunks": 3, "sampled_seeds": 3},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return d


def _stub_response(
    question: str, answer_points: list[str], evidence: list[dict],
    paraphrases: list[str],
) -> str:
    """替身响应：parse_provider_output 契约（status=generated；evidence 含 grade；
    difficulty 必填非空）。"""
    return json.dumps(
        {
            "status": "generated",
            "question": question,
            "difficulty": "medium",
            "answer_points": [
                {"point": p, "doc_id": e["doc_id"], "span": e["span"]}
                for p, e in zip(answer_points, evidence, strict=True)
            ],
            "evidence": [dict(e, grade=2) for e in evidence],
            # CandidateCase.paraphrases 契约：min_length=2, max_length=3
            "paraphrases": paraphrases,
        },
        ensure_ascii=False,
    )


STUBS = [
    _stub_response(
        "产品A重疾险 v1 版的基本保额上限是多少？",
        ["基本保额上限五十万元"],
        [{"doc_id": "ins-prodA-terms-v1", "span": "基本保额上限五十万元"}],
        ["A重疾险第一版的基本保额最高是多少？", "按产品A的v1重疾险条款，基本保险金额最多可设为多少？"],
    ),
    _stub_response(
        "产品A重疾险 v2 版的轻症赔付比例是多少？",
        ["轻症赔付比例百分之二十五"],
        [{"doc_id": "ins-prodA-terms-v2", "span": "轻症赔付比例百分之二十五"}],
        ["A重疾险第二版按什么比例赔付轻症？", "按产品A的v2重疾险条款，轻症给付比例为百分之几？"],
    ),
    _stub_response(
        "产品B重疾险的等待期是多少天？",
        ["等待期一百八十天"],
        [{"doc_id": "ins-prodB-terms-v1", "span": "等待期一百八十天"}],
        ["B重疾险规定了多长的等待期？", "按产品B条款，重疾保险的等待期天数是多少？"],
    ),
]


def _write_stubs(root: Path) -> Path:
    p = root / "stub_responses.txt"
    p.write_text("\n".join(STUBS) + "\n", encoding="utf-8", newline="\n")
    return p


#: 第二组替身响应（题面不同，避开与第一组的跨运行精确去重），用于续号场景
STUBS_RUN2 = [
    _stub_response(
        "产品A重疾险 v1 版的等待期是多少天？",
        ["等待期九十天"],
        [{"doc_id": "ins-prodA-terms-v1", "span": "等待期九十天"}],
        ["A重疾险第一版的等待期有多长？", "按产品A的v1重疾险条款，等待期规定为几天？"],
    ),
    _stub_response(
        "产品A重疾险 v2 版的基本保额上限是多少？",
        ["基本保额上限六十万元"],
        [{"doc_id": "ins-prodA-terms-v2", "span": "基本保额上限六十万元"}],
        ["A重疾险第二版的基本保险金额最高是多少？", "按产品A的v2重疾险条款，基本保额不能超过多少？"],
    ),
    _stub_response(
        "产品B重疾险的轻症赔付比例是多少？",
        ["轻症赔付比例百分之十五"],
        [{"doc_id": "ins-prodB-terms-v1", "span": "轻症赔付比例百分之十五"}],
        ["B重疾险以多大比例给付轻症保险金？", "按产品B的重疾险条款，轻症给付占比为百分之几？"],
    ),
]


def _write_stubs_run2(root: Path) -> Path:
    p = root / "stub_responses_run2.txt"
    p.write_text("\n".join(STUBS_RUN2) + "\n", encoding="utf-8", newline="\n")
    return p


def _run(tmp_path: Path, *, out_name="out", extra=None) -> tuple[int, Path, Path]:
    root = tmp_path / "private_corpora"
    root.mkdir(exist_ok=True)
    batch = _make_private_batch(root)
    out = root / out_name
    stubs = _write_stubs(root)
    argv = [
        "--batch-dir",
        str(batch),
        "--output-dir",
        str(out),
        "--confirm-synthetic-test",
        "--stub-responses",
        str(stubs),
        "--private-root",
        str(root),
    ] + list(extra or [])
    with _trial_env():
        rc = trial_main(argv)
    return rc, out, root


def _run_argv(argv: list[str]) -> int:
    with _trial_env():
        return trial_main(argv)


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ①② 统一入口离线全流程：3 候选（各自产品文档，不混批）+ 完整留痕 + 摘要
def test_private_e2e_full_flow(tmp_path) -> None:
    rc, out, root = _run(tmp_path)
    assert rc == 0, "统一入口离线 E2E 应通过"
    cands = _jl(out / "candidates.jsonl")
    assert len(cands) == 3
    by_seed = {}
    corpus = {c["chunk_id"]: c for c in _jl(root / BATCH_ID / "corpus.jsonl")}
    for r in cands:
        c, t = r["case"], r["trace"]
        # batch_id/run_id 在案且一致
        assert t["batch_id"] == BATCH_ID and t["run_id"]
        by_seed[t["seed_id"]] = c
        # 来源可追溯：gold doc 即本种子唯一 chunk 的 doc；provenance 快照非空
        assert c["gold_doc_ids"] == [t["chunk_ids"][0].split("#")[0]]
        assert c["gold_doc_ids"][0].startswith("ins-prod")
        assert t["provenance_snapshot"], "trace 应保留来源追溯快照"
        # 原文不丢失：gold spans 逐字命中 corpus
        for span in c["gold_spans"]:
            assert span["span"] in corpus[t["chunk_ids"][0]]["text"]
    # 不混批：产品B候选的 gold 只含产品B文档；产品A两版本各归各文档
    assert by_seed["SEED-000003"]["gold_doc_ids"] == ["ins-prodB-terms-v1"]
    assert by_seed["SEED-000001"]["gold_doc_ids"] == ["ins-prodA-terms-v1"]
    assert by_seed["SEED-000002"]["gold_doc_ids"] == ["ins-prodA-terms-v2"]
    # 失败编号登记：3/3 成功无失败记录内容；编号 QAD1 连续且受控根干净从 0001 起
    assert not _jl(out / "generation_failures.jsonl")
    ids = sorted(r["case"]["case_id"] for r in cands)
    assert ids == ["QAD1-0001", "QAD1-0002", "QAD1-0003"]
    # 完整响应及 finish_reason 留痕
    calls = _jl(out / "provider_calls.jsonl")
    assert len(calls) == 3
    for pc in calls:
        assert pc["raw_response"] and pc["finish_reason"] == "stop"
        assert pc["usage"] is not None and pc["request_params"] is not None
    # 93035 写盘纪律：D1 路径产物显式 LF（无 CRLF 字节）
    for name in (
        "candidates.jsonl",
        "provider_calls.jsonl",
        "generation_failures.jsonl",
        "generation_summary.json",
        "verification_facts.json",
    ):
        assert b"\r\n" not in (out / name).read_bytes(), name
    # 最终落盘字节摘要：summary 内嵌 verification_facts.sha256 与落盘字节一致
    summary = json.loads((out / "generation_summary.json").read_text(encoding="utf-8"))
    facts = summary["verification_facts"]
    assert facts["entries"] == 3
    assert (
        hashlib.sha256((out / "verification_facts.json").read_bytes()).hexdigest()
        == facts["sha256"]
    )
    assert summary.get("stub_mode") is True
    # 交付前检查（D1 口径）：摘要核验 + 生成后编号唯一性核验（trial.main 内已执行并
    # rc=0，这里显式复算留证）
    from openkb_eval.datasets.builder.s2_generate.generate import (
        verify_delivery_digests,
        verify_post_run_uniqueness,
    )

    assert verify_delivery_digests(out)["recorded"] == facts["sha256"]
    post = verify_post_run_uniqueness(root, out)
    assert post["ids_in_run"] == 3


# ③ 私有边界：输出目录在受控根外 → 拒绝
def test_boundary_output_outside_private_root_rejected(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    _make_private_batch(root)
    outside = tmp_path / "repo_data" / "out"  # 受控根外（模拟公共 data）
    stubs = _write_stubs(root)
    rc = _run_argv(
        [
            "--batch-dir",
            str(root / BATCH_ID),
            "--output-dir",
            str(outside),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 2 and not outside.exists()


# ③ 批次目录在受控根外 → 拒绝
def test_boundary_batch_outside_rejected(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    batch = _make_private_batch(tmp_path)  # 根外
    stubs = _write_stubs(root)
    rc = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(root / "out"),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 2 and not (root / "out").exists()


# ③ 扫描根缺省取受控根（不回退公共 data）：受控根内已有历史编号则续号
def test_scan_root_defaults_to_private_root(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    _make_private_batch(root)
    rc1, out1, _ = _run(tmp_path, out_name="run1")
    assert rc1 == 0
    # run2 用不同题面（同题面会被跨运行精确去重拒收，无法验证续号）
    batch = root / BATCH_ID
    out2 = root / "run2"
    stubs2 = _write_stubs_run2(root)
    rc2 = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out2),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs2),
            "--private-root",
            str(root),
        ]
    )
    assert rc2 == 0
    ids2 = sorted(r["case"]["case_id"] for r in _jl(out2 / "candidates.jsonl"))
    assert ids2 == ["QAD1-0004", "QAD1-0005", "QAD1-0006"]  # 续 run1 的 0001-0003


# ③ 相似条款跨批去重：run2 若返回与 run1 完全相同题面 → 精确重复拒收留痕
def test_similar_clause_exact_dedup_across_runs(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    _make_private_batch(root)
    rc1, out1, _ = _run(tmp_path, out_name="d1")
    assert rc1 == 0
    # run2 用与 run1 完全相同的响应（题面+改写一致）→ 三种子全部命中跨运行精确去重
    out2 = root / "d2"
    stubs = _write_stubs(root)  # 同一响应文件
    rc = _run_argv(
        [
            "--batch-dir",
            str(root / BATCH_ID),
            "--output-dir",
            str(out2),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 0
    failures = _jl(out2 / "generation_failures.jsonl")
    assert len(failures) == 3
    assert all(f["code"] == "EXACT_DUPLICATE" for f in failures)
    assert not _jl(out2 / "candidates.jsonl")
    # 失败也留痕 provider 调用（已调用后判重复，不补题）
    assert len(_jl(out2 / "provider_calls.jsonl")) == 3


# ① 无可适用种子：明确拒绝（退出码 2），不生成空运行产物、不未解释崩溃
def test_no_applicable_seeds_refused(tmp_path) -> None:
    root = tmp_path / "private_corpora"
    root.mkdir()
    batch = _make_private_batch(root)
    # 全部种子 target 不含 QA-D1 → 无可适用种子
    (batch / "seed_queue.jsonl").write_text(
        json.dumps(
            {
                "seed_id": "SEED-000009",
                "chunk_ids": ["ins-prodA-terms-v1#c1"],
                "domain": "insurance",
                "track": "PRIVATE",
                "scenario": "same_domain",
                "target_datasets": ["QA-D2"],
                "quality_score": 0.9,
                "sampled_at": "2026-11-18T00:00:00Z",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    stubs = _write_stubs(root)
    out = root / "out"
    rc = _run_argv(
        [
            "--batch-dir",
            str(batch),
            "--output-dir",
            str(out),
            "--confirm-synthetic-test",
            "--stub-responses",
            str(stubs),
            "--private-root",
            str(root),
        ]
    )
    assert rc == 2 and not out.exists()


# 仓库纪律：本测试文件不含真实保险正文（夹具全为合成占位文案）
def test_fixture_is_synthetic_only() -> None:
    text = Path(__file__).read_text(encoding="utf-8")
    assert "synthetic_local" in text  # 夹具 mode 为合成白名单
    # 真实保司名不得出现；拼接构造避免本断言自身把名字写进文件造成自匹配
    for marker in ("泰" + "康", "平" + "安", "太" + "平" + "洋", "人" + "保"):
        assert marker not in text
