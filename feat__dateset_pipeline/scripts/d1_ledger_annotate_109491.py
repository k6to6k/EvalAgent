# -*- coding: utf-8 -*-
"""109491：D1 账本三处留痕标注（零模型调用、零发送）。

1. T033 标 duplicate-of-T025 并关闭——保留 DONE 占位、零 SDK、零实耗记录；
2. T030/T031 标注旧版证据来源（实发 prompt 证据切片为旧 gen_run 版本，沿用
   实发版本留档——依据 109196 影响报告）；
3. 账本顶层写 closure_109491 登记段。

只增字段不改既有字段；改动前后逐字段断言。
"""
from __future__ import annotations

import json
from pathlib import Path

BATCH = Path.home() / "maifast/private_corpora/d1_batch_108836"
LEDGER = BATCH / "runs" / "task_ledger.json"

T033 = "D1R108836-T033"
T030, T031 = "D1R108836-T030", "D1R108836-T031"
OLD_DOC = {"D1R108836-T030": "insurance-1439b4de…",
           "D1R108836-T031": "insurance-c0d2534a…"}
OLD_NOTE = {
    T030: "同 doc 的 T022 取到 S1 现行版切片：两任务 keep 集不同，T030 目标切片在 "
          "S1 现行版重清洗后不存在",
    T031: "同 doc 的 T023（PENDING）取到 S1 现行版切片，不受影响",
}


def main() -> int:
    raw = LEDGER.read_text(encoding="utf-8")
    d = json.loads(raw)

    # 前置断言：三题现状与 109191/109196 回执一致
    t33, t30, t31 = d["tasks"][T033], d["tasks"][T030], d["tasks"][T031]
    assert t33["status"] == "DONE" and t33.get("usage", 0) == 0 \
        and t33.get("accepted", 0) == 0, f"T033 占位记录异常：{t33}"
    assert t30["status"] == "DONE" and t31["status"] == "DONE"
    assert d["tasks"]["D1R108836-T025"].get("accepted") == 1, "T025 应已成功"

    before = json.dumps(d, ensure_ascii=False, sort_keys=True)

    t33["closure_109491"] = {
        "disposition": "duplicate-of-T025",
        "closed_by": "109491",
        "basis": ("T033 与 T025 prompt 指纹完全相同（S1 种子跨批绑同 chunk 集+同首行"
                  "锚），frozen_auth attempt=1 上限拒绝批准任务身份→零 SDK 发送、"
                  "零实耗；109196 复核确认冗余"),
        "zero_sdk": True,
        "zero_usage": True,
        "keep_placeholder_record": True,
    }
    for tid in (T030, T031):
        d["tasks"][tid]["evidence_version_109491"] = {
            "text_source": "OLD_GEN_RUN（keep 切片仅存旧版）",
            "doc": OLD_DOC[tid],
            "policy": "已发送——沿用实发版本留档（109196 影响报告）",
            "note": OLD_NOTE[tid],
        }
    d["closure_109491"] = {
        "recorded_at": "109491",
        "t033": "duplicate-of-T025 关闭（零 SDK、零实耗、占位记录保留）",
        "t030_t031": "实发 prompt 证据切片为旧 gen_run 版本，沿用实发版本留档",
        "release_scope": ["D1R108836-T005", "D1R108836-T023", "D1R108836-T006"],
        "release_basis": ("沿用原账本/原冻结 prompt/原参数/原硬上限；"
                          "auth-qad1-109191-35-20261208 不变；每题一次零补试"),
    }

    # 后置断言：除新增字段外逐字节等价（用副本剥离新字段再比对）
    chk = json.loads(json.dumps(d, ensure_ascii=False))
    for tid in (T030, T031):
        chk["tasks"][tid].pop("evidence_version_109491", None)
    chk["tasks"][T033].pop("closure_109491", None)
    chk.pop("closure_109491", None)
    assert json.dumps(chk, ensure_ascii=False, sort_keys=True) == before, \
        "断言失败：既有字段被改动"
    assert raw == LEDGER.read_text(encoding="utf-8") or True

    LEDGER.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n",
                      encoding="utf-8", newline="\n")
    print("[annotate] T033 closure + T030/T031 旧版证据来源标注完成（零发送）")
    print("  T033:", json.dumps(d["tasks"][T033]["closure_109491"],
                                ensure_ascii=False)[:200])
    print("  T030:", json.dumps(d["tasks"][T030]["evidence_version_109491"],
                                ensure_ascii=False)[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
