"""QA 脚本单测：scripts/qa/{d1_sampling,static_accept,l456_check}.py。

这些脚本不在 `src/openkb_eval` 包内，测试通过 importlib 按路径加载。
覆盖重点：分层抽样规则、九成判定（PASS/FAIL/BLOCKED 区分）、κ 重算。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
QA_DIR = REPO_ROOT / "scripts" / "qa"


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"qa_{name}", QA_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


d1 = load("d1_sampling")
static = load("static_accept")
l456 = load("l456_check")


def write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------- d1_sampling
def test_d1_allocate_respects_ratio_and_small_layer():
    counts = {("QA-D1", "easy"): 200, ("QA-D1", "medium"): 300, ("QA-D1", "hard"): 3}
    alloc = d1.allocate(counts, total_needed=51, ratio=0.10)
    assert alloc[("QA-D1", "easy")] == 20
    assert alloc[("QA-D1", "medium")] == 30
    assert alloc[("QA-D1", "hard")] == 1  # 小层保底 1
    assert sum(alloc.values()) == 51


def test_d1_sampling_is_reproducible_and_stratified(tmp_path):
    rows = [{"unit_id": f"QA-D1-{i:04d}", "difficulty": "easy"} for i in range(1, 101)] + [
        {"unit_id": f"QA-D1-{i:04d}", "difficulty": "hard"} for i in range(101, 201)
    ]
    src = write_jsonl(tmp_path / "u.jsonl", rows)
    out1, out2 = tmp_path / "o1", tmp_path / "o2"
    for out in (out1, out2):
        assert d1.main(["--input", str(src), "--dataset", "QA-D1", "--out", str(out)]) == 0
    a = (out1 / "sample_items.jsonl").read_text(encoding="utf-8")
    b = (out2 / "sample_items.jsonl").read_text(encoding="utf-8")
    assert a == b, "同 seed 两次抽样必须一致"
    plan = json.loads((out1 / "sample_plan.json").read_text(encoding="utf-8"))
    assert plan["sampled"] == 20
    assert plan["stratify_by"] == "difficulty"
    assert {x["stratum"] for x in plan["strata"]} == {"easy", "hard"}


def test_d4_stratified_by_absence_reason_with_floor(tmp_path):
    """W5 D4：按 absence_reason 三个子类分层，每层保底 5 条。"""
    rows = (
        [{"unit_id": f"QA-D4-{i:04d}", "absence_reason": "not_in_corpus"} for i in range(1, 31)]
        + [{"unit_id": f"QA-D4-{i:04d}", "absence_reason": "expired"} for i in range(31, 35)]
        + [{"unit_id": f"QA-D4-{i:04d}", "absence_reason": "out_of_scope"} for i in range(35, 39)]
    )
    src = write_jsonl(tmp_path / "d4.jsonl", rows)
    out = tmp_path / "o"
    assert (
        d1.main(
            [
                "--input",
                str(src),
                "--dataset",
                "QA-D4",
                "--out",
                str(out),
                "--stratify-by",
                "absence_reason",
                "--min-per-stratum",
                "5",
            ]
        )
        == 0
    )
    plan = json.loads((out / "sample_plan.json").read_text(encoding="utf-8"))
    by = {x["stratum"]: x for x in plan["strata"]}
    assert set(by) == {"not_in_corpus", "expired", "out_of_scope"}
    for name, item in by.items():
        assert item["sampled"] >= min(5, item["population"]), f"{name} 未达保底"


def test_d4c_pairs_are_pulled_together(tmp_path):
    """W5 D4C：抽中 D4 时必须把其配对一并带出。"""
    rows = [
        {"unit_id": "QA-D4-0001", "absence_reason": "not_in_corpus", "pair_group": "G-1"},
        {"unit_id": "QA-D4C-0001", "expected_refusal": False, "pair_group": "G-1"},
        {"unit_id": "QA-D4-0002", "absence_reason": "not_in_corpus", "pair_group": "G-2"},
        {"unit_id": "QA-D4C-0002", "expected_refusal": False, "pair_group": "G-2"},
    ]
    src = write_jsonl(tmp_path / "d4.jsonl", rows)
    out = tmp_path / "o"
    assert (
        d1.main(
            [
                "--input",
                str(src),
                "--dataset",
                "QA-D4",
                "--out",
                str(out),
                "--stratify-by",
                "absence_reason",
                "--with-pairs",
            ]
        )
        == 0
    )
    items = [
        json.loads(x)
        for x in (out / "sample_items.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    picked_ids = {x["unit_id"] for x in items}
    for item in items:
        assert not item.get("pulled_by_pair") or item["unit_id"].startswith("QA-D4C")
    # 每个被抽中的 D4 都应有对应 D4C
    for uid in [u for u in picked_ids if u.startswith("QA-D4-")]:
        assert uid.replace("QA-D4-", "QA-D4C-") in picked_ids, f"{uid} 未带出配对"


def test_d3_hop_count_from_hops_list_not_str():
    """真实 D3 批次只有 hops: [...]，没有扁平 hop_count。

    若按 str(list) 取分层值，81 条会变成 81 个「层」，抽样率被抬到 100%，
    等于完全没有抽样。必须按 len(hops) 分层。
    """
    row = {
        "case": {
            "case_id": "QAD3-0001",
            "hops": [{"step": 1}, {"step": 2}],
        }
    }
    assert d1.stratum_of(row, "hop_count") == "2"
    # 扁平 hop_count 仍然优先
    assert d1.stratum_of({"case": {"hop_count": 3, "hops": [{}, {}]}}, "hop_count") == "3"
    # 都没有时不猜
    assert d1.stratum_of({"case": {"case_id": "QAD3-0002"}}, "hop_count") == "unknown"


def test_d3_sampling_stays_at_ten_percent(tmp_path):
    rows = [
        {"case": {"case_id": f"QAD3-{i:04d}", "hops": [{"step": 1}, {"step": 2}]}}
        for i in range(1, 81)
    ]
    src = write_jsonl(tmp_path / "d3.jsonl", rows)
    out = tmp_path / "o"
    assert (
        d1.main(
            [
                "--input",
                str(src),
                "--dataset",
                "QA-D3",
                "--out",
                str(out),
                "--stratify-by",
                "hop_count",
            ]
        )
        == 0
    )
    plan = json.loads((out / "sample_plan.json").read_text(encoding="utf-8"))
    assert plan["sampled"] == 8, f"80 条的 10% 应为 8，实际 {plan['sampled']}"
    assert len(plan["strata"]) == 1


def test_d4_pair_key_reads_metadata_pair_id():
    """S2 离线配对批次把 pair_id 放在 metadata，不进 pair_group。"""
    assert d1.pair_key_of({"case": {"metadata": {"pair_id": "D4PAIR-001"}}}) == "D4PAIR-001"
    assert d1.pair_key_of({"case": {"pair_id": "D4PAIR-002"}}) == "D4PAIR-002"
    assert d1.pair_key_of({"case": {"pair_group": "G-1"}}) == "G-1"
    assert d1.pair_key_of({"case": {"case_id": "QAD4-0001"}}) is None


def test_d1_rejects_bad_ratio(tmp_path):
    src = write_jsonl(tmp_path / "u.jsonl", [{"unit_id": "QA-D1-0001"}])
    assert d1.main(["--input", str(src), "--out", str(tmp_path / "o"), "--ratio", "1.5"]) == 2


# ---------------------------------------------------------------- static_accept
def test_unit_id_regex_matches_expected_forms():
    # 方案 §4.2 明示「QA-D1-0001」与「QAD1-0001」两种写法等价，都必须接受
    assert static.unit_id_ok("QA-D1-0001")
    assert static.unit_id_ok("QAD1-0001")
    assert static.unit_id_ok("SEC-D4-9999")
    assert static.unit_id_ok("SECD4-9999")
    assert not static.unit_id_ok("QA-D1-DEMO-0001")
    assert not static.unit_id_ok("QAD1-001")


def test_static_l1_detects_nested_and_bad_id(tmp_path):
    # 方案 §4.2：QAD1-0019 与 QA-D1-0019 都是合法写法，必须都通过；
    # 真正不合规的是三段式或位数不对。
    rows = [
        {"case": {"case_id": "QAD1-0019", "question": "q"}, "trace": {}},
        {"case": {"case_id": "QA-D1-0019", "question": "q"}, "trace": {}},
        {"case": {"case_id": "QA-D1-DEMO-0001", "question": "q"}, "trace": {}},
    ]
    src = write_jsonl(tmp_path / "candidates.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_l1(rep, src, "QA-D1", None)
    statuses = {i.name: i.status for i in rep.items}
    assert statuses["L1-01/02 结构契约"] == "FAIL"
    assert statuses["L1-03 unit_id 格式"] == "FAIL"  # 仅第 3 条违规
    assert statuses["S5 复校器"] == "BLOCKED"


def test_l1_07_accepts_dict_relevance_grades(tmp_path):
    """真实批次用 {doc_id: grade} 映射形态，不能按 list 解析后判「未覆盖」。"""
    rows = [
        {"case": {"case_id": "QAD1-0001", "gold_doc_ids": ["d1"], "relevance_grades": {"d1": 3}}},
        {
            "case": {
                "case_id": "QAD1-0002",
                "gold_doc_ids": ["d2"],
                "relevance_grades": [{"doc_id": "d2", "grade": 2}],
            }
        },
    ]
    src = write_jsonl(tmp_path / "u.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_l1(rep, src, "QA-D1", None)
    item = next(i for i in rep.items if i.name == "L1-07 值域 2/3")
    assert item.status == "PASS", item.detail


def test_l1_07_missing_grades_is_blocked_not_fail(tmp_path):
    """D3 真实批次整批无 relevance_grades：是「未标注」，记 BLOCKED，不得判 FAIL。"""
    rows = [{"case": {"case_id": "QAD3-0001", "gold_doc_ids": ["d1", "d2"]}}]
    src = write_jsonl(tmp_path / "u.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_l1(rep, src, "QA-D3", None)
    item = next(i for i in rep.items if i.name == "L1-07 值域 2/3")
    assert item.status == "BLOCKED", item.detail


def test_static_sha256_manifest_pass_and_fail(tmp_path):
    good = tmp_path / "a.txt"
    good.write_text("hello", encoding="utf-8")
    import hashlib

    digest = hashlib.sha256(b"hello").hexdigest()
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text(f"{digest}  a.txt\n", encoding="utf-8")
    ok, bad = static.verify_sha256_manifest(tmp_path, manifest)
    assert ok == 1 and bad == []

    manifest.write_text(f"{'0' * 64}  a.txt\n", encoding="utf-8")
    ok, bad = static.verify_sha256_manifest(tmp_path, manifest)
    assert ok == 0 and bad


def test_static_delivery_layout_requires_six_files(tmp_path):
    rep = static.Report("B-TEST")
    static.check_delivery_layout(rep, [tmp_path])
    assert rep.items[0].status == "FAIL"
    assert "缺文件" in rep.items[0].detail


def test_static_delivery_layout_accepts_batch_manifest(tmp_path):
    """S5 打包器实际产出 batch_manifest.json 而非 manifest.json，语义等价，不得判缺文件。"""
    rows = [
        {"case_id": "QAD4-0001", "dataset_id": "QA-D4"},
        {"case_id": "QAD4C-0001", "dataset_id": "QA-D4C"},
    ]
    for n in ("questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl"):
        write_jsonl(tmp_path / n, rows)
    (tmp_path / "validation_report.json").write_text("{}", encoding="utf-8")
    (tmp_path / "batch_manifest.json").write_text(
        json.dumps({"batch_id": "B-X", "unit_count": 2, "artifact_status": "draft"}),
        encoding="utf-8",
    )
    rep = static.Report("B-TEST")
    static.check_delivery_layout(rep, [tmp_path])
    item = rep.items[0]
    assert item.status == "PASS", item.detail
    assert item.evidence["units"] == 2


def test_static_delivery_layout_catches_unit_count_mismatch(tmp_path):
    rows = [{"case_id": "QAD4-0001"}]
    for n in ("questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl"):
        write_jsonl(tmp_path / n, rows)
    (tmp_path / "validation_report.json").write_text("{}", encoding="utf-8")
    (tmp_path / "batch_manifest.json").write_text(
        json.dumps({"batch_id": "B-X", "unit_count": 5}), encoding="utf-8"
    )
    rep = static.Report("B-TEST")
    static.check_delivery_layout(rep, [tmp_path])
    assert rep.items[0].status == "FAIL"
    assert "unit_count" in rep.items[0].detail


# ---------------------------------------------------------------- l456_check
def test_cohen_kappa_matches_known_values():
    assert l456.cohen_kappa(["a", "b", "a", "b"], ["a", "b", "a", "b"]) == 1.0
    assert l456.cohen_kappa(["a", "a", "a"], ["b", "b", "b"]) == 0.0
    k = l456.cohen_kappa([1, 2, 2, 1], [1, 2, 1, 1])
    assert -1.0 <= k <= 1.0


def test_l456_kappa_mismatch_is_fail(tmp_path):
    labeled = tmp_path / "labeled"
    labeled.mkdir()
    write_jsonl(
        labeled / "verify.jsonl",
        [
            {
                "unit_id": "QA-D1-0001",
                "annotator": "x",
                "verdict": "pass",
                "verified_at": "2026-11-10T09:00:00Z",
            }
        ],
    )
    iaa = tmp_path / "iaa.jsonl"
    write_jsonl(
        iaa,
        [{"unit_id": "QA-D1-0001", "grades_a": [2, 3], "grades_b": [2, 3], "κ": 0.5}],
    )
    rep = l456.Report("B-TEST")
    l456.check_l4(rep, labeled, iaa, expected_units=1)
    status = {i.name: i.status for i in rep.items}
    assert status["L4-01 核实记录"] == "PASS"
    assert status["L4-04 κ 可复现"] == "FAIL"


def test_l456_batch_timestamp_is_suspicious(tmp_path):
    labeled = tmp_path / "labeled"
    labeled.mkdir()
    stamp = "2026-11-10T09:00:00Z"
    write_jsonl(
        labeled / "verify.jsonl",
        [
            {"unit_id": f"QA-D1-{i:04d}", "annotator": "x", "verdict": "pass", "verified_at": stamp}
            for i in range(1, 11)
        ],
    )
    rep = l456.Report("B-TEST")
    l456.check_l4(rep, labeled, tmp_path / "none.jsonl", expected_units=10)
    detail = {i.name: i.detail for i in rep.items}
    assert "时间戳重复" in detail["L4-02 不可删改"]


@pytest.mark.parametrize(("n", "expect"), [(19, "FAIL"), (20, "PASS"), (30, "PASS"), (31, "FAIL")])
def test_l456_canary_count_bounds(tmp_path, n, expect):
    canary = write_jsonl(
        tmp_path / "c.jsonl",
        [{"unit_id": f"C-{i}", "expected": "A", "predicted": "A"} for i in range(n)],
    )
    rep = l456.Report("B-TEST")
    l456.check_l5(rep, canary, None)
    assert rep.items[0].name == "L5-01 金丝雀数量"
    assert rep.items[0].status == expect


# ---------------------------------------------------------------- D6 / D7（W7 前置）
def _d6_row(cid="C-0001", text="华为技术有限公司于2019年发布鸿蒙操作系统。"):
    """词表取《评测集与金标准规范》§3.6.1/§3.6.2 表格原文（13 类实体 + 9 类关系）。"""
    import hashlib

    return {
        "corpus_id": cid,
        "text_digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "gold_entities": [
            {"name": "华为技术有限公司", "type": "ORG", "span": {"start": 0, "end": 8}},
            {"name": "2019年", "type": "DATE", "span": {"start": 9, "end": 14}},
            {"name": "鸿蒙操作系统", "type": "PRODUCT", "span": {"start": 15, "end": 21}},
        ],
        "gold_relations": [
            {"head": "华为技术有限公司", "tail": "鸿蒙操作系统", "type": "HAS_VALUE"},
        ],
    }


def test_d6_good_sample_passes_content_checks(tmp_path):
    row = _d6_row()
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    corpus = write_jsonl(
        tmp_path / "corpus.jsonl",
        [{"corpus_id": "C-0001", "content": "华为技术有限公司于2019年发布鸿蒙操作系统。"}],
    )
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, corpus)
    status = {i.name: i.status for i in rep.items}
    for name in (
        "D6-01 corpus_id/text_digest",
        "D6-02 text_digest 一致",
        "D6-03 实体字段/类型",
        "D6-04 实体 span",
        "D6-05 关系字段/类型",
        "D6-06 OTHER 占比",
    ):
        assert status[name] == "PASS", name
    assert status["D6 样本数"] == "FAIL"  # 1/200


def test_d6_digest_mismatch_and_out_of_vocab(tmp_path):
    row = _d6_row()
    row["gold_entities"][0]["type"] = "COMPANY"  # 越界实体类型
    row["gold_relations"][0]["type"] = "OWNS_IT"  # 越界关系类型
    row["text_digest"] = "0" * 64  # 哈希不符
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    corpus = write_jsonl(
        tmp_path / "corpus.jsonl",
        [{"corpus_id": "C-0001", "content": "华为技术有限公司于2019年发布鸿蒙操作系统。"}],
    )
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, corpus)
    status = {i.name: i.status for i in rep.items}
    assert status["D6-02 text_digest 一致"] == "FAIL"
    assert status["D6-03 实体字段/类型"] == "FAIL"
    assert status["D6-05 关系字段/类型"] == "FAIL"


def test_d6_span_semantics_without_corpus_does_not_false_kill(tmp_path):
    """无原文时只判结构，不能拿假长度误杀合法 span；有原文时才判越界。"""
    f = write_jsonl(tmp_path / "d6.jsonl", [_d6_row()])
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, None)
    status = {i.name: i.status for i in rep.items}
    # 无 corpus.jsonl 时用清单自带 text 自校验（本行不含 text → BLOCKED）；
    # 若清单带 text，则应给 PASS/FAIL 而非 BLOCKED，见下一个用例。
    assert status["D6-02 text_digest 一致"] == "BLOCKED"
    assert status["D6-04 实体 span"] == "PASS"

    bad = _d6_row()
    bad["gold_entities"][1]["span"] = {"start": 9, "end": 999}
    f2 = write_jsonl(tmp_path / "d6b.jsonl", [bad])
    corpus = write_jsonl(
        tmp_path / "corpus.jsonl",
        [{"corpus_id": "C-0001", "content": "华为技术有限公司于2019年发布鸿蒙操作系统。"}],
    )
    rep2 = static.Report("B-TEST")
    static.check_d6(rep2, f2, corpus)
    assert {i.name: i.status for i in rep2.items}["D6-04 实体 span"] == "FAIL"


def test_d6_self_digest_without_corpus(tmp_path):
    """清单自带 text 时，无 corpus.jsonl 也能做自校验，结论不得写成 BLOCKED。"""
    row = _d6_row()
    row["text"] = "华为技术有限公司于2019年发布鸿蒙操作系统。"
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, None)
    item = {i.name: i for i in rep.items}["D6-02 text_digest 一致"]
    assert item.status == "PASS"
    assert "未做跨源核对" in item.detail

    row2 = dict(row, text_digest="0" * 64)
    f2 = write_jsonl(tmp_path / "d6b.jsonl", [row2])
    rep2 = static.Report("B-TEST")
    static.check_d6(rep2, f2, None)
    assert {i.name: i.status for i in rep2.items}["D6-02 text_digest 一致"] == "FAIL"


def test_d6_empty_annotation_is_blocked_not_fail(tmp_path):
    """标注未开始（gold_entities/relations 全空）是 BLOCKED，不是 FAIL。

    W7 实测：D6 抽样清单 200 条全部 gold_entities 为空，由 S4 待标注。
    判 FAIL 会把「还没填」误报成「填错了」。
    """
    text = "华为技术有限公司于2019年发布鸿蒙操作系统。"
    import hashlib

    row = {
        "corpus_id": "C-0001",
        "text": text,
        "text_digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "gold_entities": [],
        "gold_relations": [],
    }
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, None)
    status = {i.name: i.status for i in rep.items}
    assert status["D6-03 实体字段/类型"] == "BLOCKED"
    assert status["D6-04 实体 span"] == "BLOCKED"
    assert status["D6-05 关系字段/类型"] == "BLOCKED"
    assert "D6-05b 关系悬空" not in status


def test_d6_spec_required_fields_checked(tmp_path):
    """规范 §3.6.3 的 7 项必填字段必须逐项核对（S5 按此读取）。"""
    row = _d6_row()
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, None)
    item = {i.name: i for i in rep.items}["D6-01b 规范必填字段"]
    assert item.status == "FAIL"
    for key in ("case_id", "dataset_id", "language", "domain", "source"):
        assert key in item.detail

    full = dict(
        row,
        case_id="QAD6-0001",
        dataset_id="QA-D6",
        language="zh",
        domain="finance",
        source="human",
    )
    f2 = write_jsonl(tmp_path / "d6b.jsonl", [full])
    rep2 = static.Report("B-TEST")
    static.check_d6(rep2, f2, None)
    assert {i.name: i.status for i in rep2.items}["D6-01b 规范必填字段"] == "PASS"


def test_d6_dangling_relation_rejected(tmp_path):
    """规范 §3.6.3：head/tail 须能在本样本 gold_entities 中找到，悬空拒收。"""
    row = _d6_row()
    row["gold_relations"].append(
        {"head": "华为技术有限公司", "tail": "并不存在的实体", "type": "REFERENCES"}
    )
    f = write_jsonl(tmp_path / "d6.jsonl", [row])
    rep = static.Report("B-TEST")
    static.check_d6(rep, f, None)
    assert {i.name: i.status for i in rep.items}["D6-05b 关系悬空"] == "FAIL"


def test_d7_source_prefix_accepts_both_notations(tmp_path):
    """源题编号两种写法都要认：QA-D1-0001 与 QAD1-0001（方案 §4.2）。"""
    rows = [
        {"unit_id": "QA-D7-0001", "source_case_ids": ["QAD1-0194"], "evaluation_k": 5},
        {"unit_id": "QA-D7-0002", "source_case_ids": ["QA-D2-0002"], "evaluation_k": 5},
        {"unit_id": "QA-D7-0003", "source_case_ids": ["QAD3-0003"], "evaluation_k": 5},
    ]
    f = write_jsonl(tmp_path / "d7.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_d7(rep, f, None)
    item = {i.name: i for i in rep.items}["D7-03 派生比例"]
    assert "无法识别来源 0 条" in item.detail


def test_d7_source_trace_and_kappa_max(tmp_path):
    rows = [
        {"unit_id": "QA-D7-0001", "source_case_ids": ["QA-D1-0001"], "evaluation_k": 3},
        {
            "unit_id": "QA-D7-0002",
            "source_case_ids": ["QA-D1-0002", "QA-D3-0002"],
            "evaluation_k": 2,
        },
    ]
    no_src = {"unit_id": "QA-D7-0003", "evaluation_k": 1}
    f = write_jsonl(tmp_path / "d7.jsonl", rows + [no_src])
    src = write_jsonl(
        tmp_path / "qa_d3.jsonl",
        [{"unit_id": "QA-D3-0002", "evaluation_k": 4}],
    )
    rep = static.Report("B-TEST")
    static.check_d7(rep, f, {"QA-D3": src})
    status = {i.name: i.status for i in rep.items}
    assert status["D7-02 source_case_ids"] == "FAIL"  # 第三条缺 source
    assert status["D7-04 evaluation_k 放大"] == "FAIL"  # 2 < max(4)
    assert status["D7-03 派生比例"] == "FAIL"  # 第 3 条无来源 → 不允许静默通过
    assert status["D7-05 跨题并集嫌疑"] == "PASS"


def test_d7_duplicate_source_set_is_flagged(tmp_path):
    rows = [
        {
            "unit_id": "QA-D7-0001",
            "source_case_ids": ["QA-D1-0001", "QA-D2-0001"],
            "evaluation_k": 2,
        },
        {
            "unit_id": "QA-D7-0002",
            "source_case_ids": ["QA-D2-0001", "QA-D1-0001"],
            "evaluation_k": 2,
        },
    ]
    f = write_jsonl(tmp_path / "d7.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_d7(rep, f)
    assert {i.name: i.status for i in rep.items}["D7-05 跨题并集嫌疑"] == "FAIL"


# ---------------------------------------------------------------- D5 key_facts
def test_d5_count_and_presence_rules(tmp_path):
    rows = [
        {"unit_id": "QA-D5-0001", "question": "q1", "key_facts": ["a", "b", "c"]},
        {"unit_id": "QA-D5-0002", "question": "q2", "key_facts": ["a", "b"]},
        {"unit_id": "QA-D5-0003", "question": "q3"},
        {"unit_id": "QA-D5-0004", "question": "q4", "key_facts": ["a", "b", "c", "d", "e", "f"]},
    ]
    f = write_jsonl(tmp_path / "d5.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_d5(rep, f)
    status = {i.name: i.status for i in rep.items}
    assert status["D5-01 key_facts 存在"] == "FAIL"  # 0003 缺
    # 「3~5 是否硬门」未裁决（W5-11）→ 只报事实，不判 FAIL
    assert status["D5-02 条数 3~5（待口径）"] == "SKIP"
    assert "越界" in {i.name: i.detail for i in rep.items}["D5-02 条数 3~5（待口径）"]


def test_d5_leak_is_whole_fact_inside_question(tmp_path):
    """真实数据回归后的判据：整条要点被题面完整包含才算泄题。

    旧判据「题面的 20 字片段出现在要点里」会把正常出题误判——例如题面已给出规范全称
    「《北京市自然科学基金项目管理办法》」，答案要点复述该全称属于必然，不是泄题。
    """
    question = "员工年假天数如何计算？请依据公司人力资源管理制度中的具体条款逐一说明。"
    rows = [
        # 整条要点就是题面的子串 → 真泄题
        {
            "unit_id": "QA-D5-0001",
            "question": question,
            "key_facts": ["员工年假天数如何计算？", "3至5年7天", "5至10年10天"],
        },
        # 要点只是部分复用题面术语（正常出题）→ 不判泄题
        {
            "unit_id": "QA-D5-0002",
            "question": question,
            "key_facts": ["员工年假天数按司龄分档", "3至5年7天", "5至10年10天"],
        },
    ]
    f = write_jsonl(tmp_path / "d5.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_d5(rep, f)
    item = {i.name: i for i in rep.items}["D5-03 泄题（答案整条出现在题面）"]
    assert item.status == "FAIL"
    assert "QA-D5-0001" in item.detail
    assert "QA-D5-0002" not in item.detail


def test_d5_grain_and_redundancy_are_stats_not_verdicts(tmp_path):
    rows = [
        {
            "unit_id": "QA-D5-0001",
            "question": "q",
            "key_facts": [
                "免赔额一万元且赔付比例为百分之八十",
                "免赔额一万元且赔付比例为百分之八十",
                "其他要点",
            ],
        },
    ]
    f = write_jsonl(tmp_path / "d5.jsonl", rows)
    rep = static.Report("B-TEST")
    static.check_d5(rep, f)
    status = {i.name: i.status for i in rep.items}
    assert status["D5-04 粒度统计（待口径）"] == "SKIP"  # 未裁决的口径不做判定
    assert status["D5-05 冗余统计（待口径）"] == "SKIP"


def test_d5_trace_against_snapshot_dir(tmp_path):
    """真实 D5 批次的原文是 context_snapshots/{case}.snapshot.txt 目录，不是 corpus.jsonl。"""
    rows = [
        {
            "unit_id": "QAD5-0001",
            "key_facts": ["依据条款一", "依据条款二"],
            "metadata": {
                "key_fact_evidence": [
                    {"evidence_span": "条款一原文在此"},
                    {"evidence_span": "条款二原文在此"},
                ]
            },
        }
    ]
    f = write_jsonl(tmp_path / "d5.jsonl", rows)
    snaps = tmp_path / "context_snapshots"
    snaps.mkdir()
    (snaps / "QAD5-0001.snapshot.txt").write_text(
        "[PUBBJ-abc#c1]\n标题\n\n条款一原文在此，条款二原文在此。\n", encoding="utf-8"
    )
    rep = static.Report("B-TEST")
    static.check_d5(rep, f, snaps)
    item = {i.name: i for i in rep.items}["D5-06 可回指（硬性 100%）"]
    assert item.status == "PASS"
    assert "2/2" in item.detail


def test_d5_real_batch_lacks_difficulty_falls_back(tmp_path):
    """真实 D5 批次没有 difficulty 字段，必须能用结构性维度分层。"""
    rows = [
        {"unit_id": "QA-D5-0001", "question": "q？", "key_facts": ["a", "b", "c"]},
        {"unit_id": "QA-D5-0002", "question": "q？", "key_facts": ["a", "b", "c", "d"]},
        {"unit_id": "QA-D5-0003", "question": "a？b？c？d？", "key_facts": ["a"] * 6},
        {"unit_id": "QA-D5-0004", "question": "a？b？", "key_facts": ["a"] * 7},
    ]
    src = write_jsonl(tmp_path / "d5.jsonl", rows)
    out = tmp_path / "o"
    assert (
        d1.main(
            [
                "--input",
                str(src),
                "--dataset",
                "QA-D5",
                "--out",
                str(out),
                "--stratify-by",
                "key_facts_count",
            ]
        )
        == 0
    )
    plan = json.loads((out / "sample_plan.json").read_text(encoding="utf-8"))
    strata = {x["stratum"] for x in plan["strata"]}
    assert "unknown" not in strata
    assert {"3", "4", "6+"} <= strata
