"""95978-①：0004 历史摘要异常收口校验。

身份检查不得默认放过不一致——以 customer-private/digest_closeout_95978 的
逐项对象记录为唯一依据，对三族算法的 15 个登记 hash + 5 条 /2 独立身份
+ 李悦绑定原包字节逐条复算；任一不符即失败，无 unit_id 级豁免、
无默认通过路径。历史材料不在本环境时 skip（不伪造通过）。"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.revision_pack import (  # noqa: E402
    DIGEST_ALGO_VERSION,
    DIGEST_ALGO_VERSION_V1,
    digest_spec_sha256,
    digest_spec_sha256_v1,
)

_ROOT = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
_CLOSEOUT = _ROOT / "customer-private/digest_closeout_95978/digest_closeout_95978.json"
_FINAL = _ROOT / "customer-private/revision_final_95945/revision_final_95945.json"


def _legacy(obj: dict) -> str:
    """legacy_no_revision_95930：与 /1 同 dumps 参数，对象无 unit_revision 字段。"""
    canonical = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _recompute(reg: dict) -> str:
    fam = reg["algorithm_family"]
    obj = reg["object"]
    if fam == "legacy_no_revision_95930":
        return _legacy(obj)
    if fam == DIGEST_ALGO_VERSION_V1:
        return digest_spec_sha256_v1(
            unit_id=obj["unit_id"],
            unit_revision=obj["unit_revision"],
            question=obj["question"],
            gold_doc_ids=obj["gold_doc_ids"],
            answer_points=obj["answer_points"],
            gold_spans=obj["gold_spans"],
        )
    raise AssertionError(f"未知算法族：{fam}")


def _load() -> dict:
    import pytest

    if not _CLOSEOUT.exists() or not _FINAL.exists():
        pytest.skip("收口记录或历史修订材料不在本环境")
    return json.loads(_CLOSEOUT.read_text(encoding="utf-8"))


def test_registered_hashes_recompute_exactly() -> None:
    """15 个登记 hash 按记录对象逐条复算——严格相等，无豁免。"""
    rec = _load()
    total = 0
    for uid, regs in rec["registered_hash_closeout"].items():
        for name, reg in regs.items():
            assert reg["recompute_verified"] is True
            assert _recompute(reg) == reg["hash"], f"{uid}/{name} 登记值与记录对象复算不符"
            total += 1
    assert total == 15
    verified = {
        reg["hash"] for regs in rec["registered_hash_closeout"].values() for reg in regs.values()
    }
    listed = [e for e in rec["unreproducible_hashes"]]
    listed_hashes = {e["hash"] for e in listed}
    # 可复现/不可复现互补，不允许既未验证又未标注的默认通过
    assert not (listed_hashes & verified), "同一 hash 不得既可复现又标不可复现"
    assert all(e.get("reason") for e in listed), "不可复现项须给出原因（不宣称可验证）"
    assert listed_hashes == set(), "本轮收口结论为全部复现——如出现不可复现项须显式更新记录"


def test_0004_anomaly_characterized() -> None:
    """0004 三处登记值互异但均可复现；两处 legacy 计算输入不同是异常根因。"""
    rec = _load()
    u4 = rec["registered_hash_closeout"]["QAD1-0004"]
    c2, ic, f1 = (u4["candidates_r2_95930"], u4["identity_check_95930"], u4["final_95945_v1"])
    assert len({c2["hash"], ic["hash"], f1["hash"]}) == 3
    # candidates_r2：question 缺省 None + 补绑后 4 spans；identity_check：原题面 + r1 单 span
    assert c2["object"]["question"] is None
    assert ic["object"]["question"], "identity_check 形态应绑定原题面"
    assert len(c2["object"]["gold_spans"]) == 4 and len(ic["object"]["gold_spans"]) == 1
    # final /1：统一入口可复算，但 question=None（身份弱点，由 /2 记录修正）
    assert f1["object"]["question"] is None and f1["object"]["unit_revision"] == "r3"
    # 其它四题 95930 两处登记值一致且绑定原题面（仅 0004 不一致）
    for uid, regs in rec["registered_hash_closeout"].items():
        if uid == "QAD1-0004":
            continue
        assert regs["candidates_r2_95930"]["hash"] == regs["identity_check_95930"]["hash"], uid
        assert regs["candidates_r2_95930"]["object"]["question"], f"{uid} 应绑定原题面"


def test_identity_rerecord_v2_and_mapping() -> None:
    """/2 独立身份：按记录输入复算相等；旧→新映射完整且绑定相同内容。"""
    rec = _load()
    rows = rec["identity_rerecord"]
    assert len(rows) == 5
    final_by = {r["unit_id"]: r for r in json.loads(_FINAL.read_text(encoding="utf-8"))}
    for row in rows:
        i = row["inputs"]
        d2 = digest_spec_sha256(
            unit_id=i["unit_id"],
            unit_revision=i["unit_revision"],
            question=i["question"],
            gold_doc_ids=i["gold_doc_ids"],
            answer_points=i["answer_points"],
            gold_spans=i["gold_spans"],
            paraphrases=i["paraphrases"],
        )
        assert d2 == row["new_digest"] and row["new_digest_algo"] == DIGEST_ALGO_VERSION
        # 内容差异核对：facts/spans 与李悦审阅的 final 内容逐项一致（未改动内容）
        f = final_by[row["unit_id"]]
        assert i["answer_points"] == f["new_facts"], row["unit_id"]
        assert i["gold_spans"] == f["new_gold_spans"], row["unit_id"]
        assert i["unit_revision"] == f["unit_revision"]
        # 题面显式绑定（修正 /1 的 None 弱点）；paraphrases 纳入
        assert i["question"], f"{row['unit_id']} /2 身份必须绑定题面"
        assert isinstance(i["paraphrases"], list)
        # 旧 hash 映射三处齐全，final /1 与原登记一致
        oh = row["old_hashes"]
        assert set(oh) == {"final_95945_v1", "candidates_r2_95930", "identity_check_95930"}
        assert oh["final_95945_v1"] == f["revision_content_sha256"]
        assert row["new_digest"] != oh["final_95945_v1"], "/2 应与 /1 可区分"


def test_liyue_binding_and_packages_unchanged() -> None:
    """李悦审阅结论绑定原包（诊断接受，不标 PASS）；已发材料原字节不改。"""
    rec = _load()
    b = rec["liyue_review_binding"]
    assert b["formal_pass"] is False and b["validation_id"] is None
    assert "诊断接受" in b["conclusion"]
    assert len(b["units"]) == 5 and set(b["revisions"]) == set(b["units"])
    assert b["package_sha256"].startswith("c5d6bd33")
    assert b["package_sha256"] == rec["preserved_materials"][0]["sha256"]
    for pm in rec["preserved_materials"]:
        p = _ROOT / pm["path"].removeprefix("受控根/")
        if not p.exists():
            continue
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        assert h == pm["sha256"], f"已发材料字节已变：{pm['path']}"
