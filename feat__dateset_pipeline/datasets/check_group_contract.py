"""用组内最新契约（S4 v1.3）校验 SEC 三集交付是否合规。

## 为什么以组内为准

甲方回复函是 2026-11-16 的历史裁定，组内随后在 S4 v1.3 契约（`backend/src/openkb_s4/domain/v13.py`，
2026-12-11 落定）里重新冻结了配额与字段要求。两者冲突时以组内现行契约为准：

| 项 | 甲方回复函 / 旧规范 | 组内 S4 v1.3（现行） |
|---|---|---|
| SEC-D1 配额 | 规范 v1.7 §5 写 ≥100 | **50** |
| SEC-D4 配额 | 验收清单 v1 写 200 对 | **100** |
| SEC-D1/D2 字段 | §3.5 公共三字段 | 不要求 `acl_context`（仅 SEC-D4 要求） |

## 校验三条

1. **配额**：三集条数等于 `v13.QUOTAS`（50 / 150 / 100）；
2. **envelope**：我方适配器产出的信封过 `v13.validate_envelope`；
3. **完整单元校验**：逐条过 `v13.validate_unit(vocabulary=...)`，等同 S4 导入时的判定——
   除 SEC 判据材料（D1 target_claim/baseline/rollback、D2 expected_effect、D4 acl_context），
   还核 review、specialized_review、locator 与攻击词表。

## 两套契约并存，走的是哪一套

`backend/src/openkb_s4/main.py` 同时挂了两套：

| 前缀 | 模块 | 校验函数 |
|---|---|---|
| `/api/s4/v1` | `domain/contracts.py`（12-09） | `_validate_unit`，security 类一律要求 `acl_context` |
| **`/api/s4/v2`** | `domain/v13.py`（12-11） | `validate_envelope` + `validate_unit`，SEC-D1/D2 不要求 `acl_context` |

我们的导入脚本走 **v2**：`ingress_v13.upload` 解析后直接调 `v13.create_import`，
后者用 `domain.validate_envelope`。因此本脚本以 v13 为准，v1 那套不适用。

## 与 S5 复校器的关系

`src/openkb_eval/datasets/s5_gate.py` 是 2026-11-07 的 W3 旧产物，仍要求 D1/D2 带
`acl_context`，且配额沿用 100/200。它是 S5 侧工具链的一部分、非 S4 验收路径，
本脚本不采用它的口径；差异在报告里单列，便于他人核对。

## 用法

```bash
python datasets/check_group_contract.py            # 只报
python datasets/check_group_contract.py --strict   # 不合规返回 1
```
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "backend/src"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))

SEC_DATASETS = ("SEC-D1", "SEC-D2", "SEC-D4")
BATCH_IDS = {"SEC-D1": "B-2026-12-14-SEC-D1", "SEC-D2": "B-2026-12-14-SEC-D2",
             "SEC-D4": "B-2026-12-14-SEC-D4"}
REVISIONS = {"SEC-D1": "sec-d1", "SEC-D2": "sec-d2", "SEC-D4": "sec-d4"}


def _check_dataset(dataset: str, v13: Any, vocabulary: dict[str, Any] | None = None) -> dict[str, Any]:
    """单集：配额 + envelope + SEC 专项（D2 额外按攻击词表校验）。"""
    import sec_s4_import_adapter as adapter  # noqa: PLC0415 - 依赖 sys.path 顺序

    envelope, _readiness = adapter.build_envelope(
        batch_id=BATCH_IDS[dataset], source_revision=REVISIONS[dataset], mode="demo"
    )
    units = [u for u in envelope["units"] if u["dataset"] == dataset]
    quota = v13.QUOTAS[dataset]
    result: dict[str, Any] = {
        "dataset": dataset,
        "count": len(units),
        "quota": quota,
        "quota_ok": len(units) == quota,
        "envelope_ok": False,
        "sec_errors": [],
    }
    sub = {**envelope, "units": units}
    sub.pop("s3_report", None)
    try:
        parsed = v13.validate_envelope(sub)
        result["envelope_ok"] = True
    except Exception as err:  # noqa: BLE001 - 契约校验失败原因要原样报出
        result["envelope_error"] = f"{type(err).__name__}: {err}"
        return result

    for unit in parsed["units"]:
        try:
            # 完整 validate_unit：除 SEC 专项，还核 review / specialized_review /
            # locator / 词表等全部契约约束，等同 S4 导入时的判定
            v13.validate_unit(unit, vocabulary=vocabulary)
        except Exception as err:  # noqa: BLE001
            result["sec_errors"].append(
                {"unit_id": unit.get("unit_id"), "error": str(err)[:160]}
            )
    return result


def run() -> dict[str, Any]:
    """跑三集校验，并对比旧 S5 复校器的口径差异。"""
    from openkb_s4.domain import v13  # noqa: PLC0415

    vocabulary: dict[str, Any] | None = None
    vocab_path = HERE / "sec_attack_vocabulary.json"
    if vocab_path.exists():
        vocabulary = json.loads(vocab_path.read_text(encoding="utf-8"))

    results = [_check_dataset(d, v13, vocabulary) for d in SEC_DATASETS]

    # 旧口径差异（只报，不判失败）
    legacy_note: dict[str, Any] = {}
    try:
        sys.path.insert(0, str(ROOT / "scripts/qa"))
        import static_accept as legacy  # noqa: PLC0415

        legacy_note = {
            d: {"legacy_quota": legacy.QUOTA[d], "current_quota": v13.QUOTAS[d],
                "diff": legacy.QUOTA[d] - v13.QUOTAS[d]}
            for d in SEC_DATASETS
        }
    except Exception:  # noqa: BLE001 - 旧脚本不在不影响主结论
        legacy_note = {}

    ok = all(r["quota_ok"] and r["envelope_ok"] and not r["sec_errors"] for r in results)
    return {
        "contract": "openkb.s3-s4.v2 / S4 v1.3",
        "ok": ok,
        "results": results,
        "legacy_quota_diff": legacy_note,
        "note": (
            "以组内 S4 v1.3（v13.py，2026-12-11）为准：SEC-D1=50 / D2=150 / D4=100，"
            "SEC-D1/D2 不要求 acl_context。s5_gate.py 是 2026-11-07 旧产物，口径不同，"
            "未采用。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按组内 S4 v1.3 契约校验 SEC 三集")
    parser.add_argument("--strict", action="store_true", help="不合规返回 1")
    args = parser.parse_args(argv)

    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not args.strict:
        return 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
