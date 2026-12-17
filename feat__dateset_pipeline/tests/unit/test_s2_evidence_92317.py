"""92317 双任务查证回归：B20 消费证据（乱序+16token 重复）与 S4 摘要核查（自指声明）。零模型调用。"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PKG1 = REPO / "data/h02_h03_handoff/b20_consumption_evidence_20261116"
PKG2 = REPO / "data/s3_handover/s4_supplement_20261116"
R3 = REPO / "data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107_r3.json"


def _sh(args: list[str]) -> bytes:
    return subprocess.run(args, capture_output=True, cwd=REPO, check=True).stdout


# ===== 任务一：B20 =====


# ① 乱序与 16 token 重复结论在册且证据自洽
def test_b20_order_overlap_findings() -> None:
    f = json.loads((PKG1 / "order_overlap_findings.json").read_text(encoding="utf-8"))
    assert f["consumption_order"] == ["c203", "c204", "c206", "c205"]
    assert "p1前窗→p2→p1尾窗" in f["order_semantics"]["verdict"]
    assert "收窄" in f["order_semantics"]["verdict"]  # 原通过结论收窄在册
    ov = f["overlap"]
    assert ov["c204_token_range"] == [0, 64] and ov["c205_token_range"] == [48, 73]
    assert ov["token_overlap"] == 16  # 16 token 区间重叠
    assert ov["second_at_prompt"][0] > ov["first_at_prompt"][0]  # 重叠文本出现两次
    # 重叠文本两次出现位置可由渲染文本复算
    p1 = (PKG1 / "renders/SEED-000001_rebuilt.txt").read_text(encoding="utf-8")
    s0, s1 = (
        p1.find(ov["overlap_text"]),
        p1.find(ov["overlap_text"], p1.find(ov["overlap_text"]) + 1),
    )
    assert [s0, s1] == [ov["first_at_prompt"][0], ov["second_at_prompt"][0]]


# ② 重建渲染：非历史原件声明 + 与 90687 运行时登记字符数一致佐证
def test_b20_rebuild_declared_not_original() -> None:
    cb = json.loads((PKG1 / "config_budget.json").read_text(encoding="utf-8"))
    assert (
        "非历史运行时保存原件" in cb["rebuilt_not_original"]
        or "非历史原件" in cb["rebuilt_not_original"]
    )
    assert cb["per_seed"]["SEED-000001"]["prompt_chars_actual"] == 1860
    assert cb["per_seed"]["SEED-000002"]["prompt_chars_actual"] == 1210
    for sid, declared in (("SEED-000001", 1860), ("SEED-000002", 1210)):
        text = (PKG1 / f"renders/{sid}_rebuilt.txt").read_text(encoding="utf-8")
        assert len(text) == declared  # 与 90687 登记一致
    assert "无任何省略" in cb["no_truncation_basis"]  # 未截断依据


# ③ 证据映射：计数单位明确；span 均单 chunk 定位；跨窗规则在册
def test_b20_evidence_map() -> None:
    m = json.loads((PKG1 / "evidence_map.json").read_text(encoding="utf-8"))
    assert "Unicode code point" in m["counting_unit"] and "左闭右开" in m["counting_unit"]
    assert "禁止伪造单 chunk 偏移" in m["cross_window_rule"]
    for sid in ("SEED-000001", "SEED-000002"):
        spans = [
            q
            for s in [m["seeds"][sid]]
            for q in s["questions"]
            if q["answer_type"] in ("span", "multi-span")
        ]
        assert spans and all(
            q.get("locations") and "prompt_offset" in q["locations"][0] for q in spans
        )
    # 修订样例：自然段序 + 重叠去重
    r = json.loads((PKG1 / "revision_sample.json").read_text(encoding="utf-8"))
    assert r["revised_consumption_order"] == ["c204", "c205", "c206", "c203"]
    assert r["dedup_overlap_tokens"] == [48, 64]
    # 历史报告零改动（git 断言：报告文件仅追加不修改）
    status = (
        _sh(
            [
                "git",
                "status",
                "--porcelain",
                "--",
                "data/h02_h03_handoff/B20_S2_consumption_check_20261112.md",
            ]
        )
        .decode()
        .strip()
    )
    assert status == "", status


# ===== 任务二：S4 摘要核查 =====


# ④ 两摘要对象查证：f430d42e=725c882 字节；a165a044=自指不可复原（8 口径在册）
def test_digest_investigation() -> None:
    inv = json.loads((PKG2 / "digest_investigation.json").read_text(encoding="utf-8"))
    f = inv["f430d42e"]
    assert f["value"].startswith("f430d42e")
    # 复算：725c882 树中 r2 文件字节
    raw = _sh(
        ["git", "show", "725c882:data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107_r2.json"]
    )
    assert hashlib.sha256(raw).hexdigest() == f["value"]
    # 包内导出副本与 725c882 字节一致
    exported = (PKG2 / "from_725c882/QA-D1_B-2026-11-02_demo_20261107_r2.json").read_bytes()
    assert exported == raw
    a = inv["a165a044"]
    assert a["value"].startswith("a165a044")
    # 92323 收窄：无计算约定/来源无法复原；不得残留"数学不可能/中间序列化态"断言
    assert "没有可复现的计算约定" in a["object"]
    assert len(a["recomputation_attempts"]) >= 8
    assert "计算来源无法复原" in a["recomputation_attempts"]["结论"]
    assert "不作断定" in a["recomputation_attempts"]["结论"]
    blob_a = json.dumps(a, ensure_ascii=False)
    # 撤回声明允许引用旧措辞，但必须以"撤回"语境出现（非作为有效断言残留）
    import re

    for phrase in ("数学上不可能", "中间序列化态"):
        for m in re.finditer(phrase, blob_a):
            ctx = blob_a[max(0, m.start() - 30) : m.end() + 30]
            assert any(k in ctx for k in ("撤回", "假设", "不作断定")), phrase  # 撤回/假设语境
    assert "两值不合并" in a["disposition"]
    # r2 文件内部确有该声明字段（对象定位可复核）
    r2 = json.loads(raw)
    assert (
        r2["source_manifest"]["delivery_record"]["package_versions"]["v1_r2"]["sha256"]
        == a["value"]
    )


# ⑤ r3 修订版：更正自指声明、保留原声明值、内容零改动断言
def test_r3_revision() -> None:
    r3 = json.loads(R3.read_text(encoding="utf-8"))
    r2 = json.loads(
        _sh(
            [
                "git",
                "show",
                "725c882:data/s3_handover/s4_demo/QA-D1_B-2026-11-02_demo_20261107_r2.json",
            ]
        )
    )
    v = r3["source_manifest"]["delivery_record"]["package_versions"]
    assert v["v1_r2"]["r2_original_file_sha256"].startswith("f430d42e")  # 仅标 r2 原件
    assert v["v1_r2"]["sha256_original_claim"].startswith("a165a044")  # 原声明保留未抹除
    assert "仅标 r2 原件" in v["v1_r2"]["claim_note"]  # 不得作 r3 摘要
    assert "没有可复现的计算约定" in v["v1_r2"]["claim_note"]
    assert "外部 manifest" in v["v1_r3"]["final_digest_registration"]  # r3 摘要在外部
    # r3 内部不声明自身摘要
    blob3 = json.dumps(v["v1_r3"], ensure_ascii=False)
    assert "d7e07c0e" not in blob3
    assert "v1_r3" in v
    # units/s3_report/checksums/warnings 零改动
    for key in ("units", "s3_report", "checksums", "warnings", "source_revision"):
        assert r3[key] == r2[key], key
    assert [u["unit_id"] for u in r3["units"]] == [u["unit_id"] for u in r2["units"]]  # 7 题零修改


# ⑥ T0 五集数量表：分层口径、不把测试标正式、未知待确认
def test_t0_counts() -> None:
    t0 = json.loads((PKG2 / "t0_dataset_counts.json").read_text(encoding="utf-8"))
    assert len(t0["datasets"]) == 5
    assert {d["dataset"][:5] for d in t0["datasets"]} == {
        "QA-D1",
        "QA-D2",
        "QA-D3",
        "QA-D4",
        "QA-D5",
    }
    assert all(d["formal_deliverable"] == 0 for d in t0["datasets"])
    # 92323：撤回对外合计"21 题"；D2/D3 题号化并注明口径
    assert t0["totals"]["aggregate_reported"] is None
    assert "21" in t0["totals"]["aggregate_note"] and "撤回" in t0["totals"]["aggregate_note"]
    assert t0["totals"]["formal_deliverable"] == 0
    by = {d["dataset"][:5]: d for d in t0["datasets"]}
    d2 = [c["case_id"] for c in by["QA-D2"]["candidates_detail"]]
    assert d2 == ["QAD2-0001", "QAD2-0002", "QAD2-0003"]
    assert "待核清" in by["QA-D2"]["count_status"]
    d3 = [c["case_id"] for c in by["QA-D3"]["candidates_detail"]]
    assert d3 == ["QAD3-0001", "QAD3-0002", "QAD3-0003", "QAD3-0010", "QAD3-0013"]
    d3_blob = json.dumps(by["QA-D3"]["candidates_detail"], ensure_ascii=False)
    assert "撞号" in d3_blob and "id_collision_registry" in d3_blob  # 0013 修订口径在册
    assert "不将测试题改标正式" in t0["totals"]["caveat"]
    assert any("待确认" in d["s3_diagnostic"] for d in t0["datasets"])  # 未知项如实标注
    # 92397 收口：不完整历史索引，暂不用于对外统计；后续按统一清单生成
    assert "不完整历史索引" in t0["index_status"] and "暂不用于对外统计" in t0["index_status"]
    assert "case_id" in t0["future_reporting_rule"] and "修订链" in t0["future_reporting_rule"]
    assert "避免手工挑目录计数" in t0["future_reporting_rule"]


# ⑦ 两包 MANIFEST 全文件 SHA256 复算一致（包源=仓库副本）
@pytest.mark.parametrize("pkg_dir", [PKG1, PKG2])
def test_package_manifests(pkg_dir: Path) -> None:
    m = json.loads((pkg_dir / "MANIFEST.json").read_text(encoding="utf-8"))
    for f in m["files"]:
        p = pkg_dir / f["path"]
        assert hashlib.sha256(p.read_bytes()).hexdigest() == f["sha256"], f["path"]


# ⑧ 外部 MANIFEST 双登记：r2 原件与 r3 最终文件分别登记且互不冒用（92323）
def test_external_digests_dual_registration() -> None:
    m = json.loads((PKG2 / "MANIFEST.json").read_text(encoding="utf-8"))
    ed = m["external_digests"]
    r2 = ed["r2_original_file_sha256"]
    r3 = ed["r3_final_file_sha256"]
    assert r2["value"].startswith("f430d42e") and "仅此对象" in r2["object"]
    assert r2["value"] != r3["value"]  # 两者不同对象不得同值
    # r3 摘要与其最终文件字节一致（复算）
    import hashlib as _h

    r3_file = PKG2 / "r3_revision/QA-D1_B-2026-11-02_demo_20261107_r3.json"
    assert _h.sha256(r3_file.read_bytes()).hexdigest() == r3["value"]
    assert _h.sha256(R3.read_bytes()).hexdigest() == r3["value"]  # 仓库 r3 同字节
