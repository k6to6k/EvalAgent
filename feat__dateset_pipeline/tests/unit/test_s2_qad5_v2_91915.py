"""D5 材料针对性版本修订 v2 回归（需求 91915，按附件审核报告）：零模型调用。

校验：四项内容修正（年序/覆盖范围/培训占比/线上范围/报销范围）；新增事实
原子化三态判定（撤回 S2『相矛盾』表述）；遗漏版本登记缺失 key_facts 且不标
忠实性失败；改写覆盖对照在位；版本链与题号映射（别名不当新题号）；旧版
samples.jsonl 与 run 产物零改动；S3 报告归档且注明未提交状态。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SDIR = REPO / "data/s2_integration/qad5_offline_samples_20261115"
V2 = SDIR / "samples_v2.jsonl"
MANIFEST = SDIR / "v2_revision_manifest.json"
OLD = SDIR / "samples.jsonl"
S3_ARCHIVE = REPO / "data/s3_handover/validator_materials/D5_原型内容审核_21d1aa0.md"

from openkb_eval.datasets.builder.s2_generate.qad5 import (  # noqa: E402
    D5SampleMaterial,
    load_samples,
    validate_d5_sample,
)


def _v2() -> list[D5SampleMaterial]:
    return load_samples(V2)


def _old() -> list[D5SampleMaterial]:
    return load_samples(OLD)


# ① v2 材料通过（版本感知）校验；版本链关联原题与版本
def test_v2_valid_and_version_chain() -> None:
    mats = _v2()
    assert len(mats) == 3
    for m in mats:
        assert validate_d5_sample(m) == []
        assert m.revision_of["version"] == "v2"
        assert m.revision_of["base_file"] == "samples.jsonl"
        assert m.revision_of["base_commit"] == "21d1aa0"
        assert m.revision_of["revised_by_demand"] == 91915
        assert m.paraphrase_coverage  # 修订版强制覆盖对照
    # 旧版仍通过旧口径校验（未被新规则误拒，原样保留）
    for m in _old():
        assert validate_d5_sample(m) == []


# ② 四项内容修正落地（对照审核建议 2/3/4/5）
def test_four_content_fixes() -> None:
    by = {m.sample_id: m for m in _v2()}
    # 年序（建议2）：改写不再含『入职第 N 年』，含『已入职满/已满』
    s2_paras = by["QAD5-S2"].paraphrases
    assert all("第二年" not in p and "第六年" not in p for p in s2_paras)
    assert any("已入职满两年" in p or "已满两年" in p for p in s2_paras)
    # 覆盖范围（建议2）：改写问使用期限，不问『用不完怎么办』
    assert all("用不完" not in p for p in s2_paras)
    assert any("使用完毕" in p or "使用期限" in p for p in s2_paras)
    # 培训占比（建议3）：改写不再含『占比』，含『学时下限』
    s3_paras = by["QAD5-S3"].paraphrases
    assert all("占比" not in p for p in s3_paras)
    assert any("学时下限" in p for p in s3_paras)
    # 线上范围（建议4）：题面明确条件口径，不问『如何计入』开放范围
    q3 = by["QAD5-S3"].question
    assert "满足什么条件后才可计入" in q3 and "如何计入" not in q3
    # 报销范围（建议5）：题面明确非差旅
    assert "非差旅" in by["QAD5-S1"].question
    assert "非差旅" in by["QAD5-S1"].gold_answer_draft


# ③ 新增事实原子化：三态枚举逐条判定；S2『相矛盾』撤回为证据未覆盖
def test_atomic_assessments() -> None:
    by = {m.sample_id: m for m in _v2()}
    atoms = {}
    for sid, m in by.items():
        unsup = next(d for d in m.answer_drafts if d["variant"] == "unsupported_fact")
        assert unsup["variant"] == "unsupported_fact"  # 变体类型保留，与语义标签分开
        assert unsup["expected_label"] == "pending_review"  # 语义标签仍待审
        atoms[sid] = unsup["atomic_assessments"]
        for a in atoms[sid]:
            assert a["relation"] in ("supported", "contradicted", "insufficient_evidence")
            assert a["statement"] and a["basis"]
    # S1：免审批=矛盾；直接支付=证据未覆盖（分开记录）
    s1_rel = {a["statement"]: a["relation"] for a in atoms["QAD5-S1"]}
    assert s1_rel["报销金额低于一百元的可免于审批"] == "contradicted"
    assert s1_rel["免审批后可直接支付"] == "insufficient_evidence"
    # S2：撤回『与原文相矛盾』→ 两条均证据未覆盖（撤回登记须在案；引用旧措辞仅限撤回说明）
    assert all(a["relation"] == "insufficient_evidence" for a in atoms["QAD5-S2"])
    blob2 = json.dumps(by["QAD5-S2"].answer_drafts, ensure_ascii=False)
    assert "撤回" in blob2 and "更正为证据未覆盖" in blob2

    # 当前判定字段中不得出现 contradicted（旧判定已撤回）
    assert '"relation": "contradicted"' not in blob2
    # S3：扣绩效=证据未覆盖（不得评优与扣工资可并存）
    assert atoms["QAD5-S3"][0]["relation"] == "insufficient_evidence"


# ④ 遗漏版本：登记缺失 key_facts 事实文本；不标忠实性失败
def test_missing_records_key_facts_not_faithfulness() -> None:
    for m in _v2():
        miss = next(d for d in m.answer_drafts if d["variant"] == "missing_key_fact")
        assert miss["missing_key_facts"]  # 事实文本登记
        idx = miss["missing_fact_index"]
        assert m.key_facts[idx]["fact"] in miss["missing_key_facts"]  # 与索引一致
        blob = json.dumps(miss, ensure_ascii=False)
        assert "忠实性失败" not in blob and "faithfulness" not in blob
        assert "覆盖度" in miss["note"]  # 覆盖度口径


# ⑤ 题号映射与版本留存：别名不当新题号；旧版零改动（git 断言）
def test_alias_mapping_and_old_untouched() -> None:
    man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert man["case_id_alias_mapping"]["QAD5-S1"] == "QAD5-0001"
    assert man["case_id_alias_mapping"]["QAD5-S2"] == "QAD5-0002"
    assert man["case_id_alias_mapping"]["QAD5-S3"] == "QAD5-0003"
    assert "别名不是新题号" in man["case_id_alias_mapping"]["note"]
    assert len(man["revisions"]) == 7 and {r["id"] for r in man["revisions"]} == {
        "R1-年序",
        "R2-覆盖范围",
        "R3-培训占比",
        "R4-线上范围",
        "R5-报销范围",
        "R6-原子化",
        "R7-遗漏口径",
    }
    status = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "data/s2_integration/qad5_offline_samples_20261115/samples.jsonl",
            "data/s2_integration/qad5_offline_run_20261115",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status == "", status  # 旧版材料与 run 零改动


# ⑥ S3 报告归档：原样副本在库；注明尚未在 S3 仓库提交，不代操作 hs3
def test_s3_report_archived_with_status_note() -> None:
    assert S3_ARCHIVE.exists()
    archived = S3_ARCHIVE.read_text(encoding="utf-8")
    assert "D5 离线原型内容审核" in archived and "21d1aa0" in archived
    man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    note = man["review_source"]["commit_status"]
    assert "尚未在 S3 仓库提交" in note and "hs3" in note
    assert "不代 S3 操作" in note and "提交号待 S3 回传" in note
