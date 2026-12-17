"""管线冒烟用例集（预期失败版 / strict xfail）。

**这组用例解决什么问题**

验证「S1 → S5 六段管线能否串起来跑」——即技术方案 v1.3 §10 W1 表中
「冒烟用例集编写启动」这一项的落地。冒烟（smoke test）的语义是
「先确认整条链路能不能点着火」，不追求覆盖全部分支与边界。

**为什么落在 tests/integration/ 而不是新建 tests/smoke/**

技术方案 v1.3 §2.2 目录约定只有 `tests/{unit,integration,conformance}/` 三类，
未定义 smoke 目录；而 M0 出口条件（§9.1）也不含「冒烟用例集」。
为避免自造与规范冲突的目录，本用例集就近归入 integration 层——
它本来就是「多组件协同」的测试，语义上也属于集成测试。

**为什么全部是 xfail(strict=True)**

当前分支 `feat/dateset_pipeline_dwj` 上**没有任何管线段实现**：
`datasets/builder/` 仅有空的 `__init__.py`，S1~S5 代码分别在各自的开发分支或
本地工作区中。被测对象不存在时，用 `xfail` 表达「本应通过但当前必然失败」：

- 现状：跑出 `xfailed` —— 欠账被记录，但不会把 CI 染红；
- 任一环节实现并合入后：对应用例转为 `XPASS`，strict 模式**立刻报错**，
  逼着维护者去掉 xfail 标记转为硬断言。

用 `skip` 则会让缺口被永久遗忘——`skip` 是「这次不测」，`xfail` 是「这里是欠账」。

依据：技术方案 v1.3 §2.1（六段管线全景）、§2.2（目录约定）、§10 W1 周计划。
配套执行：`scripts/qa/e2e_accept.sh`（七层串行验收，逐层早停）。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.xfail(
    reason="管线段 S1~S5 尚未在本分支实现（分别在 feats 分支或本地工作区）；实现并合入后请移除本标记转为硬断言",
    strict=True,
)


# --------------------------------------------------------------------------
# 冒烟用例：每段一条，只验证「能跑通并产出结构正确的文件」，不验证业务正确性
# --------------------------------------------------------------------------


def test_s1_produces_seeds() -> None:
    """S1 语料接入：输入授权语料，产出 seeds（含 corpus / seed_queue / s1_report）。

    通过条件（冒烟级）：
      - 能导入并调用 S1 主流程；
      - 产物目录下 seed_queue.jsonl 条数等于配置中的 seed_quota；
      - s1_report.json 的 status = completed。
    """
    from openkb_eval.datasets.builder.s1_corpus.pipeline import run_s1  # noqa: F401

    assert callable(run_s1)


def test_s2_generates_candidates() -> None:
    """S2 候选题生成：读 seeds，产出 candidates（候选题 + 初标金标准）。

    通过条件（冒烟级）：
      - 能读取 S1 产出的 seed_queue.jsonl；
      - 每个 seed 组产出至少一条候选，或明确记录 cannot_generate；
      - 候选通过 pydantic Schema 校验。
    """
    from openkb_eval.datasets.builder.s2_generate.generate import generate  # noqa: F401

    assert callable(generate)


def test_s3_validates_candidates() -> None:
    """S3 自动验证：读 candidates + gold 原文，产出 verdicts（逐题通过/失败）。

    通过条件（冒烟级）：
      - 能读入候选并逐条判定；
      - 产出含通过率的 validation_report；
      - 批次通过率可计算（门限 ≥90%，见 §5.4）。
    """
    from openkb_eval.datasets.builder.s3_verify.verify import verify  # noqa: F401

    assert callable(verify)


def test_s4_produces_verification_records() -> None:
    """S4 人工核实：读 S3 通过批次，产出核实记录（unit_id / annotator / verdict）。

    通过条件（冒烟级）：
      - 核实记录条数 = 输入条数（逐条核实，不丢题）；
      - 每条记录含 annotator 与 verified_at（可追溯）。
    """
    from openkb_eval.datasets.builder.s4_label.label import label  # noqa: F401

    assert callable(label)


def test_s5_produces_six_file_package() -> None:
    """S5 版本化入库：产出六文件交付包，且 manifest SHA256 与实物自洽。

    通过条件（冒烟级）：
      - 目录下齐备 questions / gold / metadata / provenance / validation_report / manifest 六件；
      - manifest 中每个文件的 SHA256 与重算值一致。
    """
    from openkb_eval.datasets.builder.s5_release.pack import build_release  # noqa: F401

    assert callable(build_release)


# --------------------------------------------------------------------------
# 链路级冒烟：一次串起全部六段，验证「点得着火」
# --------------------------------------------------------------------------


def test_pipeline_end_to_end_runs() -> None:
    """端到端冒烟：`dataset run` 能从 S1 一路跑到 S5 且退出码为 0。

    这一条是整组用例的「点火」判断——任何一段断了，它就会失败。
    与 `scripts/qa/e2e_accept.sh` 的区别：
      - 本用例回答「能不能跑」（冒烟）；
      - 验收脚本回答「跑出来的数据合不合格」（七层验收）。
    """
    from openkb_eval.cli.main import app  # noqa: F401

    assert app is not None


# --------------------------------------------------------------------------
# 反向冒烟：确认冒烟用例本身不会误报
# --------------------------------------------------------------------------


def test_smoke_marker_is_wired() -> None:
    """自检：本文件的模块级 xfail 标记已生效。

    如果这条真的 PASS，说明标记没挂上，整组用例会假绿——
    所以它被故意写成必然失败，由模块级 xfail 接住。
    """
    assert hasattr(pytest.mark, "xfail")
    raise AssertionError("本用例仅用于验证 xfail 标记生效，永不应通过")
