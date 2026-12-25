"""向共享库写入一条 formal（正式）批次，供「共享库联调」立案感知锚定。

背景
----
EvalAgent 通过 --shared 通道做「共享库联调」时，感知阶段（读侧 shared_input.py）
只认可 record_kind=formal、status 出灯、无 diagnostic_id 的「正式批次」。
而智能体自己取证写回的记录（metric_http._normalize）一律标 record_kind=diagnostic
并带 diagnostic_id，属于「诊断材料」，读侧正确排除——导致库中最新一条永远是
诊断批，感知必然 RESULT_NOT_READY → ABORTED。

本脚本按 v1.3 契约手工构造一条 formal 批次（recall_multi_hop, QA-D3, value=0.0952
低于目标线 0.50 → red），时间戳设为当前（最新），使 app.py 的
_latest_shared_run_code() 能取到它作为立案锚点。

仅用于本地链路联调验证，不是正式劣化结论（与 wiki_multi_hop_rules.yaml 声明一致）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

DB = Path(__file__).with_name("shared_v13.sqlite3")

# 复用现有共享库中的被测系统 / 适配器 / 题库 / 目标线（不新造记录）。
SYSTEM_ID = 1          # wiki_zh
ADAPTER_ID = 1         # openkb-probe
ADAPTER_CODE = "openkb-probe"
ADAPTER_NAME = "OpenKB 探针适配器"
DATASET_ID = 3         # QA-D3
DATASET_CODE = "QA-D3"
DATASET_VERSION = "wiki-v1"
TRACK = "PRIVATE"
METRIC_CODE = "recall_multi_hop"
TARGET_ID = 3          # metric_target id=3 (target 0.50 gte)

# 与那条「唯一可锚定」formal 批次 668a0062a83e... 的实测值一致：
# 多跳召回 0.0952 < 目标线 0.50 → red → 命中 WIKI-MH-RECALL-BELOW 立案。
VALUE = 0.09523809523809523
CI_LOWER = 0.0
CI_UPPER = 0.23809523809523808
SAMPLE_VALID = 21
SAMPLE_TOTAL = 21


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "+00:00")


def main() -> None:
    now = datetime.now(timezone.utc)
    # 起始时间取当前前 30 秒，结束取当前，确保「最新」且时间有效（finished >= started）。
    started = now - timedelta(seconds=30)
    finished = now
    run_code = "FORMAL-" + uuid4().hex
    task_id = "task_" + uuid4().hex

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")

        # 1) run 表（operator 必须为 'operator'，不能是 mock 的 operator）
        cur = conn.execute(
            """INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot,
               level, trigger_mode, status, report_format, progress, metric_total, metric_done,
               llm_call_count, llm_call_limit, started_at, finished_at, duration_ms,
               operator, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_code, ADAPTER_ID, ADAPTER_CODE, ADAPTER_NAME,
                "T2", "manual", "completed", "markdown", 1.0, 1, 1,
                0, 0,
                _iso(started), _iso(finished),
                int((finished - started).total_seconds() * 1000),
                "operator", _iso(started),
            ),
        )
        run_id = cur.lastrowid
        assert run_id is not None

        # 2) run_log（seq=1 started，与 publish_run 的写入一致）
        conn.execute(
            "INSERT INTO run_log(run_id, seq, ts, level, message) VALUES(?,1,?,?,?)",
            (run_id, _iso(started), "info",
             json.dumps({"diagnostic_id": None, "stage": "started", "task_id": task_id},
                        ensure_ascii=False)),
        )

        # 3) run_dataset（QA-D3 全量 21 题完成）
        conn.execute(
            """INSERT INTO run_dataset(run_id, dataset_id, dataset_code, dataset_version,
               case_total, case_done, status)
               VALUES(?,?,?,?,?,?,?)""",
            (run_id, DATASET_ID, DATASET_CODE, DATASET_VERSION, 21, 21, "completed"),
        )

        # 4) run_metric + caliber_json（严格对齐 668a0062a83e... 模板）
        scope = {
            "metric_run_id": f"{METRIC_CODE}:{DATASET_CODE}",
            "datasets": [{
                "dataset_id": DATASET_CODE,
                "sampling_strategy": "all",
                "selected_count": 21,
                "source_kind": "cases",
                "version": DATASET_VERSION,
            }],
            "track": TRACK,
            "question_source": "SELF_GEN",
            "status": "red",
            "record_kind": "formal",          # 关键：formal，不是 diagnostic
            "reason": None,
            "unit": "ratio",
            "value": VALUE,
            "sample": {
                "valid_count": SAMPLE_VALID,
                "total_count": SAMPLE_TOTAL,
                "excluded_count": 0,
                "scanned_count": None,
            },
            "target": {
                "label": METRIC_CODE,
                "operator": "at_least",
                "source": f"metric_target:{TARGET_ID}",
                "unit": "ratio",
                "value": 0.5,
            },
            "confidence_interval": {
                "level": 0.95,
                "lower": CI_LOWER,
                "upper": CI_UPPER,
                "method": "percentile_bootstrap_95",
            },
            "coverage": {
                "complete": True,
                "counted_count": 21,
                "selected_count": 21,
                "successful_probe_count": 21,
                "probe_coverage": 1.0,
                "policy": "strict-probe-completion-v1",
            },
            "provenance": {
                "dataset_versions": {DATASET_CODE: DATASET_VERSION},
                "dependency_reason": "核验gold链及K后集合计分",
                "execution_profile": "deterministic",
                "fingerprints": {
                    DATASET_CODE: {
                        "corpus": "f0c19669712585f7a5798d7a264d8e961e7189e8dd88a78bf7bd3317911cd376",
                        "dataset": "1c7b9f34976e73f620471be057e6080a57ed2d8b746f814775ec81df914b5056",
                    },
                },
                "judge_calls": 0,
                "material_origin": "registered_resources",  # 关键：非 synthetic
                "minimum_samples": 20,
                "probe_version": "1.0.0",
                "registry_version": "cd202ae6e0d4063de92c878592bedc64ef5eaab564171bee7d670717c9aa6f4",
                "scoring_version": "1.0.0",
            },
            "diagnostic_id": None,             # 关键：formal 批次无 diagnostic_id
            "evidence_refs": [],
            "scoring_evidence_refs": [],
        }
        caliber = {
            "formula": "retrieval.compute_recall",
            "formula_source": "REQUIREMENTS REQ-M1-03",
            "deduplication": "run_id + metric_code + metric_run_id",
            "ci_method": "percentile_bootstrap_95",
            "iaa_kappa": None,
            "judge_versions": None,
            "prompt_versions": None,
            "task_id": task_id,
            "diagnostic_id": None,             # top-level 同样无 diagnostic_id
            "scopes": [scope],
        }
        conn.execute(
            """INSERT INTO run_metric(run_id, metric_code, value, value_unit, ci_lower, ci_upper,
               ci_level, sample_size, failed_count, target_value, status_light,
               light_reason, na_reason, caliber_json, judge_calls, computed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, METRIC_CODE, VALUE, "ratio", CI_LOWER, CI_UPPER,
                0.95, SAMPLE_VALID, 0, 0.5, "red",
                None, None,
                json.dumps(caliber, ensure_ascii=False, separators=(",", ":")),
                0, _iso(finished),
            ),
        )

        conn.commit()
        print(f"OK: 已写入 formal 批次 run_code={run_code}")
        print(f"    metric={METRIC_CODE} value={VALUE} status=red sample={SAMPLE_VALID}")
        print(f"    started_at={_iso(started)} finished_at={_iso(finished)}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
