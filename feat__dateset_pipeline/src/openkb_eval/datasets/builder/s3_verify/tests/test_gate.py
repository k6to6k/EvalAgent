"""门禁自检：构造最小信封，验证「合法通过 / 违规拦截」。

运行： python src/openkb_eval/datasets/builder/s3_verify/tests/test_gate.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.stdout.reconfigure(encoding="utf-8")

from s4_gate import S4GateError, assert_strict, assert_zip  # noqa: E402
from s4_normalize import content_sha256, normalize_unit  # noqa: E402

DOC = "gold-doc-1"
DISTRACTOR = "distractor-1"
TEXT = "第一条 本规定适用于所有受监管实体。"


def make_unit() -> dict:
    return {
        "unit_id": "QAD1-9001",
        "dataset": "QA-D1",
        "difficulty": "easy",
        "question": "本规定适用于哪些实体？",
        "scenario": "同域",
        "source": "synthetic",
        "track": "PRIVATE",
        "evaluation_k": 5,
        "gold": {
            "answer_points": ["本规定适用于所有受监管实体。"],
            "gold_doc_ids": [DOC],
            "gold_spans": [{"doc_id": DOC, "span": "本规定适用于所有受监管实体。"}],
            "relevance_grades": [{"doc_id": DOC, "grade": 3}],
            "ranking_annotations": [{"doc_id": DISTRACTOR, "grade": 1}],
            "expected_refusal": False,
            "absence_reason": None,
        },
        "contexts": [
            {"doc_id": DOC, "text": TEXT, "title": DOC},
            {"doc_id": DISTRACTOR, "text": "另一份同域文档。", "title": DISTRACTOR},
        ],
        "metadata": {"created_at": "2026-12-13T00:00:00Z", "domain": "insurance"},
    }


def make_env(mutate=None) -> dict:
    unit = make_unit()
    sha = content_sha256(normalize_unit(unit))
    env = {
        "batch_id": "B-TEST-0001",
        "source_revision": "test-r0",
        "contract_version": "openkb.s3-s4.v2",
        "mode": "formal",
        "units": [unit],
        "source_manifest": {"denominator": {"threshold": 0.8}},
        "warnings": [],
        "s3_report": {
            "checked": 1, "passed": 1, "failed": 0, "pass_rate": 1.0,
            "unit_results": [{
                "unit_id": "QAD1-9001", "status": "PASS",
                "content_sha256": sha,
                "validation_id": f"B-TEST-0001:QA-D1:QAD1-9001@{sha[:12]}",
            }],
            "failed_ids": [], "replacements": [],
            "model_versions": {"answer": "test", "nli": "test"},
            "threshold_version": "threshold-0.80-test",
            "calibration_version": "nli-0.9-test",
            "score_semantics": "calibrated_entailment_probability",
            "nli_backend": "local", "no_llm_fallback": True,
        },
    }
    if mutate:
        mutate(env)
    return env


def expect_fail(name: str, mutate, needle: str) -> bool:
    env = make_env(mutate)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "env.json"
        p.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")
        try:
            assert_strict(p)
        except S4GateError as exc:
            ok = needle in str(exc)
            print(f"  [{'OK' if ok else 'FAIL'}] 拦截「{name}」：{str(exc).splitlines()[-1][:70]}")
            return ok
        print(f"  [FAIL] 「{name}」未被拦截")
        return False


def main() -> int:
    ok = True
    print("== 1 合法信封应通过 ==")
    env = make_env()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "env.json"
        p.write_text(json.dumps(env, ensure_ascii=False), encoding="utf-8")
        try:
            assert_strict(p)
            print("  [OK] 合法信封通过")
        except S4GateError as exc:
            print(f"  [FAIL] 合法信封被误拦: {exc}")
            ok = False

        z = Path(td) / "ok.zip"
        import zipfile
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("S4信封/source-envelope.formal.json",
                        json.dumps(env, ensure_ascii=False))
        try:
            assert_zip(z)
            print("  [OK] zip 复验通过")
        except S4GateError as exc:
            print(f"  [FAIL] zip 复验失败: {exc}")
            ok = False

    print("\n== 2 违规必须拦截 ==")

    def add_extra(e):
        e["s3_report"]["unit_results"][0]["nli_detail"] = "entailment:0.99"

    ok &= expect_fail("PASS 条目带额外字段", add_extra, "越界字段")

    def fail_extra(e):
        e["s3_report"].update(passed=0, failed=1, pass_rate=0.0)
        e["s3_report"]["unit_results"] = [{"unit_id": "QAD1-9001", "status": "FAIL",
                                          "reason": "NLI"}]
        e["units"] = []

    ok &= expect_fail("FAIL 条目带原因字段", fail_extra, "FAIL 条目越界字段")

    def bad_count(e):
        e["s3_report"]["checked"] = 2

    ok &= expect_fail("计数不一致", bad_count, "checked != passed+failed")

    def grade_gap(e):
        e["units"][0]["gold"]["relevance_grades"] = []

    ok &= expect_fail("分级未覆盖金标", grade_gap, "relevance_grades 未覆盖")

    def bad_grade(e):
        e["units"][0]["gold"]["relevance_grades"] = [{"doc_id": DOC, "grade": 1}]

    ok &= expect_fail("分级出现非 2/3", bad_grade, "非 2/3")

    def drop_ctx(e):
        e["units"][0]["contexts"] = [c for c in e["units"][0]["contexts"]
                                     if c["doc_id"] != DISTRACTOR]

    ok &= expect_fail("干扰文档未进 contexts", drop_ctx, "contexts 缺文档")

    def rank_dup(e):
        e["units"][0]["gold"]["ranking_annotations"] = [{"doc_id": DOC, "grade": 1}]

    ok &= expect_fail("干扰与金标重复", rank_dup, "与 gold_doc_ids 重复")

    def no_created(e):
        e["units"][0]["metadata"].pop("created_at")

    ok &= expect_fail("元数据缺 created_at", no_created, "metadata.created_at 为空")

    print("\n" + ("全部通过 ✅" if ok else "存在失败 ❌"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
