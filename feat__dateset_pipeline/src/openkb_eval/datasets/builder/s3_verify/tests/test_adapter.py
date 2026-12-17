"""适配器自检：构造最小 S2 信封 + 侧车，验证转换结果与三项校验。

运行： python src/openkb_eval/datasets/builder/s3_verify/tests/test_adapter.py
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
def _find_adapter() -> Path:
    """适配器在包内 adapters/；源码树里是 _deliver_adapter_s2_envelope.py。"""
    for p in (HERE.parent / "adapters" / "s2_envelope.py",
              HERE / "_deliver_adapter_s2_envelope.py",
              HERE / "s2_envelope.py"):
        if p.exists():
            return p
    raise SystemExit("未找到适配器 s2_envelope.py")


ADAPTER = _find_adapter()
sys.stdout.reconfigure(encoding="utf-8")

DOC = "gold-doc-1"
DISTRACTOR = "distractor-1"
CHUNK_ID = "gold-doc-1#c1"
FULL = "第一条 本规定适用于所有受监管实体。第二条 施行日期另行公布。"
SLICE = FULL[4:19]           # 「本规定适用于所有受监管实体。」
CHAR_RANGE = [4, 19]


def sha(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def canon(o) -> str:
    return json.dumps(o, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def build_case(root: Path) -> None:
    trace_row = {
        "unit_id": "QAD1-9001",
        "answer_point_bindings": [{"point": "本规定适用于所有受监管实体。",
                                   "unit_ids": ["e0001"]}],
        "trace_chunks": [{
            "unit_id": "e0001", "doc_id": DOC, "chunk_id": CHUNK_ID,
            "char_range": CHAR_RANGE,
            "chunk_text_sha256": sha(FULL),      # 注意：整块，不是切片
            "text": SLICE,
        }],
    }
    env = {
        "batch_id": "B-TEST-0002",
        "source_revision": "test-s2-r0",
        "contract_version": "openkb.s3-s4.v2",
        "mode": "formal",
        "s3_report": None,
        "units": [{
            "unit_id": "QAD1-9001",
            "dataset": "QA-D1",
            "difficulty": "easy",
            "question": "本规定适用于哪些实体？",
            "domain": "insurance",
            "track": "PRIVATE",
            "gold": {
                "answer_points": ["本规定适用于所有受监管实体。"],   # 字符串形态
                "gold_doc_ids": [DOC],
                "gold_spans": [{"doc_id": DOC, "span": "本规定适用于所有受监管实体。"}],
                "relevance_grades": {DOC: 3},                        # dict 形态
                "ranking_annotations": {DISTRACTOR: 1},              # dict 形态
                "expected_refusal": False,
            },
            "contexts": [
                {"doc_id": DOC, "text": FULL, "title": DOC},
                {"doc_id": DISTRACTOR, "text": "另一份同域文档，不作答案依据。", "title": DISTRACTOR},
            ],
            "metadata": {
                "created_at": "2026-12-13T00:00:00Z",
                "scenario": "same_domain",
                "question_type": "直接检索",
                "difficulty_is_heuristic": False,
                "candidate_source": "synthetic",
                "evidence_ref": {"file": "evidence_chunks.jsonl",
                                 "unit_id": "QAD1-9001",
                                 "row_sha256": sha(canon(trace_row))},
            },
        }],
    }
    (root / "source-envelope.s2.json").write_text(
        json.dumps(env, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (root / "evidence_chunks.jsonl").write_text(
        json.dumps(trace_row, ensure_ascii=False) + "\n", encoding="utf-8")
    (root / "source_chunks.jsonl").write_text(
        json.dumps({"chunk_id": CHUNK_ID, "doc_id": DOC, "text": FULL},
                   ensure_ascii=False) + "\n", encoding="utf-8")


def check(name: str, cond: bool, detail: str = "") -> bool:
    print(f"  [{'OK' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    return cond


def main() -> int:
    ok = True
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "s2"
        root.mkdir()
        build_case(root)
        out = Path(td) / "conv"
        zp = Path(td) / "conv.zip"

        print("== 运行适配器 ==")
        r = subprocess.run(
            [sys.executable, str(ADAPTER), "--envelope", str(root),
             "--out", str(out), "--zip", str(zp)],
            capture_output=True, text=True, encoding="utf-8",
        )
        print(r.stdout.rstrip())
        if r.returncode != 0:
            print(r.stderr[-800:])
            return 1

        print("\n== 校验转换结果 ==")
        cand = out / "candidates" / "QAD1-9001.json"
        ok &= check("生成 candidates/QAD1-9001.json", cand.exists())
        if not cand.exists():
            return 1
        c = json.loads(cand.read_text(encoding="utf-8"))

        ok &= check("answer_points 转为对象并带绑定",
                    c["answer_points"][0].get("unit_ids") == ["e0001"],
                    json.dumps(c["answer_points"], ensure_ascii=False))
        ok &= check("relevance_grades 转为数组",
                    c["relevance_grades"] == [{"doc_id": DOC, "grade": 3}],
                    json.dumps(c["relevance_grades"], ensure_ascii=False))
        ok &= check("ranking_annotations 转为数组",
                    c["ranking_annotations"] == [{"doc_id": DISTRACTOR, "grade": 1}])
        ok &= check("trace_chunks 取自侧车",
                    c["trace_chunks"][0]["text"] == SLICE)
        ok &= check("fields.created_at 透传",
                    c["fields"]["created_at"] == "2026-12-13T00:00:00Z")
        ok &= check("fields.question_type 透传",
                    c["fields"].get("question_type") == "直接检索")
        ok &= check("scenario 取 metadata 原值",
                    c["fields"]["scenario"] == "same_domain")

        rep = json.loads((out / "_转换报告.json").read_text(encoding="utf-8"))
        print("\n== 三项校验 ==")
        ok &= check("evidence_ref 行摘要一致",
                    rep["evidence_ref"]["ok"] == 1 and rep["evidence_ref"]["bad"] == 0,
                    json.dumps(rep["evidence_ref"]))
        ok &= check("chunk_text_sha256 按整块复算一致",
                    rep["chunk_text_sha256"]["whole_chunk_ok"] == 1
                    and rep["chunk_text_sha256"]["whole_chunk_bad"] == 0,
                    json.dumps(rep["chunk_text_sha256"]))
        ok &= check("char_range 切片关系成立",
                    rep["char_range_slice"]["ok"] == 1
                    and rep["char_range_slice"]["bad"] == 0,
                    json.dumps(rep["char_range_slice"]))
        ok &= check("干扰文档进入快照",
                    (out / "排序文档快照.json").exists())
        ok &= check("输出 zip 生成", zp.exists())
        ok &= check("题单生成", any(out.glob("题单_*.json")))

    print("\n" + ("全部通过 ✅" if ok else "存在失败 ❌"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

