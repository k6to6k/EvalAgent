"""97570：最终导出内容回归——两题（QAD1-0014/0018）r3 经统一导出入口验证。

- 96642 r2 截断模式：span 止于『应当』/『高等学校，』（最后一条答案要点的支撑
  文本缺失）——span_must_cover 守卫在此拒绝；
- 96655 占位题面模式：effective_question=『…修订题面』展示标签——占位守卫拒绝，
  且该摘要与 canonical 复算不一致；
- 0014 r3：span 补齐至『…应当免费为旅客挂失补办车票。』+ 改写错字
  『丢失落实名制车票』→『遗失实名制车票』（禁用串守卫）；
- 0018 r3：span 补齐『前3年每年一般按应届本科毕业生数的1%确定。』；
- 序列化守卫：dumps→loads→dumps 字节一致——答案必要证据不因序列化或展示
  处理丢失；语义判断无法自动证明的（题意不变）保留人工检查。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.revision_export import (  # noqa: E402
    ExportUnit,
    build_export,
    cross_check_coverage_digests,
)
from openkb_eval.datasets.builder.s2_generate.revision_pack import (  # noqa: E402
    digest_spec_sha256,
)

#: 源文片段（customer-private/gen_run/batch_input_96257 语料原文，单行扁平形态）
SRC_MO = (
    "# 铁路旅客车票实名制管理办法 铁路旅客车票实名制管理办法 （中华人民共和国交通运输部令2022年第39号）"
    " 第十五条 旅客遗失实名制车票的，铁路运输企业经核实旅客身份信息及购票信息后，"
    "应当免费为旅客挂失补办车票。"
)
SRC_ED = (
    "第十二条 教育部按照以下原则确定高等学校推免生名额： (一)教育部批准设立研究生院的高等学校"
    "一般按应届本科毕业生数的15%左右确定。 (二)未设立研究生院的“211工程”建设高等学校"
    "一般按应届本科毕业生数的5%左右确定。 (三)其他高等学校一般按应届本科毕业生数的2%确定，"
    "其中初次开展推荐工作的高等学校，前3年每年一般按应届本科毕业生数的1%确定。"
)
SOURCE_TEXTS = {
    "insurance-8735c48cc7605232da21a859": SRC_MO,
    "insurance-289f4c2d43e34bc7fa190033": SRC_ED,
}

EXPECTATIONS = {
    "QAD1-0014": {
        "span_must_cover": ["应当免费为旅客挂失补办车票"],
        "banned_strings": ["丢失落实名制车票"],
    },
    "QAD1-0018": {"span_must_cover": ["前3年每年一般按应届本科毕业生数的1%确定"]},
}

R3_Q14 = "根据交通运输部令2022年第39号《铁路旅客车票实名制管理办法》（自2023年1月1日起施行）第十五条，旅客遗失实名制车票的，铁路运输企业在什么条件下应如何处理？"
R3_P14 = [
    "按交通运输部令2022年第39号（2023年1月1日起施行）第十五条规定，旅客遗失实名制车票后铁路运输企业应如何处理？",
    "依据2023年1月1日起施行的《铁路旅客车票实名制管理办法》（交通运输部令2022年第39号），车票遗失时挂失补办的前提和处理方式是什么？",
    "根据交通运输部令2022年第39号《铁路旅客车票实名制管理办法》第十五条，旅客遗失实名制车票，铁路运输企业核实什么信息后应免费补办？",
]
R3_F14 = [
    "铁路运输企业经核实旅客身份信息及购票信息后（前提条件）",
    "应当免费为旅客挂失补办车票（处理方式）",
]
R3_S14 = [
    "旅客遗失实名制车票的，铁路运输企业经核实旅客身份信息及购票信息后，应当免费为旅客挂失补办车票。"
]

R3_Q18 = "根据教育部教学[2006]14号印发的《全国普通高等学校推荐优秀应届本科毕业生免试攻读硕士学位研究生工作管理办法（试行）》第十二条，第（一）项所称教育部批准设立研究生院的高等学校与第（三）项所称其他高校的推免生名额，分别按应届本科毕业生数的什么比例确定？"
R3_P18 = [
    "依据教学[2006]14号文件第十二条第（一）项与第（三）项，设立研究生院高校和该条所称其他高校的名额比例分别是多少？",
    "按教育部教学[2006]14号（试行办法）第十二条：第（一）项高校与第（三）项其他高校的推免生名额比例各为何？",
    "教学[2006]14号第十二条中，第（三）项所称其他高校（非第（二）项211高校）的名额比例与第（一）项高校相比如何？",
]
R3_F18 = [
    "第（一）项：教育部批准设立研究生院的高等学校一般按应届本科毕业生数的15%左右确定",
    "第（三）项：其他高等学校（该条所称其他高校，不含第（二）项211高校）一般按应届本科毕业生数的2%确定",
    "初次开展推荐工作的高等学校，前3年每年一般按应届本科毕业生数的1%确定",
]
R3_S18 = [
    "教育部批准设立研究生院的高等学校一般按应届本科毕业生数的15%左右确定。 (二)未设立研究生院的"
    "“211工程”建设高等学校一般按应届本科毕业生数的5%左右确定。 (三)其他高等学校一般按应届本科"
    "毕业生数的2%确定，其中初次开展推荐工作的高等学校，前3年每年一般按应届本科毕业生数的1%确定。"
]


def _r3_units() -> list[ExportUnit]:
    return [
        ExportUnit(
            case_id="QAD1-0014",
            unit_revision="r3",
            question=R3_Q14,
            paraphrases=R3_P14,
            answer_points=R3_F14,
            gold_spans=R3_S14,
            gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
            origin_run_id="run-96423-MO-N1",
            source_batch_id="B-2026-11-28_mobility",
            task_domain="mobility_private",
            prompt_fingerprint="564dc64ee2431d4e…",
            lineage={
                "prior_revision": "r2",
                "prior_digest": "eda47b847e4fce0c15f97a6424362e9da4ff7fac9aa0279c6657500b8eedfe4d",
            },
        ),
        ExportUnit(
            case_id="QAD1-0018",
            unit_revision="r3",
            question=R3_Q18,
            paraphrases=R3_P18,
            answer_points=R3_F18,
            gold_spans=R3_S18,
            gold_doc_ids=["insurance-289f4c2d43e34bc7fa190033"],
            origin_run_id="run-96447-ED-N2",
            source_batch_id="B-2026-11-27_education",
            task_domain="education_private",
            prompt_fingerprint="395a873a8548bd13…",
            lineage={
                "prior_revision": "r2",
                "prior_digest": "cf9f943412f3829a2805b508c2044738f4ad32bd3a0375a3f565987c48fee87b",
            },
        ),
    ]


def test_r2_truncated_spans_rejected() -> None:
    """96642 r2 模式：最后一条要点的支撑文本缺失——span_must_cover 拒绝。"""
    r2_s14 = ["旅客遗失实名制车票的，铁路运输企业经核实旅客身份信息及购票信息后，应当"]
    r2_s18 = [
        "教育部批准设立研究生院的高等学校一般按应届本科毕业生数的15%左右确定。 (二)未设立研究生院的"
        "“211工程”建设高等学校一般按应届本科毕业生数的5%左右确定。 (三)其他高等学校一般按应届本科"
        "毕业生数的2%确定，其中初次开展推荐工作的高等学校，"
    ]
    units = [
        ExportUnit(
            case_id="QAD1-0014",
            unit_revision="r2",
            question=R3_Q14,
            paraphrases=R3_P14,
            answer_points=R3_F14,
            gold_spans=r2_s14,
            gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
        ),
        ExportUnit(
            case_id="QAD1-0018",
            unit_revision="r2",
            question=R3_Q18,
            paraphrases=R3_P18,
            answer_points=R3_F18,
            gold_spans=r2_s18,
            gold_doc_ids=["insurance-289f4c2d43e34bc7fa190033"],
        ),
    ]
    out = build_export(units, source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    checks = {i["check"] for i in out["deterministic_issues"]}
    assert "span_must_cover_missing" in checks, out["deterministic_issues"]
    assert {i["unit"] for i in out["deterministic_issues"]} == {"QAD1-0014", "QAD1-0018"}


def test_placeholder_question_rejected_and_digest_differs() -> None:
    """96655 模式：占位题面被占位守卫拒绝；其摘要 ≠ canonical 复算。"""
    units = [
        ExportUnit(
            case_id="QAD1-0014",
            unit_revision="r2",
            question="96642 r2 修订题面",
            paraphrases=R3_P14,
            answer_points=R3_F14,
            gold_spans=R3_S14,
            gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
        ),
    ]
    out = build_export(units, source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    checks = {i["check"] for i in out["deterministic_issues"]}
    assert "question_placeholder_or_empty" in checks
    real = digest_spec_sha256(
        unit_id="QAD1-0014",
        unit_revision="r2",
        question=R3_Q14,
        gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
        answer_points=R3_F14,
        gold_spans=R3_S14,
        paraphrases=R3_P14,
    )
    assert out["identity"][0]["revision_content_sha256"] != real


def test_banned_typo_rejected() -> None:
    units = [
        ExportUnit(
            case_id="QAD1-0014",
            unit_revision="r2",
            question=R3_Q14,
            paraphrases=R3_P14[:2]
            + [
                "根据交通运输部令2022年第39号《铁路旅客车票实名制管理办法》第十五条，旅客丢失落实名制车票，铁路运输企业核实什么信息后应免费补办？"
            ],
            answer_points=R3_F14,
            gold_spans=R3_S14,
            gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
        ),
    ]
    out = build_export(units, source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    assert any(i["check"] == "banned_string_present" for i in out["deterministic_issues"])


def test_r3_passes_all_guards_and_digest_stable() -> None:
    out = build_export(_r3_units(), source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    assert out["deterministic_issues"] == [], out["deterministic_issues"]
    assert all(row["mode"] == "recompute" for row in out["identity"])
    # 独立复算一致（同一 canonical 入口，摘要可复算）
    for row, unit in zip(out["identity"], _r3_units(), strict=True):
        assert row["revision_content_sha256"] == digest_spec_sha256(
            unit_id=unit.case_id,
            unit_revision=unit.unit_revision,
            question=unit.question,
            gold_doc_ids=unit.gold_doc_ids,
            answer_points=unit.answer_points,
            gold_spans=unit.gold_spans,
            paraphrases=unit.paraphrases,
        )
    # 覆盖表题面=真实题面（非占位）
    assert all("修订题面" not in row["effective_question"] for row in out["coverage"])
    # 关联索引携带血缘
    assert out["linkage"][0]["origin_run_id"] == "run-96423-MO-N1"
    assert out["identity"][0]["lineage"]["prior_revision"] == "r2"


def test_serialization_roundtrip_preserves_content() -> None:
    out = build_export(_r3_units(), source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    once = json.dumps(out, ensure_ascii=False, sort_keys=True, allow_nan=False)
    twice = json.dumps(json.loads(once), ensure_ascii=False, sort_keys=True, allow_nan=False)
    assert once == twice
    # 全部 r3 spans 在导出对象中逐字节保留（无展示截断）
    for unit in _r3_units():
        blob = once
        for s in unit.gold_spans:
            assert s in blob


def test_reference_rows_untouched_and_cross_check() -> None:
    ref = ExportUnit(
        case_id="QAD1-0015",
        unit_revision="r1",
        question="",
        paraphrases=[],
        answer_points=[],
        gold_spans=[],
        gold_doc_ids=[],
        mode="reference",
        reference_digest="b84779cf6d6fb1b8f1317715b2d87fb1beae9a2c19d9013020f691b0db912916",
        reference_source="96474_original_case_and_facts",
    )
    out = build_export([*_r3_units(), ref], source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    assert out["deterministic_issues"] == []
    assert out["identity"][2]["revision_content_sha256"] == ref.reference_digest
    assert out["identity"][2]["mode"] == "reference"
    # 打包前交叉核对：一致无差异；篡改即拦截
    authoritative = {r["case_id"]: r["revision_content_sha256"] for r in out["identity"]}
    assert cross_check_coverage_digests(out, authoritative) == []
    tampered = dict(authoritative)
    tampered["QAD1-0015"] = "0" * 64
    problems = cross_check_coverage_digests(out, tampered)
    assert problems and problems[0]["check"] == "digest_mismatch_vs_authoritative"


def test_span_not_in_source_rejected() -> None:
    units = [
        ExportUnit(
            case_id="QAD1-0014",
            unit_revision="r3",
            question=R3_Q14,
            paraphrases=R3_P14,
            answer_points=R3_F14,
            gold_spans=["应当免费为旅客挂失补办车票，应免费补办。"],
            gold_doc_ids=["insurance-8735c48cc7605232da21a859"],
        ),
    ]
    out = build_export(units, source_texts=SOURCE_TEXTS, expectations=EXPECTATIONS)
    assert any(i["check"] == "span_not_in_source" for i in out["deterministic_issues"])
